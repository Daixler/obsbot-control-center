//! The shared memory block that carries frames from the sender to the camera.
//!
//! The block is named [`MAPPING_NAME`] and always [`MAPPING_SIZE`] bytes, big
//! enough for a 4K frame, so a sender can change its resolution while a
//! program still has the camera open. All fields are little-endian:
//!
//! | Offset | Type | Meaning |
//! | --- | --- | --- |
//! | 0 | u32 | magic, `OBSV` |
//! | 4 | u32 | layout version, 1 |
//! | 8 | u32 | frame width |
//! | 12 | u32 | frame height |
//! | 16 | u32 | frames per second the sender aims for |
//! | 20 | u32 | sequence lock: odd while the sender is writing |
//! | 24 | u64 | number of frames written |
//! | 32 | u64 | `GetTickCount64` of the last frame, to notice a dead sender |
//! | 40 | u32 | number of programs showing the camera right now |
//! | 64 | bytes | the frame: BGR, 3 bytes a pixel, top row first |
//!
//! `effects/wincam.py` writes the same layout.

use std::io;
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::time::{Duration, Instant};

use windows::core::{w, PCWSTR};
use windows::Win32::Foundation::{CloseHandle, HANDLE, INVALID_HANDLE_VALUE};
use windows::Win32::System::Memory::{
    CreateFileMappingW, MapViewOfFile, OpenFileMappingW, UnmapViewOfFile, FILE_MAP_ALL_ACCESS,
    MEMORY_MAPPED_VIEW_ADDRESS, PAGE_READWRITE,
};
use windows::Win32::System::SystemInformation::GetTickCount64;

pub const MAPPING_NAME: &str = "Local\\ObsbotVirtualCamera";
const MAPPING_NAME_W: PCWSTR = w!("Local\\ObsbotVirtualCamera");
pub const MAGIC: u32 = u32::from_le_bytes(*b"OBSV");
pub const VERSION: u32 = 1;
pub const HEADER_SIZE: usize = 64;
pub const MAX_WIDTH: u32 = 3840;
pub const MAX_HEIGHT: u32 = 2160;
pub const MAPPING_SIZE: usize = HEADER_SIZE + (MAX_WIDTH * MAX_HEIGHT * 3) as usize;

const OFFSET_MAGIC: usize = 0;
const OFFSET_VERSION: usize = 4;
const OFFSET_WIDTH: usize = 8;
const OFFSET_HEIGHT: usize = 12;
const OFFSET_FPS: usize = 16;
const OFFSET_SEQUENCE: usize = 20;
const OFFSET_FRAMES: usize = 24;
const OFFSET_HEARTBEAT: usize = 32;
const OFFSET_VIEWERS: usize = 40;

/// A sender that has not written for this long counts as gone.
const STALE_MS: u64 = 2000;

struct Mapping {
    handle: HANDLE,
    view: *mut u8,
}

// The block is only touched through atomics and the sequence lock.
unsafe impl Send for Mapping {}

impl Mapping {
    fn create() -> io::Result<Self> {
        let handle = unsafe {
            CreateFileMappingW(
                INVALID_HANDLE_VALUE,
                None,
                PAGE_READWRITE,
                0,
                MAPPING_SIZE as u32,
                MAPPING_NAME_W,
            )
        }
        .map_err(io::Error::other)?;
        Self::map(handle)
    }

    fn open() -> Option<Self> {
        let handle =
            unsafe { OpenFileMappingW(FILE_MAP_ALL_ACCESS.0, false, MAPPING_NAME_W) }.ok()?;
        Self::map(handle).ok()
    }

    fn map(handle: HANDLE) -> io::Result<Self> {
        let view = unsafe { MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, MAPPING_SIZE) };
        if view.Value.is_null() {
            let error = io::Error::last_os_error();
            unsafe {
                let _ = CloseHandle(handle);
            }
            return Err(error);
        }
        Ok(Self {
            handle,
            view: view.Value.cast(),
        })
    }

    fn u32_at(&self, offset: usize) -> &AtomicU32 {
        unsafe { &*self.view.add(offset).cast::<AtomicU32>() }
    }

    fn u64_at(&self, offset: usize) -> &AtomicU64 {
        unsafe { &*self.view.add(offset).cast::<AtomicU64>() }
    }

    fn pixels(&self) -> *mut u8 {
        unsafe { self.view.add(HEADER_SIZE) }
    }

    fn live(&self) -> bool {
        self.u32_at(OFFSET_MAGIC).load(Ordering::Acquire) == MAGIC
            && self.u32_at(OFFSET_VERSION).load(Ordering::Acquire) == VERSION
            && unsafe { GetTickCount64() }
                .saturating_sub(self.u64_at(OFFSET_HEARTBEAT).load(Ordering::Acquire))
                < STALE_MS
    }

    fn size(&self) -> Option<(u32, u32)> {
        let width = self.u32_at(OFFSET_WIDTH).load(Ordering::Acquire);
        let height = self.u32_at(OFFSET_HEIGHT).load(Ordering::Acquire);
        ((1..=MAX_WIDTH).contains(&width) && (1..=MAX_HEIGHT).contains(&height))
            .then_some((width, height))
    }
}

