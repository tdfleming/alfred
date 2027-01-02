use std::collections::VecDeque;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, LogicalPosition, Manager, PhysicalPosition, Runtime};

pub const ORB_LABEL: &str = "orb";
pub const CONFIRM_LABEL: &str = "confirm";
pub const HUD_LABEL: &str = "hud";

const CONFIRM_WIDTH: f64 = 320.0;
const CONFIRM_HEIGHT: f64 = 160.0;
const CONFIRM_GAP_PX: f64 = 12.0;
const WINDOW_STATE_FILENAME: &str = "window_state.json";
const MAX_MODE_DEDUP_IDS: usize = 32;

#[derive(Default)]
pub struct WindowModeDedupState {
    seen: Mutex<VecDeque<String>>,
}

impl WindowModeDedupState {
    /// Atomically claim a request_id; returns false if it was already handled.
    pub fn claim(&self, request_id: &str) -> bool {
        let mut guard = match self.seen.lock() {
            Ok(g) => g,
            Err(poisoned) => poisoned.into_inner(),
        };
        if guard.iter().any(|id| id == request_id) {
            return false;
        }
        if guard.len() >= MAX_MODE_DEDUP_IDS {
            guard.pop_front();
        }
        guard.push_back(request_id.to_string());
        true
    }
}

pub fn set_window_mode_with_id<R: Runtime>(
    app: &AppHandle<R>,
    mode: &str,
    request_id: Option<&str>,
) -> Result<(), String> {
    if let Some(id) = request_id.map(str::trim).filter(|s| !s.is_empty()) {
        if let Some(dedup) = app.try_state::<WindowModeDedupState>() {
            if !dedup.claim(id) {
                return Ok(());
            }
        }
    }
    set_window_mode(app, mode)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedPosition {
    pub x: i32,
    pub y: i32,
}

#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WindowStateFile {
    pub orb: Option<SavedPosition>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MonitorBounds {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

/// Where Alfred keeps his data: `ALFRED_DATA_DIR`, or `~/.alfred`.
pub fn data_dir() -> Option<PathBuf> {
    let home = std::env::var_os("HOME").map(PathBuf::from);
    Some(match std::env::var("ALFRED_DATA_DIR") {
        Ok(val) if !val.trim().is_empty() => {
            let trimmed = val.trim();
            if let Some(rest) = trimmed.strip_prefix("~/") {
                home.as_ref().map(|h| h.join(rest))?
            } else if trimmed == "~" {
                home?
            } else {
                PathBuf::from(trimmed)
            }
        }
        _ => home?.join(".alfred"),
    })
}

pub fn default_window_state_path() -> Option<PathBuf> {
    Some(data_dir()?.join(WINDOW_STATE_FILENAME))
}

pub fn load_window_state(path: &Path) -> WindowStateFile {
    let Ok(raw) = fs::read_to_string(path) else {
        return WindowStateFile::default();
    };
    serde_json::from_str::<WindowStateFile>(&raw).unwrap_or_default()
}

pub fn save_window_state(path: &Path, state: &WindowStateFile) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| format!("Invalid window state path: {}", path.display()))?;
    fs::create_dir_all(parent)
        .map_err(|e| format!("Failed to create dir {}: {e}", parent.display()))?;
    let payload = serde_json::to_string_pretty(state)
        .map_err(|e| format!("Failed to serialize window state: {e}"))?;
    let tmp_path = parent.join(".window_state.tmp");
    fs::write(&tmp_path, format!("{payload}\n"))
        .map_err(|e| format!("Failed to write {}: {e}", tmp_path.display()))?;
    fs::rename(&tmp_path, path).map_err(|e| {
        let _ = fs::remove_file(&tmp_path);
        format!("Failed to rename {} to {}: {e}", tmp_path.display(), path.display())
    })
}

fn intersection_area(
    ax: i64,
    ay: i64,
    aw: i64,
    ah: i64,
    bx: i64,
    by: i64,
    bw: i64,
    bh: i64,
) -> i64 {
    let x_overlap = (ax + aw).min(bx + bw) - ax.max(bx);
    let y_overlap = (ay + ah).min(by + bh) - ay.max(by);
    if x_overlap > 0 && y_overlap > 0 {
        x_overlap * y_overlap
    } else {
        0
    }
}

