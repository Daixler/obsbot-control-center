//! The DirectShow source filter: one filter with one capture pin.
//!
//! A program that opens the camera builds a filter graph, connects our pin
//! to its own input pin and runs the graph. While it runs, a thread of ours
//! hands it one picture per frame interval.

use std::ffi::c_void;
use std::mem::{size_of, ManuallyDrop};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use windows::core::{
    implement, ComObject, Error, IUnknown, IUnknownImpl, Interface, Result, Weak, GUID, HRESULT,
    PCWSTR, PWSTR,
};
use windows::Win32::Foundation::{
    BOOL, CLASS_E_NOAGGREGATION, E_FAIL, E_INVALIDARG, E_NOTIMPL, E_OUTOFMEMORY, E_POINTER,
    E_UNEXPECTED, RECT, SIZE, S_FALSE, S_OK,
};
use windows::Win32::Graphics::Gdi::BITMAPINFOHEADER;
use windows::Win32::Media::DirectShow::{
    IAMFilterMiscFlags, IAMFilterMiscFlags_Impl, IAMStreamConfig, IAMStreamConfig_Impl,
    IBaseFilter, IBaseFilter_Impl, IEnumMediaTypes, IEnumMediaTypes_Impl, IEnumPins,
    IEnumPins_Impl, IFilterGraph, IMediaFilter_Impl, IMediaSample, IMemAllocator, IMemInputPin,
    IPin, IPin_Impl, State_Paused, State_Running, State_Stopped, ALLOCATOR_PROPERTIES,
    AM_FILTER_MISC_FLAGS_IS_SOURCE, FILTER_INFO, FILTER_STATE, PINDIR_OUTPUT, PIN_DIRECTION,
    PIN_INFO, VFW_E_ALREADY_CONNECTED, VFW_E_INVALIDMEDIATYPE, VFW_E_NOT_CONNECTED,
    VFW_E_NOT_FOUND, VFW_E_NOT_STOPPED, VFW_E_NO_ACCEPTABLE_TYPES, VFW_E_NO_ALLOCATOR,
    VIDEO_STREAM_CONFIG_CAPS,
};
use windows::Win32::Media::IReferenceClock;
use windows::Win32::Media::KernelStreaming::{IKsPropertySet, IKsPropertySet_Impl};
use windows::Win32::Media::MediaFoundation::{
    AMPROPSETID_Pin, CLSID_MemoryAllocator, FORMAT_VideoInfo, MEDIATYPE_Video, AM_MEDIA_TYPE,
    MEDIASUBTYPE_RGB24, MEDIASUBTYPE_YUY2, PIN_CATEGORY_CAPTURE, VIDEOINFOHEADER,
};
use windows::Win32::System::Com::{
    CoCreateInstance, CoTaskMemAlloc, CoTaskMemFree, IClassFactory, IClassFactory_Impl,
    IPersist_Impl, CLSCTX_INPROC_SERVER,
};

use crate::convert::{fill_idle, Pixel, Scaler};
use crate::shared::Reader;
use crate::{CAMERA_NAME, CLSID_OBSBOT_VIRTUAL_CAMERA};

/// Append a line to the file named by `OBSBOT_VCAM_LOG`, if that is set in
/// the program showing the camera. For finding out why one will not.
macro_rules! trace {
    ($($argument:tt)*) => {
        if let Some(path) = std::env::var_os("OBSBOT_VCAM_LOG") {
            use std::io::Write;
            if let Ok(mut file) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
                let _ = writeln!(file, $($argument)*);
            }
        }
    };
}

const PIN_NAME: &str = "Capture";
const FPS: i64 = 30;
/// Frame interval in the 100 ns units DirectShow counts in.
const FRAME_INTERVAL: i64 = 10_000_000 / FPS;
const KSPROPERTY_SUPPORT_GET: u32 = 1;
const AMPROPERTY_PIN_CATEGORY: u32 = 0;
const FOURCC_YUY2: u32 = u32::from_le_bytes(*b"YUY2");

