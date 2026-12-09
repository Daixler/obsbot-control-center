//! Talking to a running OBSBOT Control Center.
//!
//! The control center listens on a Unix socket in the user's runtime
//! directory (on Windows: a named pipe only the same user can write to). A
//! client connects, writes one command line and reads one reply line.
//! `obsbotctl app …` uses this, which makes every command bindable to a key
//! in the desktop's own shortcut settings.

use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::PathBuf;

/// Where the control center listens.
#[cfg(unix)]
pub fn socket_path() -> PathBuf {
    let dir = std::env::var_os("XDG_RUNTIME_DIR")
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .unwrap_or_else(std::env::temp_dir);
    dir.join("obsbot-control-center.sock")
}

/// Where the control center listens.
#[cfg(windows)]
pub fn socket_path() -> PathBuf {
    PathBuf::from(r"\\.\pipe\obsbot-control-center")
}

/// Send one command line and return the reply line.
///
/// Fails with `NotFound` or `ConnectionRefused` when no control center is
/// running.
pub fn send(command: &str) -> io::Result<String> {
    let mut stream = platform::connect()?;
    stream.write_all(command.replace(['\n', '\r'], " ").as_bytes())?;
    stream.write_all(b"\n")?;
    let mut reply = String::new();
    BufReader::new(stream).read_line(&mut reply)?;
    Ok(reply.trim_end().to_owned())
}

/// The control center's end: accepts one client after the other.
pub struct Listener(platform::Listener);

impl Listener {
    /// Start listening. Remove a socket file left over from a crash first.
    pub fn bind() -> io::Result<Self> {
        platform::Listener::bind().map(Self)
    }

    /// Wait for the next client.
    pub fn accept(&self) -> io::Result<impl Read + Write> {
        self.0.accept()
    }
}

/// Tidy up after a clean exit.
pub fn close() {
    platform::close();
}

#[cfg(unix)]
mod platform {
    use super::socket_path;
    use std::io;
    use std::os::unix::net::{UnixListener, UnixStream};
    use std::time::Duration;

    pub fn connect() -> io::Result<UnixStream> {
        let stream = UnixStream::connect(socket_path())?;
        stream.set_read_timeout(Some(Duration::from_secs(3)))?;
        stream.set_write_timeout(Some(Duration::from_secs(3)))?;
        Ok(stream)
    }

    pub struct Listener(UnixListener);

    impl Listener {
        pub fn bind() -> io::Result<Self> {
            let _ = std::fs::remove_file(socket_path());
            UnixListener::bind(socket_path()).map(Self)
        }

        pub fn accept(&self) -> io::Result<UnixStream> {
            let (stream, _) = self.0.accept()?;
            let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
            Ok(stream)
        }
    }

    pub fn close() {
        let _ = std::fs::remove_file(socket_path());
    }
}

#[cfg(windows)]
mod platform {
    use std::fs::File;
    use std::io::{self, Read, Write};
    use std::os::windows::io::FromRawHandle;
    use std::time::Duration;

    use windows::core::w;
    use windows::Win32::Foundation::{ERROR_PIPE_CONNECTED, HANDLE};
    use windows::Win32::Storage::FileSystem::PIPE_ACCESS_DUPLEX;
    use windows::Win32::System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_READMODE_BYTE,
        PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
    };

    /// All instances of the pipe are talking to someone else.
    const ERROR_PIPE_BUSY: i32 = 231;

    pub fn connect() -> io::Result<File> {
        let mut tries = 0;
        loop {
            match File::options()
                .read(true)
                .write(true)
                .open(super::socket_path())
            {
                Err(error) if error.raw_os_error() == Some(ERROR_PIPE_BUSY) && tries < 20 => {
                    tries += 1;
                    std::thread::sleep(Duration::from_millis(50));
                }
                result => return result,
            }
        }
    }

    pub struct Listener;

    /// One connected client. Dropping it waits until the reply has been read.
    pub struct Connection(File);

    impl Read for Connection {
        fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            self.0.read(buffer)
        }
    }

    impl Write for Connection {
        fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
            self.0.write(buffer)
        }

        fn flush(&mut self) -> io::Result<()> {
            self.0.flush()
        }
    }

    impl Drop for Connection {
        fn drop(&mut self) {
            use std::os::windows::io::AsRawHandle;
            let _ = self.0.sync_all();
            unsafe {
                let _ = DisconnectNamedPipe(HANDLE(self.0.as_raw_handle()));
            }
        }
    }

    impl Listener {
        pub fn bind() -> io::Result<Self> {
            Ok(Self)
        }

        pub fn accept(&self) -> io::Result<Connection> {
            // The default security lets only this user (and administrators) write.
            let pipe = unsafe {
                CreateNamedPipeW(
                    w!(r"\\.\pipe\obsbot-control-center"),
                    PIPE_ACCESS_DUPLEX,
                    PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                    PIPE_UNLIMITED_INSTANCES,
                    4096,
                    4096,
                    0,
                    None,
                )
            };
            if pipe.is_invalid() {
                return Err(io::Error::last_os_error());
            }
            let connection = Connection(unsafe { File::from_raw_handle(pipe.0) });
            match unsafe { ConnectNamedPipe(pipe, None) } {
                Ok(()) => Ok(connection),
                // The client got in between creating the pipe and waiting for it.
                Err(error) if error.code() == ERROR_PIPE_CONNECTED.to_hresult() => Ok(connection),
                Err(error) => Err(io::Error::other(error)),
            }
        }
    }

    pub fn close() {}
}
