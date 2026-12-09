//! The tray icon: quick controls while the window is closed.
//!
//! What the icon looks like and what its menu offers is decided here once;
//! the two back-ends (StatusNotifierItem on Linux, the notification area on
//! Windows) only put it on screen.

use crate::commands::{Command, Switch};
use crate::effects::Hold;
use std::sync::mpsc::Sender;

/// What the tray shows; refreshed from the app a few times a second.
#[derive(Clone, PartialEq, Default, Debug)]
pub struct Snapshot {
    pub connected: bool,
    pub profiles: Vec<String>,
    pub current: Option<String>,
    pub effects_on: bool,
    pub hold: Hold,
    pub sleeping: bool,
}

const TITLE: &str = "OBSBOT Control Center";
const ICON_SIZE: i32 = 32;

/// A 32×32 icon, four bytes a pixel in the order alpha, red, green, blue:
/// a rounded tile with a lens, tinted by state.
fn icon_pixels(state: &Snapshot) -> Vec<u8> {
    let tile = if !state.connected {
        [255, 96, 100, 120]
    } else if state.sleeping {
        [255, 70, 76, 100]
    } else if state.hold != Hold::Off {
        [255, 255, 170, 60]
    } else {
        [255, 116, 105, 255]
    };
    let size = ICON_SIZE;
    let mut data = Vec::with_capacity((size * size * 4) as usize);
    for y in 0..size {
        for x in 0..size {
            let (fx, fy) = (x as f32 + 0.5 - 16.0, y as f32 + 0.5 - 16.0);
            // Rounded square of half-size 14 with corner radius 7.
            let (dx, dy) = ((fx.abs() - 7.0).max(0.0), (fy.abs() - 7.0).max(0.0));
            let inside_tile = (dx * dx + dy * dy).sqrt() <= 7.0;
            let radius = (fx * fx + fy * fy).sqrt();
            let pixel = if !inside_tile {
                [0, 0, 0, 0]
            } else if radius <= 4.0 && state.effects_on {
                tile
            } else if radius <= 8.0 {
                [255, 255, 255, 255]
            } else {
                tile
            };
            data.extend_from_slice(&pixel);
        }
    }
    data
}

/// One line saying what the camera is doing.
fn description(state: &Snapshot) -> String {
    if !state.connected {
        "No camera connected".to_owned()
    } else if state.sleeping {
        "Camera asleep (privacy mode)".to_owned()
    } else {
        match (state.hold, state.effects_on, &state.current) {
            (Hold::Card, ..) => "Showing “be right back”".to_owned(),
            (Hold::Freeze, ..) => "Picture frozen".to_owned(),
            (_, true, Some(profile)) => format!("Effects on — {profile}"),
            (_, true, None) => "Effects on".to_owned(),
            (_, false, _) => "Effects off".to_owned(),
        }
    }
}

/// One line of the tray menu.
#[derive(Clone, PartialEq, Debug)]
enum Entry {
    Separator,
    Action {
        label: String,
        command: Command,
    },
    Check {
        label: String,
        checked: bool,
        enabled: bool,
        command: Command,
    },
}

/// The tray menu for this state, top to bottom.
fn menu_entries(state: &Snapshot) -> Vec<Entry> {
    let mut entries = vec![
        Entry::Action {
            label: "Open Control Center".into(),
            command: Command::Show,
        },
        Entry::Separator,
    ];
    for name in &state.profiles {
        entries.push(Entry::Check {
            label: name.clone(),
            checked: state.current.as_deref() == Some(name.as_str()),
            enabled: state.connected,
            command: Command::Profile(name.clone()),
        });
    }
    if !state.profiles.is_empty() {
        entries.push(Entry::Separator);
    }
    let mut toggles = vec![
        (
            "Effects",
            state.effects_on,
            Command::Effects(Switch::Toggle),
        ),
        (
            "Be right back",
            state.hold == Hold::Card,
            Command::Hold(Hold::Card, Switch::Toggle, None),
        ),
        (
            "Freeze picture",
            state.hold == Hold::Freeze,
            Command::Hold(Hold::Freeze, Switch::Toggle, None),
        ),
    ];
    // Putting the camera to sleep needs camera control.
    if cfg!(target_os = "linux") {
        toggles.push((
            "Privacy mode (camera asleep)",
            state.sleeping,
            Command::Privacy(Switch::Toggle),
        ));
    }
    for (label, checked, command) in toggles {
        entries.push(Entry::Check {
            label: label.into(),
            checked,
            enabled: state.connected,
            command,
        });
    }
    entries.push(Entry::Separator);
    entries.push(Entry::Action {
        label: "Quit".into(),
        command: Command::Quit,
    });
    entries
}