/// Sizes offered to programs; a running sender's own size is put first.
const SIZES: [(u32, u32); 5] = [
    (1280, 720),
    (1920, 1080),
    (960, 540),
    (640, 360),
    (640, 480),
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Format {
    width: u32,
    height: u32,
    pixel: Pixel,
}

impl Format {
    fn bytes(self) -> u32 {
        self.pixel.bytes(self.width, self.height) as u32
    }

    fn subtype(self) -> GUID {
        match self.pixel {
            Pixel::Yuy2 => MEDIASUBTYPE_YUY2,
            Pixel::Rgb24 => MEDIASUBTYPE_RGB24,
        }
    }

    fn video_info(self) -> VIDEOINFOHEADER {
        let (bits, compression) = match self.pixel {
            Pixel::Yuy2 => (16, FOURCC_YUY2),
            Pixel::Rgb24 => (24, 0),
        };
        VIDEOINFOHEADER {
            rcSource: RECT::default(),
            rcTarget: RECT::default(),
            dwBitRate: self.bytes() * 8 * FPS as u32,
            dwBitErrorRate: 0,
            AvgTimePerFrame: FRAME_INTERVAL,
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: self.width as i32,
                biHeight: self.height as i32,
                biPlanes: 1,
                biBitCount: bits,
                biCompression: compression,
                biSizeImage: self.bytes(),
                ..Default::default()
            },
        }
    }

    /// A media type whose format block the caller frees with `CoTaskMemFree`.
    fn media_type(self) -> Result<AM_MEDIA_TYPE> {
        let info =
            unsafe { CoTaskMemAlloc(size_of::<VIDEOINFOHEADER>()) }.cast::<VIDEOINFOHEADER>();
        if info.is_null() {
            return Err(E_OUTOFMEMORY.into());
        }
        unsafe { info.write(self.video_info()) };
        Ok(AM_MEDIA_TYPE {
            majortype: MEDIATYPE_Video,
            subtype: self.subtype(),
            bFixedSizeSamples: BOOL(1),
            bTemporalCompression: BOOL(0),
            lSampleSize: self.bytes(),
            formattype: FORMAT_VideoInfo,
            pUnk: ManuallyDrop::new(None),
            cbFormat: size_of::<VIDEOINFOHEADER>() as u32,
            pbFormat: info.cast(),
        })
    }

    /// The same, with the media type itself allocated for the caller too.
    fn media_type_alloc(self) -> Result<*mut AM_MEDIA_TYPE> {
        let media_type = self.media_type()?;
        let block = unsafe { CoTaskMemAlloc(size_of::<AM_MEDIA_TYPE>()) }.cast::<AM_MEDIA_TYPE>();
        if block.is_null() {
            unsafe { CoTaskMemFree(Some(media_type.pbFormat.cast())) };
            return Err(E_OUTOFMEMORY.into());
        }
        unsafe { block.write(media_type) };
        Ok(block)
    }

    fn caps(self) -> VIDEO_STREAM_CONFIG_CAPS {
        let size = SIZE {
            cx: self.width as i32,
            cy: self.height as i32,
        };
        let bits = (self.bytes() * 8 * FPS as u32) as i32;
        VIDEO_STREAM_CONFIG_CAPS {
            guid: FORMAT_VideoInfo,
            InputSize: size,
            MinCroppingSize: size,
            MaxCroppingSize: size,
            MinOutputSize: size,
            MaxOutputSize: size,
            MinFrameInterval: FRAME_INTERVAL,
            MaxFrameInterval: FRAME_INTERVAL,
            MinBitsPerSecond: bits,
            MaxBitsPerSecond: bits,
            ..Default::default()
        }
    }
}

fn offered_formats() -> Vec<Format> {
    let mut sizes = SIZES.to_vec();
    if let Some((width, height)) = Reader::new().live_size() {
        // RGB rows must be a multiple of four bytes, YUY2 pairs need even sizes.
        if width % 4 == 0 && height % 2 == 0 {
            sizes.retain(|&size| size != (width, height));
            sizes.insert(0, (width, height));
        }
    }
    let mut formats = Vec::new();
    for pixel in [Pixel::Yuy2, Pixel::Rgb24] {
        formats.extend(sizes.iter().map(|&(width, height)| Format {
            width,
            height,
            pixel,
        }));
    }
    formats
}

