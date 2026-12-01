//! Windows notifications popped without leaving an icon in the tray (v1.7.17).
//!
//! Shell_NotifyIconW balloons need a tray icon, but the icon is added only for
//! the moment a notification pops and deleted a few seconds later, so the tray
//! keeps just Studio's own icon.  The tray-icon crate's icon does not expose
//! its window, so a tiny message-only window of ours carries this one.

#[cfg(windows)]
mod win {
    use std::sync::atomic::{AtomicU32, Ordering};
    use std::sync::OnceLock;
    use windows_sys::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, WPARAM};
    use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows_sys::Win32::UI::Shell::{
        Shell_NotifyIconW, NIF_ICON, NIF_INFO, NIF_MESSAGE, NIF_TIP, NIIF_INFO, NIM_ADD, NIM_DELETE, NIM_MODIFY,
        NOTIFYICONDATAW,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, HWND_MESSAGE, LoadIconW, RegisterClassW, WNDCLASSW, IDI_APPLICATION, WM_APP,
    };

    const WM_TRAY: u32 = WM_APP + 1;
    const TRAY_UID: u32 = 1;
    /// How long the tray icon stays after a notification, so the balloon has
    /// time to show before the icon is removed again.
    const ICON_LIFETIME: std::time::Duration = std::time::Duration::from_secs(8);
    /// Bumped on every notification; a removal thread only deletes the icon if
    /// no newer notification re-added it meanwhile.
    static SEQ: AtomicU32 = AtomicU32::new(0);

    /// A window handle in a static or a thread: handles are raw pointers,
    /// not `Send`/`Sync`.  `raw()` captures the whole wrapper in closures.
    struct SendHwnd(HWND);
    unsafe impl Send for SendHwnd {}
    unsafe impl Sync for SendHwnd {}
    impl SendHwnd {
        fn raw(self) -> HWND {
            self.0
        }
    }

    fn wide(text: &str) -> Vec<u16> {
        text.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn put<const N: usize>(dst: &mut [u16; N], text: &str) {
        for slot in dst.iter_mut() {
            *slot = 0;
        }
        for (i, unit) in text.encode_utf16().take(N - 1).enumerate() {
            dst[i] = unit;
        }
    }

    unsafe extern "system" fn wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
        unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
    }

    /// The message-only window behind the transient tray icon, made once.
    unsafe fn tray_window() -> HWND {
        static WINDOW: OnceLock<SendHwnd> = OnceLock::new();
        WINDOW
            .get_or_init(|| unsafe {
                let instance: HINSTANCE = GetModuleHandleW(std::ptr::null()) as HINSTANCE;
                let class = wide("OpenRazerStudioNotify");
                let mut wc: WNDCLASSW = std::mem::zeroed();
                wc.lpfnWndProc = Some(wnd_proc);
                wc.hInstance = instance;
                wc.lpszClassName = class.as_ptr();
                RegisterClassW(&wc);
                let name = wide("OpenRazer Studio notifications");
                let hwnd = CreateWindowExW(
                    0,
                    class.as_ptr(),
                    name.as_ptr(),
                    0,
                    0,
                    0,
                    0,
                    0,
                    HWND_MESSAGE,
                    std::ptr::null_mut(),
                    instance,
                    std::ptr::null(),
                );
                SendHwnd(hwnd)
            })
            .0
    }

    unsafe fn data(hwnd: HWND) -> NOTIFYICONDATAW {
        let mut data: NOTIFYICONDATAW = std::mem::zeroed();
        data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
        data.hWnd = hwnd;
        data.uID = TRAY_UID;
        data
    }

    /// The app's own icon (resource 1, embedded by build.rs) when it loads,
    /// else the generic application icon.
    unsafe fn app_icon() -> windows_sys::Win32::UI::WindowsAndMessaging::HICON {
        let instance: HINSTANCE = GetModuleHandleW(std::ptr::null()) as HINSTANCE;
        let icon = LoadIconW(instance, 1 as windows_sys::core::PCWSTR);
        if icon.is_null() {
            LoadIconW(std::ptr::null_mut(), IDI_APPLICATION)
        } else {
            icon
        }
    }

    pub fn notify(title: &str, body: &str) {
        unsafe {
            let hwnd = tray_window();
            if hwnd.is_null() {
                return;
            }
            let seq = SEQ.fetch_add(1, Ordering::Relaxed) + 1;
            // Add the icon, pop the balloon on it.
            let mut add = data(hwnd);
            add.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
            add.uCallbackMessage = WM_TRAY;
            add.hIcon = app_icon();
            put(&mut add.szTip, "OpenRazer Studio");
            Shell_NotifyIconW(NIM_ADD, &add);
            let mut balloon = data(hwnd);
            balloon.uFlags = NIF_INFO;
            put(&mut balloon.szInfoTitle, title);
            put(&mut balloon.szInfo, body);
            balloon.dwInfoFlags = NIIF_INFO;
            Shell_NotifyIconW(NIM_MODIFY, &balloon);
            // Then take the icon away again: no extra icon stays in the tray.
            let hwnd = SendHwnd(hwnd);
            std::thread::spawn(move || {
                std::thread::sleep(ICON_LIFETIME);
                if SEQ.load(Ordering::Relaxed) == seq {
                    let mut remove = data(hwnd.raw());
                    remove.uFlags = 0;
                    Shell_NotifyIconW(NIM_DELETE, &remove);
                }
            });
        }
    }
}

#[cfg(not(windows))]
mod win {
    pub fn notify(_title: &str, _body: &str) {}
}

/// Pop a Windows notification (a tray balloon) without leaving an icon in the
/// tray. No-op off Windows.
pub fn notify(title: &str, body: &str) {
    win::notify(title, body)
}
