pub mod hotkeys;
pub mod sidecar;
pub mod telemetry;
pub mod updater;
pub mod windows;

use std::sync::Arc;
use std::thread;
use std::time::Duration;

use tauri::menu::{Menu, MenuItem, MenuItemKind, PredefinedMenuItem};
use tauri::tray::TrayIconBuilder;
use tauri::{AppHandle, Emitter, Manager, RunEvent, State, WindowEvent};

use crate::hotkeys::HotkeyState;
use crate::sidecar::{
    SidecarConnection, SidecarPhase, SidecarState, SidecarStatus, SidecarSupervisor,
};
use crate::telemetry::{TelemetryCollector, TelemetrySnapshot};
use crate::updater::UpdaterState;
use crate::windows::{
    capture_and_flush_orb_position, hide_windows_for_capture, restore_orb_position,
    restore_windows_after_capture,
    set_confirm_popover_visible as apply_confirm_popover_visible,
    set_window_mode as apply_window_mode, set_window_mode_with_id, toggle_orb_visibility,
    CaptureVisibilityState, OrbPositionState, SavedPosition, WindowModeDedupState, HUD_LABEL,
    ORB_LABEL,
};

#[tauri::command]
fn get_sidecar_connection(sidecar: State<'_, Arc<SidecarState>>) -> SidecarConnection {
    sidecar.connection()
}

#[tauri::command]
fn get_sidecar_status(sidecar: State<'_, Arc<SidecarState>>) -> SidecarStatus {
    sidecar.status()
}

#[tauri::command]
async fn restart_sidecar(sidecar: State<'_, Arc<SidecarState>>) -> Result<(), String> {
    let sidecar = sidecar.inner().clone();
    tauri::async_runtime::spawn_blocking(move || sidecar.restart())
        .await
        .map_err(|err| format!("Restart task failed: {err}"))
}

#[tauri::command]
fn set_window_mode(
    app: AppHandle,
    mode: String,
    request_id: Option<String>,
) -> Result<(), String> {
    set_window_mode_with_id(&app, &mode, request_id.as_deref())
}

#[tauri::command]
fn set_confirm_popover_visible(app: AppHandle, visible: bool) -> Result<(), String> {
    apply_confirm_popover_visible(&app, visible)
}

#[tauri::command]
async fn hide_for_capture(
    app: AppHandle,
    capture_state: State<'_, CaptureVisibilityState>,
) -> Result<(), String> {
    hide_windows_for_capture(&app, &capture_state)?;
    tokio::time::sleep(Duration::from_millis(100)).await;
    Ok(())
}

#[tauri::command]
fn restore_after_capture(
    app: AppHandle,
    capture_state: State<'_, CaptureVisibilityState>,
) -> Result<(), String> {
    restore_windows_after_capture(&app, &capture_state)
}

#[tauri::command]
async fn get_system_telemetry(
    telemetry: State<'_, Arc<TelemetryCollector>>,
) -> Result<TelemetrySnapshot, String> {
    let collector = telemetry.inner().clone();
    tauri::async_runtime::spawn_blocking(move || collector.snapshot())
        .await
        .map_err(|err| format!("Telemetry task failed: {err}"))
}

#[tauri::command]
async fn trigger_emergency_stop(
    app: AppHandle,
    sidecar: State<'_, Arc<SidecarState>>,
) -> Result<(), String> {
    let sidecar_clone = sidecar.inner().clone();
    let result = tauri::async_runtime::spawn_blocking(move || sidecar_clone.trigger_emergency_stop())
        .await
        .map_err(|err| format!("Emergency stop task failed: {err}"))?;
    if let Err(ref err) = result {
        let _ = app.emit("sidecar_error", err.clone());
    }
    let _ = app.emit("emergency_stop", ());
    result
}

/// Add Alfred's own items to the standard "Alfred" menu at the top left of the screen. The tray's
/// menu handler receives events from every menu, so it handles these too.
fn setup_app_menu(app: &AppHandle) -> tauri::Result<()> {
    let Some(menu) = app.menu() else {
        return Ok(());
    };
    if let Some(MenuItemKind::Submenu(app_menu)) = menu.items()?.into_iter().next() {
        let check_updates =
            MenuItem::with_id(app, "check_updates", "Check for Updates…", true, None::<&str>)?;
        let separator = PredefinedMenuItem::separator(app)?;
        let settings =
            MenuItem::with_id(app, "open_settings", "Settings…", true, Some("CmdOrCtrl+,"))?;
        // Position 1 is just below "About Alfred".
        app_menu.insert_items(&[&check_updates, &separator, &settings], 1)?;
    }
    Ok(())
}