/// Which of `formats` a fully specified media type describes.
unsafe fn find_format(formats: &[Format], media_type: *const AM_MEDIA_TYPE) -> Option<usize> {
    let media_type = media_type.as_ref()?;
    if media_type.majortype != MEDIATYPE_Video
        || media_type.formattype != FORMAT_VideoInfo
        || media_type.pbFormat.is_null()
        || (media_type.cbFormat as usize) < size_of::<VIDEOINFOHEADER>()
    {
        return None;
    }
    let header = media_type
        .pbFormat
        .cast::<VIDEOINFOHEADER>()
        .read_unaligned()
        .bmiHeader;
    formats.iter().position(|format| {
        format.subtype() == media_type.subtype
            && format.width as i32 == header.biWidth
            && format.height as i32 == header.biHeight.abs()
    })
}

fn wide_name<const N: usize>(text: &str) -> [u16; N] {
    let mut name = [0u16; N];
    for (slot, unit) in name.iter_mut().zip(text.encode_utf16().take(N - 1)) {
        *slot = unit;
    }
    name
}

struct Connection {
    peer: IPin,
    input: IMemInputPin,
    allocator: IMemAllocator,
    format: Format,
}

struct Worker {
    stop: Arc<AtomicBool>,
    thread: JoinHandle<()>,
}

struct Inner {
    state: FILTER_STATE,
    /// Not reference-counted: the graph owns the filter, not the other way round.
    graph: *mut c_void,
    name: String,
    clock: Option<IReferenceClock>,
    filter: Option<Weak<IBaseFilter>>,
    connection: Option<Connection>,
    preferred: Option<usize>,
    worker: Option<Worker>,
}

/// State the filter and its pin share.
struct Shared {
    inner: Mutex<Inner>,
    formats: Vec<Format>,
}

// DirectShow calls filters from several threads; everything is behind the mutex.
unsafe impl Send for Shared {}
unsafe impl Sync for Shared {}

/// What the streaming thread needs; the interfaces are free-threaded.
struct Stream {
    input: IMemInputPin,
    allocator: IMemAllocator,
    format: Format,
}

unsafe impl Send for Stream {}

impl Shared {
    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// Formats in the order we would like them tried.
    fn ordered_formats(&self) -> Vec<Format> {
        let preferred = self.lock().preferred;
        let mut formats = self.formats.clone();
        if let Some(index) = preferred {
            let format = formats.remove(index);
            formats.insert(0, format);
        }
        formats
    }

    fn start_streaming(&self, inner: &mut Inner) {
        if inner.worker.is_some() {
            return;
        }
        let Some(connection) = &inner.connection else {
            return;
        };
        let stream = Stream {
            input: connection.input.clone(),
            allocator: connection.allocator.clone(),
            format: connection.format,
        };
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        if let Ok(thread) = std::thread::Builder::new()
            .name("obsbot-vcam".into())
            .spawn(move || deliver(stream, flag))
        {
            inner.worker = Some(Worker { stop, thread });
        }
    }

    /// Stop the streaming thread; call without holding the lock.
    fn stop_streaming(&self) {
        let worker = self.lock().worker.take();
        if let Some(worker) = worker {
            worker.stop.store(true, Ordering::Release);
            let _ = worker.thread.join();
        }
    }
}