#[cfg(target_os = "linux")]
pub use linux::TrayIcon;
#[cfg(windows)]
pub use notification_area::TrayIcon;

/// No tray icon on this system: the window is the only way in.
#[cfg(not(any(target_os = "linux", windows)))]
pub struct TrayIcon;

#[cfg(not(any(target_os = "linux", windows)))]
impl TrayIcon {
    pub fn start(_commands: Sender<Command>) -> Option<Self> {
        let _ = (icon_pixels, description, menu_entries, TITLE);
        None
    }

    pub fn show(&mut self, _snapshot: Snapshot) {}
}

#[cfg(target_os = "linux")]
mod linux {
    use super::*;
    use ksni::blocking::TrayMethods;

    struct Tray {
        commands: Sender<Command>,
        state: Snapshot,
    }

    impl Tray {
        fn send(&self, command: Command) {
            let _ = self.commands.send(command);
        }
    }

    impl ksni::Tray for Tray {
        fn id(&self) -> String {
            "obsbot-control-center".into()
        }

        fn title(&self) -> String {
            TITLE.into()
        }

        fn icon_pixmap(&self) -> Vec<ksni::Icon> {
            vec![ksni::Icon {
                width: ICON_SIZE,
                height: ICON_SIZE,
                data: icon_pixels(&self.state),
            }]
        }

        fn tool_tip(&self) -> ksni::ToolTip {
            ksni::ToolTip {
                title: TITLE.into(),
                description: description(&self.state),
                ..Default::default()
            }
        }

        fn activate(&mut self, _x: i32, _y: i32) {
            self.send(Command::Show);
        }

        fn menu(&self) -> Vec<ksni::MenuItem<Self>> {
            use ksni::menu::{CheckmarkItem, StandardItem};
            menu_entries(&self.state)
                .into_iter()
                .map(|entry| match entry {
                    Entry::Separator => ksni::MenuItem::Separator,
                    Entry::Action { label, command } => StandardItem {
                        label,
                        activate: Box::new(move |tray: &mut Self| tray.send(command.clone())),
                        ..Default::default()
                    }
                    .into(),
                    Entry::Check {
                        label,
                        checked,
                        enabled,
                        command,
                    } => CheckmarkItem {
                        label,
                        checked,
                        enabled,
                        activate: Box::new(move |tray: &mut Self| tray.send(command.clone())),
                        ..Default::default()
                    }
                    .into(),
                })
                .collect()
        }
    }

    /// A running tray icon. Dropping it removes the icon.
    pub struct TrayIcon {
        handle: ksni::blocking::Handle<Tray>,
        shown: Snapshot,
    }

    impl TrayIcon {
        /// Put the icon in the tray. `None` when the desktop has no tray.
        pub fn start(commands: Sender<Command>) -> Option<Self> {
            let tray = Tray {
                commands,
                state: Snapshot::default(),
            };
            let handle = tray.spawn().ok()?;
            Some(Self {
                handle,
                shown: Snapshot::default(),
            })
        }

        /// Redraw the icon and menu if anything they show has changed.
        pub fn show(&mut self, snapshot: Snapshot) {
            if snapshot != self.shown {
                self.shown = snapshot.clone();
                self.handle
                    .update(move |tray: &mut Tray| tray.state = snapshot);
            }
        }
    }

    impl Drop for TrayIcon {
        fn drop(&mut self) {
            let _ = self.handle.shutdown();
        }
    }
}

