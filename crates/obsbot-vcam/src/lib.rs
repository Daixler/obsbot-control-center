//! OBSBOT Virtual Camera for Windows.
//!
//! A DirectShow source filter that other programs list as a webcam. It shows
//! the frames the effects worker writes into a shared memory block; the
//! layout of that block is described in [`shared`]. Until a sender is
//! running the camera shows a dark picture.
//!
//! The crate builds to nothing on other systems, so the workspace still
//! builds there.
#![cfg(windows)]
#![allow(non_snake_case)]

pub mod convert;
pub mod devices;
mod filter;
pub mod registry;
pub mod shared;

use std::ffi::c_void;

use windows::core::{Interface, GUID, HRESULT};
use windows::Win32::Foundation::{CLASS_E_CLASSNOTAVAILABLE, E_FAIL, E_POINTER, S_FALSE, S_OK};
use windows::Win32::System::Com::IClassFactory;

/// The name programs show for the camera.
pub const CAMERA_NAME: &str = "OBSBOT Virtual Camera";

/// Class id of the camera filter.
pub const CLSID_OBSBOT_VIRTUAL_CAMERA: GUID =
    GUID::from_u128(0x7b2e9c41_5d3a_4f86_a1c7_3e9d0b6f2a58);

#[no_mangle]
unsafe extern "system" fn DllGetClassObject(
    rclsid: *const GUID,
    riid: *const GUID,
    ppv: *mut *mut c_void,
) -> HRESULT {
    if rclsid.is_null() || riid.is_null() || ppv.is_null() {
        return E_POINTER;
    }
    *ppv = std::ptr::null_mut();
    if *rclsid != CLSID_OBSBOT_VIRTUAL_CAMERA {
        return CLASS_E_CLASSNOTAVAILABLE;
    }
    let factory: IClassFactory = filter::Factory.into();
    factory.query(riid, ppv)
}

/// The filter runs a thread of its own, so the library stays loaded.
#[no_mangle]
extern "system" fn DllCanUnloadNow() -> HRESULT {
    S_FALSE
}

/// `regsvr32 obsbot_camera.dll`, run as administrator: register for all users.
#[no_mangle]
extern "system" fn DllRegisterServer() -> HRESULT {
    let registered = registry::own_library_path()
        .and_then(|path| registry::install(registry::Scope::AllUsers, &path));
    if registered.is_ok() {
        S_OK
    } else {
        E_FAIL
    }
}

#[no_mangle]
extern "system" fn DllUnregisterServer() -> HRESULT {
    if registry::uninstall(registry::Scope::AllUsers).is_ok() {
        S_OK
    } else {
        E_FAIL
    }
}