/// The streaming thread: one picture per frame interval until told to stop.
fn deliver(stream: Stream, stop: Arc<AtomicBool>) {
    let Format {
        width,
        height,
        pixel,
    } = stream.format;
    trace!("streaming {:?}", stream.format);
    let mut reader = Reader::new();
    let mut frame = Vec::new();
    let mut scaler: Option<Scaler> = None;
    let started = Instant::now();
    let mut count: i64 = 0;
    while !stop.load(Ordering::Acquire) {
        let mut sample: Option<IMediaSample> = None;
        if unsafe { stream.allocator.GetBuffer(&mut sample, None, None, 0) }.is_err() {
            break;
        }
        let Some(sample) = sample else { break };
        let Ok(pointer) = (unsafe { sample.GetPointer() }) else {
            break;
        };
        let size = pixel.bytes(width, height);
        if pointer.is_null() || (unsafe { sample.GetSize() } as usize) < size {
            break;
        }
        let out = unsafe { std::slice::from_raw_parts_mut(pointer, size) };
        reader.watch();
        match reader.read(&mut frame) {
            Some(source) => {
                if !scaler
                    .as_ref()
                    .is_some_and(|scaler| scaler.fits(source, (width, height)))
                {
                    scaler = Some(Scaler::new(source, (width, height)));
                }
                if let Some(scaler) = &scaler {
                    scaler.render(&frame, pixel, out);
                }
            }
            None => fill_idle(pixel, out),
        }
        let begin = count * FRAME_INTERVAL;
        let end = begin + FRAME_INTERVAL;
        unsafe {
            let _ = sample.SetActualDataLength(size as i32);
            let _ = sample.SetTime(Some(&begin), Some(&end));
            let _ = sample.SetSyncPoint(BOOL(1));
            let _ = sample.SetDiscontinuity(BOOL((count == 0) as i32));
            if let Err(error) = stream.input.Receive(&sample) {
                trace!("the program refused a frame: {error:?}");
                break;
            }
        }
        drop(sample);
        count += 1;
        let due = started + Duration::from_nanos((count * FRAME_INTERVAL * 100) as u64);
        std::thread::sleep(due.saturating_duration_since(Instant::now()));
    }
}

// ---- class factory ----

#[implement(IClassFactory)]
pub struct Factory;

impl IClassFactory_Impl for Factory_Impl {
    fn CreateInstance(
        &self,
        outer: Option<&IUnknown>,
        iid: *const GUID,
        object: *mut *mut c_void,
    ) -> Result<()> {
        if object.is_null() || iid.is_null() {
            return Err(E_POINTER.into());
        }
        unsafe { *object = std::ptr::null_mut() };
        if outer.is_some() {
            return Err(CLASS_E_NOAGGREGATION.into());
        }
        let shared = Arc::new(Shared {
            inner: Mutex::new(Inner {
                state: State_Stopped,
                graph: std::ptr::null_mut(),
                name: CAMERA_NAME.to_string(),
                clock: None,
                filter: None,
                connection: None,
                preferred: None,
                worker: None,
            }),
            formats: offered_formats(),
        });
        let pin: IPin = ComObject::new(Pin {
            shared: shared.clone(),
        })
        .to_interface();
        let filter: IBaseFilter = ComObject::new(Filter {
            shared: shared.clone(),
            pin,
        })
        .to_interface();
        shared.lock().filter = Some(filter.downgrade()?);
        trace!(
            "camera created in {:?}",
            std::env::current_exe().unwrap_or_default()
        );
        unsafe { filter.query(iid, object).ok() }
    }

    fn LockServer(&self, _lock: BOOL) -> Result<()> {
        Ok(())
    }
}

// ---- filter ----

#[implement(IBaseFilter, IAMFilterMiscFlags)]
struct Filter {
    shared: Arc<Shared>,
    pin: IPin,
}

impl Drop for Filter {
    fn drop(&mut self) {
        self.shared.stop_streaming();
    }
}

impl IPersist_Impl for Filter_Impl {
    fn GetClassID(&self) -> Result<GUID> {
        Ok(CLSID_OBSBOT_VIRTUAL_CAMERA)
    }
}

impl IMediaFilter_Impl for Filter_Impl {
    fn Stop(&self) -> Result<()> {
        trace!("Stop");
        self.shared.stop_streaming();
        let mut inner = self.shared.lock();
        if let Some(connection) = &inner.connection {
            unsafe {
                let _ = connection.allocator.Decommit();
            }
        }
        inner.state = State_Stopped;
        Ok(())
    }

    fn Pause(&self) -> Result<()> {
        // Frames flow while paused too: the graph only counts the pause as
        // complete once the renderer has been handed a first picture.
        trace!("Pause");
        let mut inner = self.shared.lock();
        if inner.state == State_Stopped {
            if let Some(connection) = &inner.connection {
                let committed = unsafe { connection.allocator.Commit() };
                trace!("allocator commit: {committed:?}");
                committed?;
            }
        }
        self.shared.start_streaming(&mut inner);
        inner.state = State_Paused;
        Ok(())
    }

