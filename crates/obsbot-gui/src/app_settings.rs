//! App-wide behaviour that is not part of any effect profile.

use crate::conf::{config_dir, flag, one_line, parse_lines, write_atomically};
use std::fs;
use std::path::PathBuf;

#[derive(Clone, PartialEq, Debug)]
pub struct AppSettings {
    /// Profile applied at launch; empty keeps the settings from last time.
    pub startup_profile: String,
    /// Switch the effects camera on at launch.
    pub start_effects: bool,
    /// Closing the window leaves the app running in the tray.
    pub keep_running: bool,
    /// Re-apply saved image settings whenever the camera connects.
    pub restore_camera: bool,
    /// Put the camera to sleep while the screen is locked.
    pub sleep_on_lock: bool,
    /// Put the camera to sleep when no other app uses it and this window is
    /// closed or was left alone for `sleep_idle_minutes`.
    pub sleep_when_unused: bool,
    pub sleep_idle_minutes: u32,
    /// Show only the controls, without the live preview.
    pub compact: bool,
    /// Name of the webcam the effects read (Windows); empty takes the first.
    pub camera: String,
    path: PathBuf,
}

impl AppSettings {
    /// Minutes the open window may be left alone before the camera sleeps.
    pub const IDLE_MINUTES: u32 = 3;

    pub fn load() -> Self {
        Self::from_file(config_dir().join("app.conf"))
    }

    pub fn from_file(path: PathBuf) -> Self {
        let text = fs::read_to_string(&path).unwrap_or_default();
        let values = parse_lines(&text);
        Self {
            startup_profile: values
                .get("startup_profile")
                .map(|value| (*value).to_owned())
                .unwrap_or_default(),
            start_effects: flag(&values, "start_effects", false),
            // Only where there is a tray icon to come back from.
            keep_running: flag(
                &values,
                "keep_running",
                cfg!(any(target_os = "linux", windows)),
            ),
            restore_camera: flag(&values, "restore_camera", true),
            sleep_on_lock: flag(&values, "sleep_on_lock", false),
            sleep_when_unused: flag(&values, "sleep_when_unused", false),
            sleep_idle_minutes: values
                .get("sleep_idle_minutes")
                .and_then(|value| value.parse().ok())
                .unwrap_or(Self::IDLE_MINUTES)
                .clamp(1, 60),
            compact: flag(&values, "compact", false),
            camera: values
                .get("camera")
                .map(|value| (*value).to_owned())
                .unwrap_or_default(),
            path,
        }
    }

    pub fn save(&self) -> std::io::Result<()> {
        let text = format!(
            "startup_profile={}\nstart_effects={}\nkeep_running={}\nrestore_camera={}\n\
             sleep_on_lock={}\nsleep_when_unused={}\nsleep_idle_minutes={}\ncompact={}\ncamera={}\n",
            one_line(&self.startup_profile),
            self.start_effects,
            self.keep_running,
            self.restore_camera,
            self.sleep_on_lock,
            self.sleep_when_unused,
            self.sleep_idle_minutes,
            self.compact,
            one_line(&self.camera),
        );
        write_atomically(&self.path, &text)
    }
}

/// What the login entry runs: this program, started in the tray.
fn login_command() -> std::io::Result<String> {
    Ok(format!(
        "\"{}\" --background",
        std::env::current_exe()?.display()
    ))
}

/// The XDG autostart entry that launches the app in the tray at login.
#[cfg(not(windows))]
fn autostart_file() -> PathBuf {
    config_dir()
        .parent()
        .map(|config| config.join("autostart/obsbot-control-center.desktop"))
        .unwrap_or_else(|| PathBuf::from("obsbot-control-center.desktop"))
}

#[cfg(not(windows))]
pub fn starts_at_login() -> bool {
    autostart_file().is_file()
}

/// Create or remove the autostart entry.
#[cfg(not(windows))]
pub fn set_start_at_login(enabled: bool) -> std::io::Result<()> {
    let file = autostart_file();
    if !enabled {
        return match fs::remove_file(&file) {
            Err(error) if error.kind() != std::io::ErrorKind::NotFound => Err(error),
            _ => Ok(()),
        };
    }
    let entry = format!(
        "[Desktop Entry]\nType=Application\nName=OBSBOT Control Center\n\
         Comment=Camera control and effects, started in the tray\n\
         Exec={}\nIcon=camera-web\nTerminal=false\n\
         X-GNOME-Autostart-enabled=true\n",
        login_command()?
    );
    write_atomically(&file, &entry)
}