pub fn clamp_position_to_monitors(
    pos: SavedPosition,
    orb_size: (i32, i32),
    monitors: &[MonitorBounds],
    primary: Option<MonitorBounds>,
) -> SavedPosition {
    if monitors.is_empty() {
        return pos;
    }

    let w = orb_size.0.max(1);
    let h = orb_size.1.max(1);
    let center_x = pos.x as i64 + (w as i64) / 2;
    let center_y = pos.y as i64 + (h as i64) / 2;

    let target = monitors
        .iter()
        .copied()
        .find(|m| {
            center_x >= m.x as i64
                && center_x < m.x as i64 + m.width as i64
                && center_y >= m.y as i64
                && center_y < m.y as i64 + m.height as i64
        })
        .or_else(|| {
            monitors
                .iter()
                .copied()
                .map(|m| {
                    let area = intersection_area(
                        pos.x as i64,
                        pos.y as i64,
                        w as i64,
                        h as i64,
                        m.x as i64,
                        m.y as i64,
                        m.width as i64,
                        m.height as i64,
                    );
                    (area, m)
                })
                .filter(|(area, _)| *area > 0)
                .max_by_key(|(area, _)| *area)
                .map(|(_, m)| m)
        })
        .or(primary)
        .unwrap_or(monitors[0]);

    let max_x = (target.x + target.width - w).max(target.x);
    let max_y = (target.y + target.height - h).max(target.y);
    SavedPosition {
        x: pos.x.clamp(target.x, max_x),
        y: pos.y.clamp(target.y, max_y),
    }
}

#[derive(Debug)]
struct OrbPositionInner {
    path: Option<PathBuf>,
    pos: Option<SavedPosition>,
    generation: u64,
    dirty: bool,
}

pub struct OrbPositionState {
    inner: Mutex<OrbPositionInner>,
}

impl OrbPositionState {
    pub fn new(path: Option<PathBuf>) -> Self {
        let initial_pos = path.as_deref().and_then(|p| load_window_state(p).orb);
        Self {
            inner: Mutex::new(OrbPositionInner {
                path,
                pos: initial_pos,
                generation: 0,
                dirty: false,
            }),
        }
    }

    pub fn from_default_path() -> Self {
        Self::new(default_window_state_path())
    }

    pub fn current(&self) -> Option<SavedPosition> {
        let guard = match self.inner.lock() {
            Ok(g) => g,
            Err(poisoned) => poisoned.into_inner(),
        };
        guard.pos
    }

    pub fn record_move(&self, pos: SavedPosition) -> u64 {
        let mut guard = match self.inner.lock() {
            Ok(g) => g,
            Err(poisoned) => poisoned.into_inner(),
        };
        guard.generation = guard.generation.wrapping_add(1);
        if guard.pos != Some(pos) {
            guard.pos = Some(pos);
            guard.dirty = true;
        }
        guard.generation
    }

    pub fn flush_if_generation(&self, gen: u64) {
        let snapshot = {
            let mut guard = match self.inner.lock() {
                Ok(g) => g,
                Err(poisoned) => poisoned.into_inner(),
            };
            if !guard.dirty || guard.generation != gen {
                return;
            }
            let Some(path) = guard.path.clone() else {
                guard.dirty = false;
                return;
            };
            guard.dirty = false;
            (path, WindowStateFile { orb: guard.pos })
        };
        if let Err(err) = save_window_state(&snapshot.0, &snapshot.1) {
            eprintln!("[alfred] Failed to persist orb position: {err}");
        }
    }

    pub fn flush(&self) {
        let snapshot = {
            let mut guard = match self.inner.lock() {
                Ok(g) => g,
                Err(poisoned) => poisoned.into_inner(),
            };
            if !guard.dirty {
                return;
            }
            let Some(path) = guard.path.clone() else {
                guard.dirty = false;
                return;
            };
            guard.dirty = false;
            (path, WindowStateFile { orb: guard.pos })
        };
        if let Err(err) = save_window_state(&snapshot.0, &snapshot.1) {
            eprintln!("[alfred] Failed to persist orb position: {err}");
        }
    }
}

pub fn capture_and_flush_orb_position<R: Runtime>(app: &AppHandle<R>) {
    let Some(state) = app.try_state::<Arc<OrbPositionState>>() else {
        return;
    };
    if let Some(orb) = app.get_webview_window(ORB_LABEL) {
        if orb.is_visible().unwrap_or(false) {
            if let Ok(pos) = orb.outer_position() {
                state.record_move(SavedPosition { x: pos.x, y: pos.y });
            }
        }
    }
    state.flush();
}