    fn Run(&self, _start: i64) -> Result<()> {
        trace!("Run");
        let mut inner = self.shared.lock();
        if inner.state == State_Stopped {
            if let Some(connection) = &inner.connection {
                unsafe { connection.allocator.Commit()? };
            }
        }
        self.shared.start_streaming(&mut inner);
        inner.state = State_Running;
        Ok(())
    }

    fn GetState(&self, _timeout: u32) -> Result<FILTER_STATE> {
        Ok(self.shared.lock().state)
    }

    fn SetSyncSource(&self, clock: Option<&IReferenceClock>) -> Result<()> {
        self.shared.lock().clock = clock.cloned();
        Ok(())
    }

    fn GetSyncSource(&self) -> Result<IReferenceClock> {
        self.shared
            .lock()
            .clock
            .clone()
            .ok_or_else(|| Error::from(E_FAIL))
    }
}

impl IBaseFilter_Impl for Filter_Impl {
    fn EnumPins(&self) -> Result<IEnumPins> {
        Ok(PinEnumerator {
            pin: self.pin.clone(),
            position: Mutex::new(0),
        }
        .into())
    }

    fn FindPin(&self, id: &PCWSTR) -> Result<IPin> {
        if !id.is_null() && unsafe { id.to_string() }.is_ok_and(|id| id == PIN_NAME) {
            Ok(self.pin.clone())
        } else {
            Err(VFW_E_NOT_FOUND.into())
        }
    }

    fn QueryFilterInfo(&self, info: *mut FILTER_INFO) -> Result<()> {
        if info.is_null() {
            return Err(E_POINTER.into());
        }
        let inner = self.shared.lock();
        let graph = unsafe { IFilterGraph::from_raw_borrowed(&inner.graph) }.cloned();
        unsafe {
            info.write(FILTER_INFO {
                achName: wide_name(&inner.name),
                pGraph: ManuallyDrop::new(graph),
            })
        };
        Ok(())
    }

    fn JoinFilterGraph(&self, graph: Option<&IFilterGraph>, name: &PCWSTR) -> Result<()> {
        let mut inner = self.shared.lock();
        inner.graph = graph.map_or(std::ptr::null_mut(), |graph| graph.as_raw());
        if !name.is_null() {
            if let Ok(name) = unsafe { name.to_string() } {
                inner.name = name;
            }
        }
        Ok(())
    }

    fn QueryVendorInfo(&self) -> Result<PWSTR> {
        Err(E_NOTIMPL.into())
    }
}

impl IAMFilterMiscFlags_Impl for Filter_Impl {
    fn GetMiscFlags(&self) -> u32 {
        AM_FILTER_MISC_FLAGS_IS_SOURCE.0 as u32
    }
}

// ---- pin ----

#[implement(IPin, IAMStreamConfig, IKsPropertySet)]
struct Pin {
    shared: Arc<Shared>,
}

impl Pin_Impl {
    /// Offer `format` to the other pin and agree on how samples are passed.
    unsafe fn try_connect(&self, peer: &IPin, format: Format) -> Result<Connection> {
        let this: IPin = self.to_interface();
        let media_type = format.media_type()?;
        let accepted = peer.ReceiveConnection(&this, &media_type);
        CoTaskMemFree(Some(media_type.pbFormat.cast()));
        trace!("offer {format:?}: {accepted:?}");
        accepted?;
        let negotiated = (|| -> Result<Connection> {
            let input: IMemInputPin = peer.cast()?;
            let allocator: IMemAllocator = match input.GetAllocator() {
                Ok(allocator) => allocator,
                Err(_) => CoCreateInstance(&CLSID_MemoryAllocator, None, CLSCTX_INPROC_SERVER)?,
            };
            let mut wanted = input.GetAllocatorRequirements().unwrap_or_default();
            wanted.cBuffers = wanted.cBuffers.max(1);
            wanted.cbBuffer = wanted.cbBuffer.max(format.bytes() as i32);
            wanted.cbAlign = wanted.cbAlign.max(1);
            let granted: ALLOCATOR_PROPERTIES = allocator.SetProperties(&wanted)?;
            trace!("allocator: wanted {wanted:?}, granted {granted:?}");
            if granted.cbBuffer < format.bytes() as i32 {
                return Err(VFW_E_NO_ALLOCATOR.into());
            }
            input.NotifyAllocator(&allocator, BOOL(0))?;
            Ok(Connection {
                peer: peer.clone(),
                input,
                allocator,
                format,
            })
        })();
        if let Err(error) = &negotiated {
            trace!("allocator negotiation failed: {error:?}");
            let _ = peer.Disconnect();
        }
        negotiated
    }
}

