//! `obsbot-vcam`: set up the Windows virtual camera and feed it by hand.

#[cfg(not(windows))]
fn main() {
    eprintln!("obsbot-vcam is for Windows; on Linux the virtual camera is a v4l2loopback device.");
    std::process::exit(1);
}

#[cfg(windows)]
fn main() {
    if let Err(error) = windows_main::run() {
        eprintln!("obsbot-vcam: {error}");
        std::process::exit(1);
    }
}

#[cfg(windows)]
mod windows_main {
    use std::io::{self, Read};
    use std::path::PathBuf;
    use std::time::{Duration, Instant};

    use obsbot_camera::registry::{self, Scope};
    use obsbot_camera::shared::Writer;

    const USAGE: &str = "\
usage:
  obsbot-vcam install [--all-users]     make the camera known to Windows
  obsbot-vcam uninstall [--all-users]   remove it again
  obsbot-vcam status                    show whether it is set up
  obsbot-vcam send --width W --height H [--fps N]
                                        publish raw BGR frames read from stdin
  obsbot-vcam pattern [--width W --height H] [--seconds S]
                                        publish a moving test picture

Without --all-users only the current user sees the camera and no
administrator is needed.";

    fn library() -> io::Result<PathBuf> {
        let library = std::env::current_exe()?.with_file_name("obsbot_camera.dll");
        if library.is_file() {
            Ok(library)
        } else {
            Err(io::Error::new(
                io::ErrorKind::NotFound,
                format!("{} is missing", library.display()),
            ))
        }
    }

    fn option<T: std::str::FromStr>(arguments: &[String], name: &str, default: T) -> io::Result<T> {
        match arguments.iter().position(|argument| argument == name) {
            None => Ok(default),
            Some(at) => arguments
                .get(at + 1)
                .and_then(|value| value.parse().ok())
                .ok_or_else(|| {
                    io::Error::new(
                        io::ErrorKind::InvalidInput,
                        format!("{name} needs a number"),
                    )
                }),
        }
    }

    pub fn run() -> io::Result<()> {
        let arguments: Vec<String> = std::env::args().skip(1).collect();
        let scope = if arguments.iter().any(|argument| argument == "--all-users") {
            Scope::AllUsers
        } else {
            Scope::CurrentUser
        };
        match arguments.first().map(String::as_str) {
            Some("install") => {
                let library = library()?;
                registry::install(scope, &library)?;
                println!("OBSBOT Virtual Camera installed ({})", library.display());
                Ok(())
            }
            Some("uninstall") => {
                registry::uninstall(scope)?;
                println!("OBSBOT Virtual Camera removed");
                Ok(())
            }
            Some("status") => {
                for (label, scope) in [
                    ("current user", Scope::CurrentUser),
                    ("all users", Scope::AllUsers),
                ] {
                    match registry::installed(scope) {
                        Some(library) => println!("{label}: installed ({})", library.display()),
                        None => println!("{label}: not installed"),
                    }
                }
                println!("cameras programs can see:");
                for (index, device) in obsbot_camera::devices::list()
                    .map_err(io::Error::other)?
                    .iter()
                    .enumerate()
                {
                    match &device.loads {
                        Ok(()) => println!("  {index}: {}", device.name),
                        Err(error) => println!(
                            "  {index}: {} (cannot be opened: {})",
                            device.name,
                            error.message()
                        ),
                    }
                }
                Ok(())
            }
            Some("send") => {
                let width: u32 = option(&arguments, "--width", 0)?;
                let height: u32 = option(&arguments, "--height", 0)?;
                let fps = option(&arguments, "--fps", 30)?;
                let mut writer = Writer::new(width, height, fps)?;
                let mut frame = vec![0u8; (width * height * 3) as usize];
                let mut input = io::stdin().lock();
                loop {
                    match input.read_exact(&mut frame) {
                        Ok(()) => writer.write(&frame)?,
                        Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => return Ok(()),
                        Err(error) => return Err(error),
                    }
                }
            }
            Some("pattern") => {
                let width: u32 = option(&arguments, "--width", 1280)?;
                let height: u32 = option(&arguments, "--height", 720)?;
                let seconds: u64 = option(&arguments, "--seconds", u64::MAX / 2)?;
                let mut writer = Writer::new(width, height, 30)?;
                let mut frame = vec![0u8; (width * height * 3) as usize];
                let started = Instant::now();
                let mut count = 0u32;
                while started.elapsed() < Duration::from_secs(seconds) {
                    // Colour bars with a white column sweeping across.
                    let sweep = (count * 8) % width;
                    for (index, dot) in frame.chunks_exact_mut(3).enumerate() {
                        let x = index as u32 % width;
                        let bar = x * 8 / width;
                        let colour = [
                            (bar & 1) as u8 * 255,
                            ((bar >> 1) & 1) as u8 * 255,
                            ((bar >> 2) & 1) as u8 * 255,
                        ];
                        dot.copy_from_slice(if x.abs_diff(sweep) < 6 {
                            &[255, 255, 255]
                        } else {
                            &colour
                        });
                    }
                    writer.write(&frame)?;
                    count += 1;
                    std::thread::sleep(Duration::from_millis(33));
                }
                Ok(())
            }
            _ => {
                println!("{USAGE}");
                Ok(())
            }
        }
    }
}
