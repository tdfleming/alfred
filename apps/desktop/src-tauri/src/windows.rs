use std::sync::Mutex;

use tauri::{AppHandle, LogicalPosition, Manager, Runtime};

pub const ORB_LABEL: &str = "orb";
pub const CONFIRM_LABEL: &str = "confirm";
pub const HUD_LABEL: &str = "hud";

const CONFIRM_WIDTH: f64 = 320.0;
const CONFIRM_HEIGHT: f64 = 160.0;
const CONFIRM_GAP_PX: f64 = 12.0;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Rect {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
}

pub fn compute_confirm_position(
    orb: Rect,
    confirm_width: f64,
    confirm_height: f64,
    screen: Rect,
) -> (f64, f64) {
    let right_x = orb.x + orb.width + CONFIRM_GAP_PX;
    let x = if right_x + confirm_width <= screen.x + screen.width {
        right_x
    } else {
        (orb.x - confirm_width - CONFIRM_GAP_PX).max(screen.x)
    };

    let centered_y = orb.y + (orb.height - confirm_height) / 2.0;
    let max_y = (screen.y + screen.height - confirm_height).max(screen.y);
    let y = centered_y.clamp(screen.y, max_y);
    (x, y)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct SavedVisibility {
    orb: bool,
    confirm: bool,
    hud: bool,
}

#[derive(Debug, Default)]
struct CaptureVisibilityInner {
    in_capture: bool,
    saved: Option<SavedVisibility>,
}

#[derive(Default)]
pub struct CaptureVisibilityState {
    inner: Mutex<CaptureVisibilityInner>,
}

impl CaptureVisibilityState {
    fn begin_capture<F>(&self, snapshot: F) -> bool
    where
        F: FnOnce() -> SavedVisibility,
    {
        let mut guard = match self.inner.lock() {
            Ok(g) => g,
            Err(poisoned) => poisoned.into_inner(),
        };
        if guard.in_capture {
            return false;
        }
        guard.in_capture = true;
        guard.saved = Some(snapshot());
        true
    }

    fn end_capture(&self) -> Option<SavedVisibility> {
        let mut guard = match self.inner.lock() {
            Ok(g) => g,
            Err(poisoned) => poisoned.into_inner(),
        };
        guard.in_capture = false;
        guard.saved.take()
    }
}

pub fn should_show_confirm_popover(requested: bool, hud_visible: bool, orb_visible: bool) -> bool {
    requested && !hud_visible && orb_visible
}

pub fn set_window_mode<R: Runtime>(app: &AppHandle<R>, mode: &str) -> Result<(), String> {
    match mode {
        "hud" => {
            if let Some(orb) = app.get_webview_window(ORB_LABEL) {
                let _ = orb.hide();
            }
            if let Some(confirm) = app.get_webview_window(CONFIRM_LABEL) {
                let _ = confirm.hide();
            }
            let hud = app
                .get_webview_window(HUD_LABEL)
                .ok_or_else(|| "HUD window not found".to_string())?;
            let _ = hud.unminimize();
            hud.show().map_err(|e| format!("Failed to show HUD: {e}"))?;
            let _ = hud.set_focus();
            Ok(())
        }
        "orb" => {
            if let Some(hud) = app.get_webview_window(HUD_LABEL) {
                let _ = hud.hide();
            }
            let orb = app
                .get_webview_window(ORB_LABEL)
                .ok_or_else(|| "Orb window not found".to_string())?;
            orb.show().map_err(|e| format!("Failed to show Orb: {e}"))?;
            Ok(())
        }
        other => Err(format!(
            "Unsupported window mode '{other}'; expected 'orb' or 'hud'"
        )),
    }
}

pub fn toggle_orb_visibility<R: Runtime>(app: &AppHandle<R>) -> Result<bool, String> {
    let orb = app
        .get_webview_window(ORB_LABEL)
        .ok_or_else(|| "Orb window not found".to_string())?;
    let visible = orb.is_visible().unwrap_or(false);
    if visible {
        orb.hide().map_err(|e| format!("Failed to hide Orb: {e}"))?;
        if let Some(confirm) = app.get_webview_window(CONFIRM_LABEL) {
            let _ = confirm.hide();
        }
        Ok(false)
    } else {
        orb.show().map_err(|e| format!("Failed to show Orb: {e}"))?;
        Ok(true)
    }
}

pub fn set_confirm_popover_visible<R: Runtime>(
    app: &AppHandle<R>,
    visible: bool,
) -> Result<(), String> {
    let confirm = app
        .get_webview_window(CONFIRM_LABEL)
        .ok_or_else(|| "Confirm popover window not found".to_string())?;

    if !visible {
        confirm
            .hide()
            .map_err(|e| format!("Failed to hide confirm popover: {e}"))?;
        return Ok(());
    }

    let hud_visible = app
        .get_webview_window(HUD_LABEL)
        .and_then(|w| w.is_visible().ok())
        .unwrap_or(false);
    let orb_visible = app
        .get_webview_window(ORB_LABEL)
        .and_then(|w| w.is_visible().ok())
        .unwrap_or(false);
    if !should_show_confirm_popover(visible, hud_visible, orb_visible) {
        let _ = confirm.hide();
        return Ok(());
    }

    if let Some(orb) = app.get_webview_window(ORB_LABEL) {
        if let (Ok(orb_pos), Ok(orb_size)) = (orb.outer_position(), orb.outer_size()) {
            let monitor = orb
                .current_monitor()
                .ok()
                .flatten()
                .or_else(|| orb.primary_monitor().ok().flatten());
            let scale = monitor
                .as_ref()
                .map(|m| m.scale_factor())
                .unwrap_or(1.0);
            let orb_rect = Rect {
                x: orb_pos.x as f64 / scale,
                y: orb_pos.y as f64 / scale,
                width: orb_size.width as f64 / scale,
                height: orb_size.height as f64 / scale,
            };
            let screen_rect = match monitor {
                Some(m) => {
                    let mp = m.position();
                    let ms = m.size();
                    Rect {
                        x: mp.x as f64 / scale,
                        y: mp.y as f64 / scale,
                        width: ms.width as f64 / scale,
                        height: ms.height as f64 / scale,
                    }
                }
                None => Rect {
                    x: 0.0,
                    y: 0.0,
                    width: 1440.0,
                    height: 900.0,
                },
            };
            let (x, y) = compute_confirm_position(orb_rect, CONFIRM_WIDTH, CONFIRM_HEIGHT, screen_rect);
            let _ = confirm.set_position(LogicalPosition::new(x, y));
        }
    }

    confirm
        .show()
        .map_err(|e| format!("Failed to show confirm popover: {e}"))?;
    Ok(())
}

pub fn hide_windows_for_capture<R: Runtime>(
    app: &AppHandle<R>,
    state: &CaptureVisibilityState,
) -> Result<(), String> {
    let is_vis = |label: &str| {
        app.get_webview_window(label)
            .and_then(|w| w.is_visible().ok())
            .unwrap_or(false)
    };
    state.begin_capture(|| SavedVisibility {
        orb: is_vis(ORB_LABEL),
        confirm: is_vis(CONFIRM_LABEL),
        hud: is_vis(HUD_LABEL),
    });

    for label in [ORB_LABEL, CONFIRM_LABEL, HUD_LABEL] {
        if let Some(window) = app.get_webview_window(label) {
            let _ = window.hide();
        }
    }
    Ok(())
}

pub fn restore_windows_after_capture<R: Runtime>(
    app: &AppHandle<R>,
    state: &CaptureVisibilityState,
) -> Result<(), String> {
    if let Some(vis) = state.end_capture() {
        for (label, should_show) in [
            (ORB_LABEL, vis.orb),
            (CONFIRM_LABEL, vis.confirm),
            (HUD_LABEL, vis.hud),
        ] {
            if should_show {
                if let Some(window) = app.get_webview_window(label) {
                    let _ = window.show();
                }
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_compute_confirm_position_places_right_when_space_available() {
        let orb = Rect {
            x: 100.0,
            y: 200.0,
            width: 120.0,
            height: 120.0,
        };
        let screen = Rect {
            x: 0.0,
            y: 0.0,
            width: 1440.0,
            height: 900.0,
        };
        let (x, y) = compute_confirm_position(orb, 320.0, 160.0, screen);
        assert_eq!(x, 232.0);
        assert_eq!(y, 180.0);
    }

    #[test]
    fn test_compute_confirm_position_flips_left_near_right_edge() {
        let orb = Rect {
            x: 1300.0,
            y: 820.0,
            width: 120.0,
            height: 120.0,
        };
        let screen = Rect {
            x: 0.0,
            y: 0.0,
            width: 1440.0,
            height: 900.0,
        };
        let (x, y) = compute_confirm_position(orb, 320.0, 160.0, screen);
        assert_eq!(x, 968.0);
        assert_eq!(y, 740.0);
    }

    #[test]
    fn test_capture_visibility_preserves_original_snapshot_on_duplicate_hide() {
        let state = CaptureVisibilityState::default();
        let initial = SavedVisibility {
            orb: true,
            confirm: false,
            hud: false,
        };
        let hidden = SavedVisibility {
            orb: false,
            confirm: false,
            hud: false,
        };

        assert!(state.begin_capture(|| initial));
        assert!(!state.begin_capture(|| hidden));

        assert_eq!(state.end_capture(), Some(initial));
        assert_eq!(state.end_capture(), None);

        let hud_open = SavedVisibility {
            orb: false,
            confirm: false,
            hud: true,
        };
        assert!(state.begin_capture(|| hud_open));
        assert_eq!(state.end_capture(), Some(hud_open));
    }

    #[test]
    fn test_should_show_confirm_popover() {
        assert!(should_show_confirm_popover(true, false, true));
        assert!(!should_show_confirm_popover(true, true, false));
        assert!(!should_show_confirm_popover(true, true, true));
        assert!(!should_show_confirm_popover(true, false, false));
        assert!(!should_show_confirm_popover(false, false, true));
        assert!(!should_show_confirm_popover(false, true, false));
    }
}