impl IPin_Impl for Pin_Impl {
    fn Connect(&self, peer: Option<&IPin>, media_type: *const AM_MEDIA_TYPE) -> Result<()> {
        let peer = peer.ok_or_else(|| Error::from(E_POINTER))?;
        {
            let inner = self.shared.lock();
            if inner.connection.is_some() {
                return Err(VFW_E_ALREADY_CONNECTED.into());
            }
            if inner.state != State_Stopped {
                return Err(VFW_E_NOT_STOPPED.into());
            }
        }
        // The caller may name a whole format, part of one, or nothing at all.
        let wanted = unsafe { media_type.as_ref() };
        trace!(
            "Connect, asked for {:?}",
            wanted.map(|wanted| (wanted.majortype, wanted.subtype, wanted.formattype))
        );
        let mut candidates = self.shared.ordered_formats();
        if let Some(wanted) = wanted {
            if let Some(index) = unsafe { find_format(&self.shared.formats, media_type) } {
                candidates = vec![self.shared.formats[index]];
            } else {
                if wanted.majortype != GUID::zeroed() && wanted.majortype != MEDIATYPE_Video {
                    return Err(VFW_E_NO_ACCEPTABLE_TYPES.into());
                }
                if wanted.subtype != GUID::zeroed() {
                    candidates.retain(|format| format.subtype() == wanted.subtype);
                }
                if wanted.formattype != GUID::zeroed() && !wanted.pbFormat.is_null() {
                    // A complete format we do not offer.
                    candidates.clear();
                }
            }
        }
        // The lock is not held here: the other pin calls back into this one.
        for format in candidates {
            if let Ok(connection) = unsafe { self.try_connect(peer, format) } {
                self.shared.lock().connection = Some(connection);
                return Ok(());
            }
        }
        trace!("Connect: no format was accepted");
        Err(VFW_E_NO_ACCEPTABLE_TYPES.into())
    }

    fn ReceiveConnection(
        &self,
        _connector: Option<&IPin>,
        _media_type: *const AM_MEDIA_TYPE,
    ) -> Result<()> {
        Err(E_UNEXPECTED.into())
    }

    fn Disconnect(&self) -> Result<()> {
        let mut inner = self.shared.lock();
        trace!("Disconnect");
        if inner.state != State_Stopped {
            return Err(VFW_E_NOT_STOPPED.into());
        }
        if let Some(connection) = inner.connection.take() {
            unsafe {
                let _ = connection.allocator.Decommit();
            }
        }
        Ok(())
    }

    fn ConnectedTo(&self) -> Result<IPin> {
        let inner = self.shared.lock();
        inner
            .connection
            .as_ref()
            .map(|connection| connection.peer.clone())
            .ok_or_else(|| VFW_E_NOT_CONNECTED.into())
    }

    fn ConnectionMediaType(&self, media_type: *mut AM_MEDIA_TYPE) -> Result<()> {
        if media_type.is_null() {
            return Err(E_POINTER.into());
        }
        let format = self
            .shared
            .lock()
            .connection
            .as_ref()
            .map(|connection| connection.format);
        match format {
            Some(format) => {
                unsafe { media_type.write(format.media_type()?) };
                Ok(())
            }
            None => {
                unsafe { media_type.write_bytes(0, 1) };
                Err(VFW_E_NOT_CONNECTED.into())
            }
        }
    }

    fn QueryPinInfo(&self, info: *mut PIN_INFO) -> Result<()> {
        if info.is_null() {
            return Err(E_POINTER.into());
        }
        let filter = self.shared.lock().filter.as_ref().and_then(Weak::upgrade);
        unsafe {
            info.write(PIN_INFO {
                pFilter: ManuallyDrop::new(filter),
                dir: PINDIR_OUTPUT,
                achName: wide_name(PIN_NAME),
            })
        };
        Ok(())
    }