fn setup_tray(app: &AppHandle) -> tauri::Result<()> {
    let show_hide_orb = MenuItem::with_id(app, "show_hide_orb", "Show/Hide Orb", true, None::<&str>)?;
    let open_hud = MenuItem::with_id(app, "open_hud", "Open Full HUD", true, None::<&str>)?;
    let toggle_voice = MenuItem::with_id(app, "toggle_voice", "Toggle Voice", true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let emergency_stop = MenuItem::with_id(
        app,
        "emergency_stop",
        "Emergency Stop",
        true,
        None::<&str>,
    )?;
    hotkeys::show_stop_keys_on(app, emergency_stop.clone());
    let check_updates =
        MenuItem::with_id(app, "check_updates", "Check for Updates…", true, None::<&str>)?;
    let settings = MenuItem::with_id(app, "open_settings", "Settings…", true, None::<&str>)?;
    let restart =
        MenuItem::with_id(app, "restart_sidecar", "Restart Backend", true, None::<&str>)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let quit = MenuItem::with_id(app, "quit", "Quit Alfred", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[
            &show_hide_orb,
            &open_hud,
            &toggle_voice,
            &sep1,
            &emergency_stop,
            &sep2,
            &settings,
            &check_updates,
            &restart,
            &quit,
        ],
    )?;

    TrayIconBuilder::with_id("alfred-tray")
        // Template images are tinted by macOS to suit the light or dark menu bar.
        .icon_templated(tauri::include_image!("icons/tray.png"))
        .menu(&menu)
        .tooltip("Alfred")
        .show_menu_on_left_click(true)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show_hide_orb" => {
                let _ = toggle_orb_visibility(app);
            }
            "open_hud" => {
                let _ = apply_window_mode(app, "hud");
            }
            "toggle_voice" => {
                let sidecar = app.state::<Arc<SidecarState>>().inner().clone();
                let handle = app.clone();
                thread::spawn(move || match sidecar.toggle_voice() {
                    Ok(enabled) => {
                        let _ = handle.emit("voice_toggled", enabled);
                    }
                    Err(err) => {
                        eprintln!("[alfred] Tray Toggle Voice failed: {err}");
                        let _ = handle.emit("sidecar_error", err);
                    }
                });
            }
            "open_settings" => {
                let _ = apply_window_mode(app, "hud");
                let _ = app.emit("open_settings", ());
            }
            "check_updates" => {
                let _ = apply_window_mode(app, "hud");
                let _ = app.emit("open_updates", ());
                updater::check_in_background(app);
            }
            "emergency_stop" => {
                let sidecar = app.state::<Arc<SidecarState>>().inner().clone();
                let handle = app.clone();
                thread::spawn(move || {
                    if let Err(err) = sidecar.trigger_emergency_stop() {
                        eprintln!("[alfred] Tray Emergency Stop failed: {err}");
                        let _ = handle.emit("sidecar_error", err);
                    }
                    let _ = handle.emit("emergency_stop", ());
                });
            }
            "restart_sidecar" => {
                let sidecar = app.state::<Arc<SidecarState>>().inner().clone();
                thread::spawn(move || sidecar.restart());
            }
            "quit" => {
                app.exit(0);
            }
            _ => {}
        })
        .build(app)?;
    Ok(())
}

pub fn run() {
    let sidecar_state = Arc::new(SidecarState::default());

    let orb_pos_state = Arc::new(OrbPositionState::from_default_path());

    let app = tauri::Builder::default()
        .plugin(hotkeys::build_plugin())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(UpdaterState::default())
        .manage(Arc::new(HotkeyState::from_default_path()))
        .manage(sidecar_state.clone())
        .manage(orb_pos_state)
        .manage(WindowModeDedupState::default())
        .manage(CaptureVisibilityState::default())
        .manage(Arc::new(TelemetryCollector::new()))
        .invoke_handler(tauri::generate_handler![
            get_sidecar_connection,
            get_sidecar_status,
            restart_sidecar,
            set_window_mode,
            set_confirm_popover_visible,
            hide_for_capture,
            restore_after_capture,
            get_system_telemetry,
            trigger_emergency_stop,
            hotkeys::get_hotkeys,
            hotkeys::try_hotkey,
            hotkeys::cancel_hotkey_trial,
            hotkeys::turn_off_listen_hotkey,
            updater::get_update_status,
            updater::check_for_update,
            updater::install_update,
        ])
        .on_window_event(|window, event| {
            // Closing the HUD returns to the unobtrusive floating orb instead of quitting Alfred.
            if window.label() == HUD_LABEL {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    api.prevent_close();
                    let _ = apply_window_mode(window.app_handle(), "orb");
                }
            } else if window.label() == ORB_LABEL {
                if let WindowEvent::Moved(pos) = event {
                    if window.is_visible().unwrap_or(false) {
                        let state = window.app_handle().state::<Arc<OrbPositionState>>().inner().clone();
                        let gen = state.record_move(SavedPosition { x: pos.x, y: pos.y });
                        thread::spawn(move || {
                            thread::sleep(Duration::from_millis(250));
                            state.flush_if_generation(gen);
                        });
                    }
                }
            }
        })
        .setup(move |app| {
            restore_orb_position(app.handle());
            setup_app_menu(app.handle())?;
            setup_tray(app.handle())?;
            hotkeys::register_shortcuts(app.handle());
            updater::start_periodic_checks(app.handle());

            let handle = app.handle().clone();
            let sidecar = sidecar_state.clone();
            thread::spawn(move || {
                sidecar.supervise(SidecarSupervisor::spawn, |status| {
                    let _ = handle.emit("sidecar_status", status);
                    if status.phase == SidecarPhase::Ready {
                        let _ = handle.emit("sidecar_ready", sidecar.connection());
                    }
                });
            });

            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Alfred Tauri application");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            capture_and_flush_orb_position(app_handle);
            app_handle.state::<Arc<SidecarState>>().shutdown();
        }
    });
}
