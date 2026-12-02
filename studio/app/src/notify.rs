//! Windows toast notifications (Action Center) with **no tray icon at all**
//! (v1.7.18, replacing the transient Shell_NotifyIconW balloon of v1.7.17).
//!
//! A toast goes through the WinRT `ToastNotificationManager`.  Calling WinRT
//! directly from Rust means hand-written COM vtables; instead a hidden
//! PowerShell child runs the standard few-liner -- reliable for unpackaged
//! apps, and the only cost is spawning it, which happens only on a profile
//! change.  The toast is attributed to the AppId "OpenRazer.Studio".

/// Pop a Windows toast notification. No-op off Windows, and silent if
/// PowerShell or WinRT is unavailable.
pub fn notify(title: &str, body: &str) {
    #[cfg(windows)]
    {
        let script = build_script(title, body);
        let _ = std::process::Command::new("powershell.exe")
            .args(["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", &script])
            .spawn();
    }
    #[cfg(not(windows))]
    {
        let _ = (title, body);
    }
}

/// The PowerShell one-liner sending a generic toast with `title` and `body`.
#[cfg(windows)]
fn build_script(title: &str, body: &str) -> String {
    // XML-escaped (also quote-escaped, so the single-quoted PS string holds).
    fn esc(text: &str) -> String {
        text.replace('&', "&amp;")
            .replace('<', "&lt;")
            .replace('>', "&gt;")
            .replace('\'', "&apos;")
            .replace('"', "&quot;")
    }
    format!(
        "$ErrorActionPreference='SilentlyContinue'; \
         [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; \
         [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; \
         [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; \
         $x = New-Object Windows.Data.Xml.Dom.XmlDocument; \
         $x.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text>{}</text><text>{}</text></binding></visual></toast>'); \
         $t = New-Object Windows.UI.Notifications.ToastNotification $x; \
         [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('OpenRazer.Studio').Show($t)",
        esc(title),
        esc(body)
    )
}