    fn QueryDirection(&self) -> Result<PIN_DIRECTION> {
        Ok(PINDIR_OUTPUT)
    }

    fn QueryId(&self) -> Result<PWSTR> {
        let id: Vec<u16> = PIN_NAME.encode_utf16().chain([0]).collect();
        let block = unsafe { CoTaskMemAlloc(id.len() * 2) }.cast::<u16>();
        if block.is_null() {
            return Err(E_OUTOFMEMORY.into());
        }
        unsafe { std::ptr::copy_nonoverlapping(id.as_ptr(), block, id.len()) };
        Ok(PWSTR(block))
    }

    fn QueryAccept(&self, media_type: *const AM_MEDIA_TYPE) -> HRESULT {
        let found = unsafe { find_format(&self.shared.formats, media_type) };
        trace!(
            "QueryAccept: {:?}",
            found.map(|index| self.shared.formats[index])
        );
        if found.is_some() {
            S_OK
        } else {
            S_FALSE
        }
    }

    fn EnumMediaTypes(&self) -> Result<IEnumMediaTypes> {
        Ok(MediaTypeEnumerator {
            formats: self.shared.ordered_formats(),
            position: Mutex::new(0),
        }
        .into())
    }

    fn QueryInternalConnections(&self, _pins: *mut Option<IPin>, _count: *mut u32) -> Result<()> {
        Err(E_NOTIMPL.into())
    }

    fn EndOfStream(&self) -> Result<()> {
        Err(E_UNEXPECTED.into())
    }

    fn BeginFlush(&self) -> Result<()> {
        Err(E_UNEXPECTED.into())
    }

    fn EndFlush(&self) -> Result<()> {
        Err(E_UNEXPECTED.into())
    }

    fn NewSegment(&self, _start: i64, _stop: i64, _rate: f64) -> Result<()> {
        Ok(())
    }
}

impl IAMStreamConfig_Impl for Pin_Impl {
    fn SetFormat(&self, media_type: *const AM_MEDIA_TYPE) -> Result<()> {
        if media_type.is_null() {
            self.shared.lock().preferred = None;
            return Ok(());
        }
        let index = unsafe { find_format(&self.shared.formats, media_type) };
        trace!(
            "SetFormat: {:?}",
            index.map(|index| self.shared.formats[index])
        );
        let index = index.ok_or_else(|| Error::from(VFW_E_INVALIDMEDIATYPE))?;
        self.shared.lock().preferred = Some(index);
        Ok(())
    }

    fn GetFormat(&self) -> Result<*mut AM_MEDIA_TYPE> {
        let connected = self
            .shared
            .lock()
            .connection
            .as_ref()
            .map(|connection| connection.format);
        connected
            .unwrap_or_else(|| self.shared.ordered_formats()[0])
            .media_type_alloc()
    }

    fn GetNumberOfCapabilities(&self, count: *mut i32, size: *mut i32) -> Result<()> {
        if count.is_null() || size.is_null() {
            return Err(E_POINTER.into());
        }
        unsafe {
            *count = self.shared.formats.len() as i32;
            *size = size_of::<VIDEO_STREAM_CONFIG_CAPS>() as i32;
        }
        Ok(())
    }

    fn GetStreamCaps(
        &self,
        index: i32,
        media_type: *mut *mut AM_MEDIA_TYPE,
        caps: *mut u8,
    ) -> Result<()> {
        if media_type.is_null() || caps.is_null() {
            return Err(E_POINTER.into());
        }
        let format = *usize::try_from(index)
            .ok()
            .and_then(|index| self.shared.formats.get(index))
            .ok_or(Error::from(E_INVALIDARG))?;
        unsafe {
            *media_type = format.media_type_alloc()?;
            caps.cast::<VIDEO_STREAM_CONFIG_CAPS>()
                .write_unaligned(format.caps());
        }
        Ok(())
    }
}