/// The Windows notification area. The icon belongs to a hidden window with a
/// message loop on a thread of its own, so it answers whether or not the
/// app's main window exists.
#[cfg(windows)]
mod notification_area {
    use super::*;
    use std::cell::RefCell;
    use std::sync::{Arc, Mutex};
    use std::thread::JoinHandle;
    use windows::core::{w, PCWSTR};
    use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, WPARAM};
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::Shell::{
        Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NIM_MODIFY,
        NOTIFYICONDATAW, NOTIFY_ICON_MESSAGE,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreateIcon, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyIcon,
        DestroyMenu, DispatchMessageW, GetCursorPos, GetMessageW, PostMessageW, PostQuitMessage,
        RegisterClassW, RegisterWindowMessageW, SetForegroundWindow, TrackPopupMenu,
        TranslateMessage, HICON, MF_CHECKED, MF_GRAYED, MF_SEPARATOR, MF_STRING, MSG, TPM_NONOTIFY,
        TPM_RETURNCMD, TPM_RIGHTBUTTON, WINDOW_EX_STYLE, WM_APP, WM_CLOSE, WM_CONTEXTMENU,
        WM_DESTROY, WM_LBUTTONUP, WM_NULL, WM_RBUTTONUP, WNDCLASSW, WS_OVERLAPPED,
    };

    /// Sent by the shell when something happens to the icon.
    const ICON_EVENT: u32 = WM_APP + 1;
    /// Sent by [`TrayIcon::show`] when there is a new state to draw.
    const REFRESH: u32 = WM_APP + 2;

    /// What the icon's window procedure works with; it lives on the icon's thread.
    struct State {
        commands: Sender<Command>,
        shared: Arc<Mutex<Snapshot>>,
        icon: Option<HICON>,
        /// Broadcast when Explorer restarts and every icon has to be added again.
        taskbar_created: u32,
    }

    thread_local! {
        static STATE: RefCell<Option<State>> = const { RefCell::new(None) };
    }

    fn wide(text: &str) -> Vec<u16> {
        text.encode_utf16().chain([0]).collect()
    }

    fn snapshot() -> Snapshot {
        STATE.with_borrow(|state| {
            state
                .as_ref()
                .and_then(|state| state.shared.lock().ok().map(|shared| shared.clone()))
                .unwrap_or_default()
        })
    }

    fn send(command: Command) {
        STATE.with_borrow(|state| {
            if let Some(state) = state {
                let _ = state.commands.send(command);
            }
        });
    }

    unsafe fn make_icon(state: &Snapshot) -> Option<HICON> {
        // Windows wants blue, green, red, alpha; the mask is unused with an alpha channel.
        let colour: Vec<u8> = icon_pixels(state)
            .chunks_exact(4)
            .flat_map(|pixel| [pixel[3], pixel[2], pixel[1], pixel[0]])
            .collect();
        let mask = vec![0u8; (ICON_SIZE * ICON_SIZE / 8) as usize];
        let instance = GetModuleHandleW(None).ok()?;
        CreateIcon(
            instance,
            ICON_SIZE,
            ICON_SIZE,
            1,
            32,
            mask.as_ptr(),
            colour.as_ptr(),
        )
        .ok()
    }

    /// Add, redraw or remove the icon.
    unsafe fn notify(window: HWND, message: NOTIFY_ICON_MESSAGE) -> bool {
        let state = snapshot();
        let mut data: NOTIFYICONDATAW = std::mem::zeroed();
        data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
        data.hWnd = window;
        data.uID = 1;
        if message != NIM_DELETE {
            let icon = make_icon(&state);
            data.uFlags = NIF_MESSAGE | NIF_TIP | NIF_ICON;
            data.uCallbackMessage = ICON_EVENT;
            data.hIcon = icon.unwrap_or_default();
            let tip = format!("{TITLE}\n{}", description(&state));
            for (slot, unit) in data.szTip.iter_mut().zip(tip.encode_utf16().take(127)) {
                *slot = unit;
            }
            // The shell keeps its own copy, so the previous icon can go.
            let old = STATE.with_borrow_mut(|state| {
                state
                    .as_mut()
                    .and_then(|state| std::mem::replace(&mut state.icon, icon))
            });
            let shown = Shell_NotifyIconW(message, &data).as_bool();
            if let Some(old) = old {
                let _ = DestroyIcon(old);
            }
            return shown;
        }
        Shell_NotifyIconW(message, &data).as_bool()
    }

    unsafe fn show_menu(window: HWND) {
        let entries = menu_entries(&snapshot());
        let Ok(menu) = CreatePopupMenu() else { return };
        for (index, entry) in entries.iter().enumerate() {
            let _ = match entry {
                Entry::Separator => AppendMenuW(menu, MF_SEPARATOR, 0, PCWSTR::null()),
                Entry::Action { label, .. } => {
                    AppendMenuW(menu, MF_STRING, index + 1, PCWSTR(wide(label).as_ptr()))
                }
                Entry::Check {
                    label,
                    checked,
                    enabled,
                    ..
                } => {
                    let mut flags = MF_STRING;
                    if *checked {
                        flags |= MF_CHECKED;
                    }
                    if !*enabled {
                        flags |= MF_GRAYED;
                    }
                    AppendMenuW(menu, flags, index + 1, PCWSTR(wide(label).as_ptr()))
                }
            };
        }
        let mut cursor = POINT::default();
        let _ = GetCursorPos(&mut cursor);
        // Without this the menu would stay open when the user clicks elsewhere.
        let _ = SetForegroundWindow(window);
        let picked = TrackPopupMenu(
            menu,
            TPM_RETURNCMD | TPM_NONOTIFY | TPM_RIGHTBUTTON,
            cursor.x,
            cursor.y,
            0,
            window,
            None,
        )
        .0 as usize;
        let _ = PostMessageW(window, WM_NULL, WPARAM(0), LPARAM(0));
        let _ = DestroyMenu(menu);
        match picked.checked_sub(1).and_then(|index| entries.get(index)) {
            Some(Entry::Action { command, .. } | Entry::Check { command, .. }) => {
                send(command.clone());
            }
            _ => {}
        }
    }

    unsafe extern "system" fn window_procedure(
        window: HWND,
        message: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        let taskbar_created =
            STATE.with_borrow(|state| state.as_ref().map_or(0, |state| state.taskbar_created));
        match message {
            ICON_EVENT => {
                match lparam.0 as u32 & 0xFFFF {
                    WM_LBUTTONUP => send(Command::Show),
                    WM_RBUTTONUP | WM_CONTEXTMENU => show_menu(window),
                    _ => {}
                }
                LRESULT(0)
            }
            REFRESH => {
                notify(window, NIM_MODIFY);
                LRESULT(0)
            }
            WM_DESTROY => {
                notify(window, NIM_DELETE);
                PostQuitMessage(0);
                LRESULT(0)
            }
            other if other == taskbar_created && other != 0 => {
                notify(window, NIM_ADD);
                LRESULT(0)
            }
            _ => DefWindowProcW(window, message, wparam, lparam),
        }
    }

    /// The icon's thread: make the window, add the icon, serve its messages.
    fn run(commands: Sender<Command>, shared: Arc<Mutex<Snapshot>>, ready: Sender<Option<isize>>) {
        unsafe {
            let class = w!("ObsbotControlCenterTray");
            let window = GetModuleHandleW(None).and_then(|instance| {
                RegisterClassW(&WNDCLASSW {
                    lpfnWndProc: Some(window_procedure),
                    hInstance: instance.into(),
                    lpszClassName: class,
                    ..Default::default()
                });
                CreateWindowExW(
                    WINDOW_EX_STYLE(0),
                    class,
                    w!("OBSBOT Control Center"),
                    WS_OVERLAPPED,
                    0,
                    0,
                    0,
                    0,
                    None,
                    None,
                    instance,
                    None,
                )
            });
            let Ok(window) = window else {
                let _ = ready.send(None);
                return;
            };
            STATE.set(Some(State {
                commands,
                shared,
                icon: None,
                taskbar_created: RegisterWindowMessageW(w!("TaskbarCreated")),
            }));
            // Right after signing in the taskbar may not be there yet; the
            // icon is then added when it announces itself.
            notify(window, NIM_ADD);
            let _ = ready.send(Some(window.0 as isize));
            let mut message = MSG::default();
            while GetMessageW(&mut message, None, 0, 0).0 > 0 {
                let _ = TranslateMessage(&message);
                DispatchMessageW(&message);
            }
            let icon = STATE.take().and_then(|state| state.icon);
            if let Some(icon) = icon {
                let _ = DestroyIcon(icon);
            }
        }
    }

    /// A running tray icon. Dropping it removes the icon.
    pub struct TrayIcon {
        window: isize,
        shared: Arc<Mutex<Snapshot>>,
        shown: Snapshot,
        thread: Option<JoinHandle<()>>,
    }

    impl TrayIcon {
        /// Put the icon in the notification area. `None` if Windows refuses.
        pub fn start(commands: Sender<Command>) -> Option<Self> {
            let shared = Arc::new(Mutex::new(Snapshot::default()));
            let (ready, started) = std::sync::mpsc::channel();
            let for_thread = shared.clone();
            let thread = std::thread::Builder::new()
                .name("tray-icon".into())
                .spawn(move || run(commands, for_thread, ready))
                .ok()?;
            let window = started.recv().ok().flatten()?;
            Some(Self {
                window,
                shared,
                shown: Snapshot::default(),
                thread: Some(thread),
            })
        }

        fn post(&self, message: u32) {
            unsafe {
                let _ = PostMessageW(HWND(self.window as _), message, WPARAM(0), LPARAM(0));
            }
        }

        /// Redraw the icon and menu if anything they show has changed.
        pub fn show(&mut self, snapshot: Snapshot) {
            if snapshot != self.shown {
                self.shown = snapshot.clone();
                if let Ok(mut shared) = self.shared.lock() {
                    *shared = snapshot;
                }
                self.post(REFRESH);
            }
        }
    }

    impl Drop for TrayIcon {
        fn drop(&mut self) {
            self.post(WM_CLOSE);
            if let Some(thread) = self.thread.take() {
                let _ = thread.join();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_icon_is_a_full_argb_image_that_reflects_state() {
        let idle = icon_pixels(&Snapshot {
            connected: true,
            ..Snapshot::default()
        });
        assert_eq!(idle.len(), 32 * 32 * 4);
        // Transparent corner, opaque centre.
        assert_eq!(&idle[..4], &[0, 0, 0, 0]);
        let centre = (16 * 32 + 16) * 4;
        assert_eq!(idle[centre], 255);
        let away = icon_pixels(&Snapshot {
            connected: true,
            hold: Hold::Card,
            ..Snapshot::default()
        });
        assert_ne!(idle, away);
    }

    #[test]
    fn the_menu_lists_profiles_between_open_and_the_switches() {
        let entries = menu_entries(&Snapshot {
            connected: true,
            profiles: vec!["Meeting".into(), "Party".into()],
            current: Some("Party".into()),
            effects_on: true,
            ..Snapshot::default()
        });
        assert!(matches!(
            &entries[0],
            Entry::Action {
                command: Command::Show,
                ..
            }
        ));
        assert_eq!(
            entries[3],
            Entry::Check {
                label: "Party".into(),
                checked: true,
                enabled: true,
                command: Command::Profile("Party".into()),
            }
        );
        assert!(entries.contains(&Entry::Check {
            label: "Effects".into(),
            checked: true,
            enabled: true,
            command: Command::Effects(Switch::Toggle),
        }));
        assert!(matches!(
            entries.last(),
            Some(Entry::Action {
                command: Command::Quit,
                ..
            })
        ));
    }

    #[test]
    fn the_description_names_what_other_apps_see() {
        let mut state = Snapshot {
            connected: true,
            effects_on: true,
            current: Some("Meeting".into()),
            ..Snapshot::default()
        };
        assert_eq!(description(&state), "Effects on — Meeting");
        state.hold = Hold::Card;
        assert_eq!(description(&state), "Showing “be right back”");
        assert_eq!(description(&Snapshot::default()), "No camera connected");
    }
}
