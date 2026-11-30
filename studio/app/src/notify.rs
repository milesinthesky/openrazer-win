//! Windows notifications popped from a tray icon -- used when the active
//! profile changes (v1.7.14), so a switch made by appwatch (or the CLI) is
//! seen even with Studio parked in the tray.
//!
//! The tray-icon crate's own icon does not expose its window, so a tiny
//! message-only window of ours carries a second icon used only to pop these
//! balloons (Shell_NotifyIconW with NIF_INFO).

#[cfg(windows)]
mod win {
    use std::sync::OnceLock;
    use windows_sys::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, WPARAM};
    use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows_sys::Win32::UI::Shell::{
        Shell_NotifyIconW, NIF_ICON, NIF_INFO, NIF_MESSAGE, NIIF_INFO, NIM_ADD, NIM_MODIFY, NOTIFYICONDATAW,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, HWND_MESSAGE, LoadIconW, RegisterClassW, WNDCLASSW, IDI_APPLICATION, WM_APP,
    };

    const WM_TRAY: u32 = WM_APP + 1;
    const TRAY_UID: u32 = 1;

    /// A window handle in a static: handles are raw pointers, not `Sync`.
    struct SendHwnd(HWND);
    unsafe impl Send for SendHwnd {}
    unsafe impl Sync for SendHwnd {}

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

    /// The message-only window owning the notification tray icon, made once.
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
                if !hwnd.is_null() {
                    let mut data: NOTIFYICONDATAW = std::mem::zeroed();
                    data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
                    data.hWnd = hwnd;
                    data.uID = TRAY_UID;
                    data.uFlags = NIF_MESSAGE | NIF_ICON;
                    data.uCallbackMessage = WM_TRAY;
                    data.hIcon = LoadIconW(std::ptr::null_mut(), IDI_APPLICATION);
                    Shell_NotifyIconW(NIM_ADD, &data);
                }
                SendHwnd(hwnd)
            })
            .0
    }

    pub fn notify(title: &str, body: &str) {
        unsafe {
            let hwnd = tray_window();
            if hwnd.is_null() {
                return;
            }
            let mut data: NOTIFYICONDATAW = std::mem::zeroed();
            data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
            data.hWnd = hwnd;
            data.uID = TRAY_UID;
            data.uFlags = NIF_INFO;
            put(&mut data.szInfoTitle, title);
            put(&mut data.szInfo, body);
            data.dwInfoFlags = NIIF_INFO;
            Shell_NotifyIconW(NIM_MODIFY, &data);
        }
    }
}

#[cfg(not(windows))]
mod win {
    pub fn notify(_title: &str, _body: &str) {}
}

/// Pop a Windows notification (a tray balloon). No-op off Windows.
pub fn notify(title: &str, body: &str) {
    win::notify(title, body)
}