/// On Windows the entry is a value under the user's `Run` key: programs
/// listed there start when the user signs in. No administrator needed.
#[cfg(windows)]
mod run_key {
    use std::io;
    use windows::core::{w, HSTRING, PCWSTR};
    use windows::Win32::Foundation::{ERROR_FILE_NOT_FOUND, WIN32_ERROR};
    use windows::Win32::System::Registry::{
        RegCloseKey, RegCreateKeyExW, RegDeleteValueW, RegGetValueW, RegSetValueExW, HKEY,
        HKEY_CURRENT_USER, KEY_SET_VALUE, REG_OPTION_NON_VOLATILE, REG_SZ, RRF_RT_REG_SZ,
    };

    const KEY: PCWSTR = w!(r"Software\Microsoft\Windows\CurrentVersion\Run");
    pub const NAME: &str = "OBSBOT Control Center";

    fn check(code: WIN32_ERROR) -> io::Result<()> {
        if code.is_ok() {
            Ok(())
        } else {
            Err(io::Error::from_raw_os_error(code.0 as i32))
        }
    }

    pub fn exists(name: &str) -> bool {
        let name = HSTRING::from(name);
        unsafe {
            RegGetValueW(
                HKEY_CURRENT_USER,
                KEY,
                &name,
                RRF_RT_REG_SZ,
                None,
                None,
                None,
            )
        }
        .is_ok()
    }

    /// Write the command to run at login, or remove it with `None`.
    pub fn set(name: &str, command: Option<&str>) -> io::Result<()> {
        let name = HSTRING::from(name);
        let mut key = HKEY::default();
        check(unsafe {
            RegCreateKeyExW(
                HKEY_CURRENT_USER,
                KEY,
                0,
                PCWSTR::null(),
                REG_OPTION_NON_VOLATILE,
                KEY_SET_VALUE,
                None,
                &mut key,
                None,
            )
        })?;
        let result = match command {
            Some(command) => {
                let wide: Vec<u8> = command
                    .encode_utf16()
                    .chain([0])
                    .flat_map(u16::to_le_bytes)
                    .collect();
                check(unsafe { RegSetValueExW(key, &name, 0, REG_SZ, Some(&wide)) })
            }
            None => match unsafe { RegDeleteValueW(key, &name) } {
                code if code == ERROR_FILE_NOT_FOUND => Ok(()),
                code => check(code),
            },
        };
        unsafe {
            let _ = RegCloseKey(key);
        }
        result
    }
}

#[cfg(windows)]
pub fn starts_at_login() -> bool {
    run_key::exists(run_key::NAME)
}

/// Create or remove the autostart entry.
#[cfg(windows)]
pub fn set_start_at_login(enabled: bool) -> std::io::Result<()> {
    if enabled {
        run_key::set(run_key::NAME, Some(&login_command()?))
    } else {
        run_key::set(run_key::NAME, None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn settings_round_trip_and_default_sensibly() {
        let path = std::env::temp_dir().join(format!("obsbot-app-{}.conf", std::process::id()));
        let _ = fs::remove_file(&path);
        let mut settings = AppSettings::from_file(path.clone());
        assert!(settings.restore_camera && !settings.start_effects);
        // Staying in the background needs a tray icon to come back from.
        assert_eq!(
            settings.keep_running,
            cfg!(any(target_os = "linux", windows))
        );
        assert!(settings.startup_profile.is_empty());
        assert_eq!(settings.sleep_idle_minutes, AppSettings::IDLE_MINUTES);
        settings.startup_profile = "Meeting".into();
        settings.keep_running = false;
        settings.sleep_on_lock = true;
        settings.sleep_idle_minutes = 7;
        settings.restore_camera = false;
        settings.save().unwrap();
        assert_eq!(AppSettings::from_file(path.clone()), settings);
        let _ = fs::remove_file(path);
    }

    #[test]
    fn the_login_command_starts_this_program_in_the_tray() {
        let command = login_command().unwrap();
        assert!(command.starts_with('"') && command.ends_with("\" --background"));
    }

    /// Uses a value name of its own, so the user's real setting is untouched.
    #[cfg(windows)]
    #[test]
    fn the_login_entry_can_be_written_and_removed() {
        let name = format!("OBSBOT Control Center test {}", std::process::id());
        assert!(!run_key::exists(&name));
        run_key::set(&name, Some(r#""C:\somewhere\app.exe" --background"#)).unwrap();
        assert!(run_key::exists(&name));
        run_key::set(&name, None).unwrap();
        assert!(!run_key::exists(&name));
        // Removing what is not there is fine.
        run_key::set(&name, None).unwrap();
    }
}
