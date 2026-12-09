//! Makes the camera known to Windows, for one user or for everybody.
//!
//! A DirectShow camera is a COM class plus an entry in the video capture
//! device category. Both live under `Software\Classes`, in the user's own
//! hive (no administrator needed) or the machine's.

use std::io;
use std::path::{Path, PathBuf};

use windows::core::{HSTRING, PCWSTR};
use windows::Win32::Foundation::{ERROR_FILE_NOT_FOUND, HMODULE, MAX_PATH};
use windows::Win32::System::LibraryLoader::{
    GetModuleFileNameW, GetModuleHandleExW, GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
    GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
};
use windows::Win32::System::Registry::{
    RegCloseKey, RegCreateKeyExW, RegDeleteTreeW, RegOpenKeyExW, RegQueryValueExW, RegSetValueExW,
    HKEY, HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE, KEY_READ, KEY_WRITE, REG_OPTION_NON_VOLATILE,
    REG_SZ,
};

use crate::{CAMERA_NAME, CLSID_OBSBOT_VIRTUAL_CAMERA};

/// `CLSID_VideoInputDeviceCategory`: where programs look for cameras.
const VIDEO_INPUT_CATEGORY: &str = "{860BB310-5D01-11D0-BD3B-00A0C911CE86}";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Scope {
    /// Only the current user; needs no special rights.
    CurrentUser,
    /// Every user; needs an administrator.
    AllUsers,
}

impl Scope {
    fn root(self) -> HKEY {
        match self {
            Scope::CurrentUser => HKEY_CURRENT_USER,
            Scope::AllUsers => HKEY_LOCAL_MACHINE,
        }
    }
}

fn class_id() -> String {
    format!("{{{:?}}}", CLSID_OBSBOT_VIRTUAL_CAMERA).to_uppercase()
}

fn class_key() -> String {
    format!("Software\\Classes\\CLSID\\{}", class_id())
}

fn device_key() -> String {
    format!(
        "Software\\Classes\\CLSID\\{VIDEO_INPUT_CATEGORY}\\Instance\\{}",
        class_id()
    )
}

fn check(code: windows::Win32::Foundation::WIN32_ERROR) -> io::Result<()> {
    if code.is_ok() {
        Ok(())
    } else {
        Err(io::Error::from_raw_os_error(code.0 as i32))
    }
}

fn set_string(scope: Scope, key: &str, name: Option<&str>, value: &str) -> io::Result<()> {
    let mut handle = HKEY::default();
    check(unsafe {
        RegCreateKeyExW(
            scope.root(),
            &HSTRING::from(key),
            0,
            PCWSTR::null(),
            REG_OPTION_NON_VOLATILE,
            KEY_WRITE,
            None,
            &mut handle,
            None,
        )
    })?;
    let wide: Vec<u8> = value
        .encode_utf16()
        .chain([0])
        .flat_map(u16::to_le_bytes)
        .collect();
    let name = name.map(HSTRING::from);
    let name = name
        .as_ref()
        .map_or(PCWSTR::null(), |name| PCWSTR(name.as_ptr()));
    let result = check(unsafe { RegSetValueExW(handle, name, 0, REG_SZ, Some(&wide)) });
    unsafe {
        let _ = RegCloseKey(handle);
    }
    result
}

fn get_string(scope: Scope, key: &str, name: Option<&str>) -> Option<String> {
    let mut handle = HKEY::default();
    check(unsafe { RegOpenKeyExW(scope.root(), &HSTRING::from(key), 0, KEY_READ, &mut handle) })
        .ok()?;
    let mut buffer = [0u16; 1024];
    let mut size = std::mem::size_of_val(&buffer) as u32;
    let name = name.map(HSTRING::from);
    let name = name
        .as_ref()
        .map_or(PCWSTR::null(), |name| PCWSTR(name.as_ptr()));
    let result = check(unsafe {
        RegQueryValueExW(
            handle,
            name,
            None,
            None,
            Some(buffer.as_mut_ptr().cast()),
            Some(&mut size),
        )
    });
    unsafe {
        let _ = RegCloseKey(handle);
    }
    result.ok()?;
    let length = buffer
        .iter()
        .position(|&unit| unit == 0)
        .unwrap_or(buffer.len());
    Some(String::from_utf16_lossy(&buffer[..length]))
}

/// Register the camera, served by the library at `library`.
pub fn install(scope: Scope, library: &Path) -> io::Result<()> {
    let library = library.to_str().ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "library path is not valid Unicode",
        )
    })?;
    set_string(scope, &class_key(), None, CAMERA_NAME)?;
    let server = format!("{}\\InprocServer32", class_key());
    set_string(scope, &server, None, library)?;
    set_string(scope, &server, Some("ThreadingModel"), "Both")?;
    set_string(scope, &device_key(), Some("FriendlyName"), CAMERA_NAME)?;
    set_string(scope, &device_key(), Some("CLSID"), &class_id())
}

/// Remove the registration; fine if there was none.
pub fn uninstall(scope: Scope) -> io::Result<()> {
    for key in [device_key(), class_key()] {
        let code = unsafe { RegDeleteTreeW(scope.root(), &HSTRING::from(key)) };
        if code != ERROR_FILE_NOT_FOUND {
            check(code)?;
        }
    }
    Ok(())
}

/// The library the camera is registered with, if it is registered.
pub fn installed(scope: Scope) -> Option<PathBuf> {
    get_string(scope, &device_key(), Some("CLSID"))?;
    get_string(scope, &format!("{}\\InprocServer32", class_key()), None).map(PathBuf::from)
}

/// Path of the library this code was loaded from.
pub fn own_library_path() -> io::Result<PathBuf> {
    let mut module = HMODULE::default();
    let marker = own_library_path as *const u16;
    unsafe {
        GetModuleHandleExW(
            GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
            PCWSTR(marker),
            &mut module,
        )
    }
    .map_err(io::Error::other)?;
    let mut buffer = [0u16; MAX_PATH as usize * 4];
    let length = unsafe { GetModuleFileNameW(module, &mut buffer) } as usize;
    if length == 0 || length >= buffer.len() {
        return Err(io::Error::last_os_error());
    }
    Ok(PathBuf::from(String::from_utf16_lossy(&buffer[..length])))
}