pub fn restore_orb_position<R: Runtime>(app: &AppHandle<R>) {
    let Some(state) = app.try_state::<Arc<OrbPositionState>>() else {
        return;
    };
    let Some(saved) = state.current() else {
        return;
    };
    let Some(orb) = app.get_webview_window(ORB_LABEL) else {
        return;
    };

    let orb_size = orb
        .outer_size()
        .map(|s| (s.width as i32, s.height as i32))
        .unwrap_or((120, 120));

    let monitors: Vec<MonitorBounds> = orb
        .available_monitors()
        .unwrap_or_default()
        .into_iter()
        .map(|m| {
            let p = m.position();
            let s = m.size();
            MonitorBounds {
                x: p.x,
                y: p.y,
                width: s.width as i32,
                height: s.height as i32,
            }
        })
        .collect();

    let primary = orb.primary_monitor().ok().flatten().map(|m| {
        let p = m.position();
        let s = m.size();
        MonitorBounds {
            x: p.x,
            y: p.y,
            width: s.width as i32,
            height: s.height as i32,
        }
    });

    let clamped = clamp_position_to_monitors(saved, orb_size, &monitors, primary);
    let _ = orb.set_position(PhysicalPosition::new(clamped.x, clamped.y));
}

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
            capture_and_flush_orb_position(app);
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
            restore_orb_position(app);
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
        capture_and_flush_orb_position(app);
        orb.hide().map_err(|e| format!("Failed to hide Orb: {e}"))?;
        if let Some(confirm) = app.get_webview_window(CONFIRM_LABEL) {
            let _ = confirm.hide();
        }
        Ok(false)
    } else {
        restore_orb_position(app);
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
                if label == ORB_LABEL {
                    restore_orb_position(app);
                }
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

    #[test]
    fn test_window_state_roundtrip_and_corrupt_fallback() {
        let dir = std::env::temp_dir().join(format!(
            "alfred_win_state_test_{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        let path = dir.join("window_state.json");

        assert_eq!(load_window_state(&path), WindowStateFile { orb: None });

        let expected = WindowStateFile {
            orb: Some(SavedPosition { x: 1840, y: 120 }),
        };
        save_window_state(&path, &expected).expect("save should succeed");
        assert_eq!(load_window_state(&path), expected);

        fs::write(&path, "{not valid json").expect("write corrupt");
        assert_eq!(load_window_state(&path), WindowStateFile { orb: None });

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_clamp_position_to_monitors_preserves_valid_and_recovers_offscreen() {
        let primary = MonitorBounds {
            x: 0,
            y: 0,
            width: 1440,
            height: 900,
        };
        let secondary = MonitorBounds {
            x: 1440,
            y: 0,
            width: 1920,
            height: 1080,
        };
        let monitors = [primary, secondary];

        // Valid positions on primary and secondary remain untouched.
        assert_eq!(
            clamp_position_to_monitors(SavedPosition { x: 200, y: 300 }, (120, 120), &monitors, Some(primary)),
            SavedPosition { x: 200, y: 300 }
        );
        assert_eq!(
            clamp_position_to_monitors(SavedPosition { x: 3100, y: 800 }, (120, 120), &monitors, Some(primary)),
            SavedPosition { x: 3100, y: 800 }
        );

        // Slightly overhanging edge clamps inside its monitor.
        assert_eq!(
            clamp_position_to_monitors(SavedPosition { x: 3300, y: 1020 }, (120, 120), &monitors, Some(primary)),
            SavedPosition { x: 3240, y: 960 }
        );

        // Disconnected monitor position clamps safely back onto primary.
        assert_eq!(
            clamp_position_to_monitors(SavedPosition { x: 4000, y: 200 }, (120, 120), &[primary], Some(primary)),
            SavedPosition { x: 1320, y: 200 }
        );
    }

    #[test]
    fn test_orb_position_state_debounce_generation_and_flush() {
        let dir = std::env::temp_dir().join(format!(
            "alfred_orb_state_test_{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        let path = dir.join("window_state.json");

        let state = OrbPositionState::new(Some(path.clone()));
        assert_eq!(state.current(), None);

        let g1 = state.record_move(SavedPosition { x: 10, y: 20 });
        let g2 = state.record_move(SavedPosition { x: 300, y: 400 });

        // Stale generation must not flush.
        state.flush_if_generation(g1);
        assert!(!path.exists());

        // Latest generation flushes exact position.
        state.flush_if_generation(g2);
        assert_eq!(
            load_window_state(&path).orb,
            Some(SavedPosition { x: 300, y: 400 })
        );

        // Immediate flush persists without waiting for generation match.
        state.record_move(SavedPosition { x: 512, y: 256 });
        state.flush();
        assert_eq!(
            load_window_state(&path).orb,
            Some(SavedPosition { x: 512, y: 256 })
        );

        // Reloading picks up persisted value.
        let reloaded = OrbPositionState::new(Some(path.clone()));
        assert_eq!(reloaded.current(), Some(SavedPosition { x: 512, y: 256 }));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_window_mode_dedup_state_claims_once_and_evicts_old() {
        let dedup = WindowModeDedupState::default();
        assert!(dedup.claim("req-1"));
        assert!(!dedup.claim("req-1"));
        assert!(dedup.claim("req-2"));

        // Fill past MAX_MODE_DEDUP_IDS so req-1 is evicted.
        for i in 0..MAX_MODE_DEDUP_IDS {
            assert!(dedup.claim(&format!("fill-{i}")));
        }
        assert!(dedup.claim("req-1"));
    }
}
