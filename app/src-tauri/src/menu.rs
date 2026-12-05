//! The right-click menu that WINDOW_SCRIPT (lib.rs) lets through, in text fields, editors and on
//! selected text: WebView2 fills it with browser items too (Inspect, Share, Print, Search the web…).
//! Only Cut, Copy and Paste stay, chosen by the items' Name (the same in every language; the Label
//! is translated). DevTools in a debug build: F12 / Ctrl+Shift+I.
//! WebKitGTK (Linux) has no such filter here yet: its menu is left as it is.

#[cfg(windows)]
pub fn only_editing_items(w: &tauri::WebviewWindow) {
    let _ = w.with_webview(|wv| {
        if let Err(e) = unsafe { attach(&wv.controller()) } {
            eprintln!("Pierside: couldn't limit the right-click menu: {e}");
        }
    });
}

#[cfg(not(windows))]
pub fn only_editing_items(_w: &tauri::WebviewWindow) {}

/// The WebView2 names of the items kept (ICoreWebView2ContextMenuItem.Name).
#[cfg(windows)]
fn kept(name: &str) -> bool {
    matches!(name, "cut" | "copy" | "paste")
}

#[cfg(windows)]
unsafe fn attach(controller: &webview2_com::Microsoft::Web::WebView2::Win32::ICoreWebView2Controller) -> windows_core::Result<()> {
    use webview2_com::Microsoft::Web::WebView2::Win32::ICoreWebView2_11;
    use webview2_com::{take_pwstr, ContextMenuRequestedEventHandler};
    use windows_core::{Interface, PWSTR};

    let webview = controller.CoreWebView2()?.cast::<ICoreWebView2_11>()?;
    let handler = ContextMenuRequestedEventHandler::create(Box::new(|_, args| {
        let Some(args) = args else { return Ok(()) };
        let items = args.MenuItems()?;
        let mut count = 0u32;
        items.Count(&mut count)?;
        // From the end, so the indexes still to look at don't move. Separators have no name we keep.
        for i in (0..count).rev() {
            let mut name = PWSTR::null();
            items.GetValueAtIndex(i)?.Name(&mut name)?;
            if !kept(&take_pwstr(name)) {
                items.RemoveValueAtIndex(i)?;
            }
        }
        items.Count(&mut count)?;
        if count == 0 {
            args.SetHandled(true)?; // nothing left: no menu at all
        }
        Ok(())
    }));
    let mut token = 0i64;
    webview.add_ContextMenuRequested(&handler, &mut token)
}
