use std::sync::Arc;
use std::thread;

use tauri::plugin::TauriPlugin;
use tauri::{AppHandle, Emitter, Manager, Runtime};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

use crate::sidecar::SidecarState;

pub fn listen_shortcut() -> Shortcut {
    Shortcut::new(Some(Modifiers::ALT), Code::Space)
}

pub fn emergency_stop_shortcut() -> Shortcut {
    Shortcut::new(Some(Modifiers::CONTROL | Modifiers::ALT), Code::KeyQ)
}

pub fn build_plugin<R: Runtime>() -> TauriPlugin<R> {
    let listen = listen_shortcut();
    let stop = emergency_stop_shortcut();

    tauri_plugin_global_shortcut::Builder::new()
        .with_handler(move |app, shortcut, event| {
            if event.state() != ShortcutState::Pressed {
                return;
            }
            if shortcut == &listen {
                let sidecar = app.state::<Arc<SidecarState>>().inner().clone();
                let handle = app.clone();
                thread::spawn(move || {
                    if let Err(err) = sidecar.post_action("/api/voice/listen") {
                        eprintln!("[alfred] Alt+Space voice listen failed: {err}");
                        let _ = handle.emit("hotkey_error", err);
                    }
                });
            } else if shortcut == &stop {
                let sidecar = app.state::<Arc<SidecarState>>().inner().clone();
                let handle = app.clone();
                thread::spawn(move || {
                    if let Err(err) = sidecar.trigger_emergency_stop() {
                        eprintln!("[alfred] Ctrl+Alt+Q emergency stop failed: {err}");
                        let _ = handle.emit("sidecar_error", err);
                    }
                    let _ = handle.emit("emergency_stop", ());
                });
            }
        })
        .build()
}

pub fn register_shortcuts<R: Runtime>(app: &AppHandle<R>) {
    let manager = app.global_shortcut();
    for (label, shortcut) in [
        ("Alt+Space", listen_shortcut()),
        ("Ctrl+Alt+Q", emergency_stop_shortcut()),
    ] {
        if let Err(err) = manager.register(shortcut) {
            eprintln!("[alfred] Failed to register global shortcut {label}: {err}");
        }
    }
}