impl IKsPropertySet_Impl for Pin_Impl {
    fn Set(
        &self,
        _set: *const GUID,
        _id: u32,
        _instance: *const c_void,
        _instance_size: u32,
        _data: *const c_void,
        _size: u32,
    ) -> Result<()> {
        Err(E_NOTIMPL.into())
    }

    /// Programs ask this to tell a capture pin from a preview pin.
    fn Get(
        &self,
        set: *const GUID,
        id: u32,
        _instance: *const c_void,
        _instance_size: u32,
        data: *mut c_void,
        size: u32,
        returned: *mut u32,
    ) -> Result<()> {
        if set.is_null() || unsafe { *set } != AMPROPSETID_Pin || id != AMPROPERTY_PIN_CATEGORY {
            return Err(E_NOTIMPL.into());
        }
        if !returned.is_null() {
            unsafe { *returned = size_of::<GUID>() as u32 };
        }
        if data.is_null() {
            return Ok(());
        }
        if (size as usize) < size_of::<GUID>() {
            return Err(E_UNEXPECTED.into());
        }
        unsafe { data.cast::<GUID>().write_unaligned(PIN_CATEGORY_CAPTURE) };
        Ok(())
    }

    fn QuerySupported(&self, set: *const GUID, id: u32) -> Result<u32> {
        if set.is_null() || unsafe { *set } != AMPROPSETID_Pin || id != AMPROPERTY_PIN_CATEGORY {
            return Err(E_NOTIMPL.into());
        }
        Ok(KSPROPERTY_SUPPORT_GET)
    }
}

// ---- enumerators ----

#[implement(IEnumPins)]
struct PinEnumerator {
    pin: IPin,
    position: Mutex<u32>,
}

impl IEnumPins_Impl for PinEnumerator_Impl {
    fn Next(&self, count: u32, pins: *mut Option<IPin>, fetched: *mut u32) -> HRESULT {
        if pins.is_null() {
            return E_POINTER;
        }
        let mut position = self
            .position
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut given = 0;
        if count > 0 && *position == 0 {
            unsafe { pins.write(Some(self.pin.clone())) };
            *position = 1;
            given = 1;
        }
        if !fetched.is_null() {
            unsafe { *fetched = given };
        }
        if given == count {
            S_OK
        } else {
            S_FALSE
        }
    }

    fn Skip(&self, count: u32) -> Result<()> {
        let mut position = self
            .position
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *position = position.saturating_add(count).min(1);
        Ok(())
    }

    fn Reset(&self) -> Result<()> {
        *self
            .position
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = 0;
        Ok(())
    }

    fn Clone(&self) -> Result<IEnumPins> {
        let position = *self
            .position
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        Ok(PinEnumerator {
            pin: self.pin.clone(),
            position: Mutex::new(position),
        }
        .into())
    }
}

#[implement(IEnumMediaTypes)]
struct MediaTypeEnumerator {
    formats: Vec<Format>,
    position: Mutex<usize>,
}

impl IEnumMediaTypes_Impl for MediaTypeEnumerator_Impl {
    fn Next(&self, count: u32, media_types: *mut *mut AM_MEDIA_TYPE, fetched: *mut u32) -> HRESULT {
        if media_types.is_null() {
            return E_POINTER;
        }
        let mut position = self
            .position
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut given = 0u32;
        while given < count && *position < self.formats.len() {
            let Ok(media_type) = self.formats[*position].media_type_alloc() else {
                break;
            };
            unsafe { media_types.add(given as usize).write(media_type) };
            *position += 1;
            given += 1;
        }
        if !fetched.is_null() {
            unsafe { *fetched = given };
        }
        if given == count {
            S_OK
        } else {
            S_FALSE
        }
    }

    fn Skip(&self, count: u32) -> Result<()> {
        let mut position = self
            .position
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *position = position
            .saturating_add(count as usize)
            .min(self.formats.len());
        Ok(())
    }

    fn Reset(&self) -> Result<()> {
        *self
            .position
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = 0;
        Ok(())
    }

    fn Clone(&self) -> Result<IEnumMediaTypes> {
        let position = *self
            .position
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        Ok(MediaTypeEnumerator {
            formats: self.formats.clone(),
            position: Mutex::new(position),
        }
        .into())
    }
}
