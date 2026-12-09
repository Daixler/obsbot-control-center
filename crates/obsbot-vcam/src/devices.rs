//! Lists the cameras DirectShow programs can see, to check the set-up.

use windows::core::{w, Result, BSTR, VARIANT};
use windows::Win32::Media::DirectShow::{IBaseFilter, ICreateDevEnum};
use windows::Win32::Media::MediaFoundation::{
    CLSID_SystemDeviceEnum, CLSID_VideoInputDeviceCategory,
};
use windows::Win32::System::Com::StructuredStorage::IPropertyBag;
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, IEnumMoniker, IMoniker, CLSCTX_INPROC_SERVER,
    COINIT_MULTITHREADED,
};

/// One camera: its name, and the error if it could not be loaded.
pub struct Device {
    pub name: String,
    pub loads: Result<()>,
}

/// The names of the cameras, in the order programs number them.
pub fn names() -> Result<Vec<String>> {
    Ok(enumerate(false)?
        .into_iter()
        .map(|device| device.name)
        .collect())
}

/// Every camera in the video capture category, each one loaded as a check.
pub fn list() -> Result<Vec<Device>> {
    enumerate(true)
}

/// Runs on a thread of its own: listing needs COM, and the caller's thread
/// may want COM set up differently (a window's thread does).
fn enumerate(load: bool) -> Result<Vec<Device>> {
    std::thread::spawn(move || enumerate_here(load))
        .join()
        .unwrap_or_else(|_| Ok(Vec::new()))
}

fn enumerate_here(load: bool) -> Result<Vec<Device>> {
    let mut devices = Vec::new();
    unsafe {
        let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
        let enumerator: ICreateDevEnum =
            CoCreateInstance(&CLSID_SystemDeviceEnum, None, CLSCTX_INPROC_SERVER)?;
        let mut monikers: Option<IEnumMoniker> = None;
        enumerator.CreateClassEnumerator(&CLSID_VideoInputDeviceCategory, &mut monikers, 0)?;
        // An empty category gives no enumerator at all.
        let Some(monikers) = monikers else {
            return Ok(devices);
        };
        loop {
            let mut moniker: [Option<IMoniker>; 1] = [None];
            if monikers.Next(&mut moniker, None).0 != 0 {
                break;
            }
            let Some(moniker) = moniker[0].take() else {
                break;
            };
            let name = moniker
                .BindToStorage::<_, _, IPropertyBag>(None, None)
                .and_then(|bag| {
                    let mut value = VARIANT::default();
                    bag.Read(w!("FriendlyName"), &mut value, None)?;
                    BSTR::try_from(&value)
                })
                .map_or_else(|_| "(no name)".to_string(), |name| name.to_string());
            let loads = if load {
                moniker
                    .BindToObject::<_, _, IBaseFilter>(None, None)
                    .map(|_| ())
            } else {
                Ok(())
            };
            devices.push(Device { name, loads });
        }
    }
    Ok(devices)
}
