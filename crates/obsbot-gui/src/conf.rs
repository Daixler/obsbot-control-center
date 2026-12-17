//! Small helpers shared by everything that reads or writes the app's
//! `key=value` files.

use std::collections::HashMap;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

const APP_DIR: &str = "obsbot-control-center";

fn base(var: &str, home_fallback: &str) -> PathBuf {
    std::env::var_os(var)
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .or_else(|| {
            let home = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
            std::env::var_os(home).map(|home| PathBuf::from(home).join(home_fallback))
        })
        .unwrap_or_else(std::env::temp_dir)
}

/// The app's folder on Windows: `.obsbot-control-center` in the user's
/// profile. Deliberately not under `AppData`: a Python installed from the
/// Microsoft Store, which may well be the one running the effects worker, is
/// shown a private copy of everything there and never sees what this app
/// writes. A folder straight in the profile is the same for both.
fn windows_dir() -> PathBuf {
    base("USERPROFILE", "").join(format!(".{APP_DIR}"))
}

/// `$XDG_CONFIG_HOME/obsbot-control-center` (on Windows the folder described
/// at [`windows_dir`]): settings, profiles, user files.
pub fn config_dir() -> PathBuf {
    if cfg!(windows) {
        return windows_dir();
    }
    base("XDG_CONFIG_HOME", ".config").join(APP_DIR)
}

/// `$XDG_DATA_HOME/obsbot-control-center` (on Windows `runtime` in the
/// folder described at [`windows_dir`]): the installed effects runtime.
pub fn data_dir() -> PathBuf {
    if cfg!(windows) {
        return windows_dir().join("runtime");
    }
    base("XDG_DATA_HOME", ".local/share").join(APP_DIR)
}

/// Earlier versions kept the settings under `%APPDATA%` on Windows. Bring
/// them along once, so profiles and pictures are not lost by the move.
pub fn adopt_old_windows_settings() {
    if !cfg!(windows) {
        return;
    }
    let (old, new) = (
        base("APPDATA", "AppData/Roaming").join(APP_DIR),
        config_dir(),
    );
    if old.is_dir() && !new.exists() {
        if let Err(error) = copy_folder(&old, &new) {
            eprintln!("could not bring the old settings along: {error}");
        }
    }
}

fn copy_folder(from: &Path, to: &Path) -> io::Result<()> {
    fs::create_dir_all(to)?;
    for entry in fs::read_dir(from)? {
        let entry = entry?;
        let target = to.join(entry.file_name());
        if entry.file_type()?.is_dir() {
            copy_folder(&entry.path(), &target)?;
        } else {
            fs::copy(entry.path(), target)?;
        }
    }
    Ok(())
}

/// Show a folder in the desktop's file manager.
pub fn open_folder(folder: &Path) {
    let program = if cfg!(windows) {
        "explorer"
    } else {
        "xdg-open"
    };
    let _ = std::process::Command::new(program).arg(folder).spawn();
}

/// A command for a helper program that must not flash a console window.
pub fn quiet_command(program: impl AsRef<std::ffi::OsStr>) -> std::process::Command {
    #[allow(unused_mut)]
    let mut command = std::process::Command::new(program);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    command
}

pub fn parse_lines(text: &str) -> HashMap<&str, &str> {
    text.lines()
        .filter_map(|line| line.split_once('='))
        .map(|(key, value)| (key.trim(), value.trim()))
        .collect()
}

pub fn flag(values: &HashMap<&str, &str>, key: &str, default: bool) -> bool {
    match values.get(key) {
        Some(value) => matches!(*value, "1" | "true" | "yes" | "on"),
        None => default,
    }
}

/// One line of text safe to store as a value.
pub fn one_line(text: &str) -> String {
    text.replace(['\n', '\r'], " ")
}

/// Write-then-rename, so a reader never sees a half-written file.
pub fn write_atomically(path: &Path, text: &str) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let mut temporary = path.as_os_str().to_owned();
    temporary.push(".tmp");
    fs::write(&temporary, text)?;
    fs::rename(&temporary, path)
}