impl Drop for Mapping {
    fn drop(&mut self) {
        unsafe {
            let _ = UnmapViewOfFile(MEMORY_MAPPED_VIEW_ADDRESS {
                Value: self.view.cast(),
            });
            let _ = CloseHandle(self.handle);
        }
    }
}

/// The sending side: publishes frames for the camera to show.
pub struct Writer {
    mapping: Mapping,
    width: u32,
    height: u32,
}

impl Writer {
    pub fn new(width: u32, height: u32, fps: u32) -> io::Result<Self> {
        if !(1..=MAX_WIDTH).contains(&width) || !(1..=MAX_HEIGHT).contains(&height) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "frame size out of range",
            ));
        }
        let mapping = Mapping::create()?;
        mapping
            .u32_at(OFFSET_SEQUENCE)
            .fetch_add(1, Ordering::AcqRel);
        mapping.u32_at(OFFSET_WIDTH).store(width, Ordering::Release);
        mapping
            .u32_at(OFFSET_HEIGHT)
            .store(height, Ordering::Release);
        mapping.u32_at(OFFSET_FPS).store(fps, Ordering::Release);
        mapping
            .u32_at(OFFSET_VERSION)
            .store(VERSION, Ordering::Release);
        mapping.u32_at(OFFSET_MAGIC).store(MAGIC, Ordering::Release);
        mapping
            .u32_at(OFFSET_SEQUENCE)
            .fetch_add(1, Ordering::AcqRel);
        Ok(Self {
            mapping,
            width,
            height,
        })
    }

    /// Publish one BGR frame of the size given to [`Writer::new`].
    pub fn write(&mut self, bgr: &[u8]) -> io::Result<()> {
        let size = (self.width * self.height * 3) as usize;
        if bgr.len() != size {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "frame has the wrong size",
            ));
        }
        let mapping = &self.mapping;
        mapping
            .u32_at(OFFSET_SEQUENCE)
            .fetch_add(1, Ordering::AcqRel);
        unsafe { std::ptr::copy_nonoverlapping(bgr.as_ptr(), mapping.pixels(), size) };
        mapping.u64_at(OFFSET_FRAMES).fetch_add(1, Ordering::AcqRel);
        mapping
            .u64_at(OFFSET_HEARTBEAT)
            .store(unsafe { GetTickCount64() }, Ordering::Release);
        mapping
            .u32_at(OFFSET_SEQUENCE)
            .fetch_add(1, Ordering::AcqRel);
        Ok(())
    }

    /// How many programs are showing the camera.
    pub fn viewers(&self) -> u32 {
        self.mapping.u32_at(OFFSET_VIEWERS).load(Ordering::Acquire)
    }
}

/// How many programs are showing the camera, as far as a running sender's
/// block records it; 0 when nobody is sending.
pub fn viewers() -> u32 {
    Mapping::open().map_or(0, |mapping| {
        mapping.u32_at(OFFSET_VIEWERS).load(Ordering::Acquire)
    })
}

/// The camera side: reads the newest frame, if a sender is running.
pub struct Reader {
    mapping: Option<Mapping>,
    tried: Option<Instant>,
    counted: bool,
}

impl Reader {
    pub fn new() -> Self {
        Self {
            mapping: None,
            tried: None,
            counted: false,
        }
    }

    fn mapping(&mut self) -> Option<&Mapping> {
        if self.mapping.is_none()
            && self
                .tried
                .map_or(true, |at| at.elapsed() > Duration::from_millis(500))
        {
            self.tried = Some(Instant::now());
            self.mapping = Mapping::open();
        }
        self.mapping.as_ref()
    }

    /// The size a running sender publishes.
    pub fn live_size(&mut self) -> Option<(u32, u32)> {
        let mapping = self.mapping()?;
        if mapping.live() {
            mapping.size()
        } else {
            None
        }
    }

    /// Tell the sender that a program is showing the camera, until dropped.
    pub fn watch(&mut self) {
        if self.counted {
            return;
        }
        if let Some(mapping) = self.mapping() {
            mapping
                .u32_at(OFFSET_VIEWERS)
                .fetch_add(1, Ordering::AcqRel);
            self.counted = true;
        }
    }

    /// Copy the newest frame into `frame`; `None` while nobody is sending.
    pub fn read(&mut self, frame: &mut Vec<u8>) -> Option<(u32, u32)> {
        let mapping = self.mapping()?;
        if !mapping.live() {
            return None;
        }
        for _ in 0..4 {
            let before = mapping.u32_at(OFFSET_SEQUENCE).load(Ordering::Acquire);
            if before & 1 == 1 {
                std::thread::yield_now();
                continue;
            }
            let (width, height) = mapping.size()?;
            let size = (width * height * 3) as usize;
            frame.resize(size, 0);
            unsafe { std::ptr::copy_nonoverlapping(mapping.pixels(), frame.as_mut_ptr(), size) };
            if mapping.u32_at(OFFSET_SEQUENCE).load(Ordering::Acquire) == before {
                return Some((width, height));
            }
        }
        None
    }
}

impl Default for Reader {
    fn default() -> Self {
        Self::new()
    }
}

impl Drop for Reader {
    fn drop(&mut self) {
        if let (true, Some(mapping)) = (self.counted, &self.mapping) {
            mapping
                .u32_at(OFFSET_VIEWERS)
                .fetch_sub(1, Ordering::AcqRel);
        }
    }
}
