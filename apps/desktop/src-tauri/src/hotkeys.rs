//! The keys that work from any app: one to talk to Alfred, one to stop him.
//!
//! They belong to the shell, with their own file, so the emergency stop works even when the
//! Python side doesn't. New keys are used only after they have been pressed and have arrived here,
//! because macOS can accept keys that another app receives instead.

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::async_runtime::spawn_blocking;
use tauri::menu::MenuItem;
use tauri::plugin::TauriPlugin;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

use crate::sidecar::SidecarState;
use crate::windows::data_dir;

const FILENAME: &str = "hotkeys.json";
const OFF: &str = "off";
const TRIAL_TIME: Duration = Duration::from_secs(10);

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    Listen,
    Stop,
}

impl Action {
    pub fn standard(self) -> Shortcut {
        match self {
            Action::Listen => Shortcut::new(Some(Modifiers::ALT), Code::Space),
            Action::Stop => Shortcut::new(Some(Modifiers::CONTROL | Modifiers::ALT), Code::KeyQ),
        }
    }

    fn name(self) -> &'static str {
        match self {
            Action::Listen => "Listen",
            Action::Stop => "Emergency stop",
        }
    }
}

/// Registers keys with macOS. Replaced in tests.
pub trait Registrar {
    fn add(&self, keys: Shortcut) -> Result<(), String>;
    fn remove(&self, keys: Shortcut);
}

impl Registrar for AppHandle {
    fn add(&self, keys: Shortcut) -> Result<(), String> {
        self.global_shortcut().register(keys).map_err(|err| err.to_string())
    }

    fn remove(&self, keys: Shortcut) {
        if let Err(err) = self.global_shortcut().unregister(keys) {
            eprintln!("[alfred] Could not release {}: {err}", label(keys));
        }
    }
}

#[derive(Serialize, Deserialize)]
struct SavedKeys {
    listen: String,
    stop: String,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct HotkeyView {
    /// None when turned off.
    listen: Option<String>,
    stop: String,
    problem: Option<String>,
}

#[derive(Clone, Serialize)]
struct TrialResult {
    action: Action,
    /// Why the keys were not changed, or None if they were.
    problem: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Pressed {
    Run(Action),
    /// The keys being tried arrived.
    Tried(u64),
    Nothing,
}

struct Trial {
    id: u64,
    action: Action,
    keys: Shortcut,
}

struct Current {
    listen: Option<Shortcut>,
    stop: Shortcut,
    trial: Option<Trial>,
    last_trial: u64,
    problem: Option<String>,
}

pub struct HotkeyState {
    current: Mutex<Current>,
    path: Option<PathBuf>,
    tray_item: Mutex<Option<MenuItem<tauri::Wry>>>,
}

/// Say why these keys can't be used, in words for the user.
pub fn check(keys: Shortcut) -> Result<(), String> {
    const CONTROL: Modifiers = Modifiers::CONTROL;
    const OPTION: Modifiers = Modifiers::ALT;
    const COMMAND: Modifiers = Modifiers::SUPER;
    let name = keys.key.to_string();
    if ["Media", "Audio", "Caps", "Num", "Scroll"].iter().any(|kind| name.starts_with(kind)) {
        return Err("That key can't be used here. Choose another.".into());
    }
    let held = [CONTROL, OPTION, COMMAND].iter().filter(|key| keys.mods.contains(**key)).count();
    let function_key = name.len() > 1 && name.starts_with('F') && name[1..].parse::<u8>().is_ok();
    let option_space = keys.key == Code::Space && held == 1 && keys.mods.contains(OPTION);
    // Fewer keys would type a character, or do something in most apps.
    if held < 2 && !function_key && !option_space {
        return Err("Hold at least two of Control, Option and Command with another key. \
                    Option+Space and function keys also work."
            .into());
    }
    let used_by_macos = [
        (Modifiers::empty(), Code::F11),           // show the desktop
        (CONTROL | COMMAND, Code::KeyQ),           // lock the screen
        (CONTROL | COMMAND, Code::KeyF),           // full screen
        (CONTROL | COMMAND, Code::Space),          // emoji
        (CONTROL | OPTION, Code::Space),           // next keyboard language
        (OPTION | COMMAND, Code::Space),           // search in Finder
        (OPTION | COMMAND, Code::Escape),          // force quit
        (OPTION | COMMAND, Code::KeyD),            // hide the Dock
        (OPTION | COMMAND, Code::KeyH),            // hide the other apps
        (OPTION | COMMAND, Code::KeyM),            // minimize every window
        (OPTION | COMMAND, Code::KeyW),            // close every window
        (OPTION | COMMAND | Modifiers::SHIFT, Code::KeyQ), // log out at once
    ];
    if used_by_macos.contains(&(keys.mods, keys.key)) {
        return Err(format!("{} already does something in macOS. Choose others.", label(keys)));
    }
    Ok(())
}

/// The keys as macOS writes them, such as ⌃⌥Q.
pub fn label(keys: Shortcut) -> String {
    let mut text = String::new();
    for (key, symbol) in [
        (Modifiers::CONTROL, '⌃'),
        (Modifiers::ALT, '⌥'),
        (Modifiers::SHIFT, '⇧'),
        (Modifiers::SUPER, '⌘'),
    ] {
        if keys.mods.contains(key) {
            text.push(symbol);
        }
    }
    let name = keys.key.to_string();
    text.push_str(match name.as_str() {
        "ArrowUp" => "↑",
        "ArrowDown" => "↓",
        "ArrowLeft" => "←",
        "ArrowRight" => "→",
        "Backquote" => "`",
        "Backslash" => "\\",
        "BracketLeft" => "[",
        "BracketRight" => "]",
        "Comma" => ",",
        "Equal" => "=",
        "Minus" => "-",
        "Period" => ".",
        "Quote" => "'",
        "Semicolon" => ";",
        "Slash" => "/",
        other => other.strip_prefix("Key").or(other.strip_prefix("Digit")).unwrap_or(other),
    });
    text
}

fn read_saved(path: &Path) -> Result<Option<SavedKeys>, String> {
    match fs::read_to_string(path) {
        Ok(text) => serde_json::from_str(&text).map(Some).map_err(|err| err.to_string()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(err.to_string()),
    }
}

fn save(path: &Path, listen: Option<Shortcut>, stop: Shortcut) -> Result<(), String> {
    let saved = SavedKeys {
        listen: listen.map_or_else(|| OFF.to_string(), |keys| keys.to_string()),
        stop: stop.to_string(),
    };
    let write = || -> std::io::Result<()> {
        if let Some(folder) = path.parent() {
            fs::create_dir_all(folder)?;
        }
        // Replaced whole, so a crash can't leave half a file.
        let new = path.with_extension("json.new");
        fs::write(&new, serde_json::to_string_pretty(&saved)?)?;
        fs::rename(&new, path)
    };
    write().map_err(|err| format!("The keys could not be saved: {err}"))
}

fn usable(text: &str) -> Option<Shortcut> {
    text.parse::<Shortcut>().ok().filter(|keys| check(*keys).is_ok())
}

impl HotkeyState {
    pub fn from_default_path() -> Self {
        Self::new(data_dir().map(|folder| folder.join(FILENAME)))
    }

    pub fn new(path: Option<PathBuf>) -> Self {
        let mut current = Current {
            listen: Some(Action::Listen.standard()),
            stop: Action::Stop.standard(),
            trial: None,
            last_trial: 0,
            problem: None,
        };
        let unreadable = "Your saved hotkeys could not be read, so the standard ones are used.";
        match path.as_deref().map(read_saved) {
            Some(Ok(Some(saved))) => {
                match usable(&saved.stop) {
                    Some(keys) => current.stop = keys,
                    None => current.problem = Some(unreadable.into()),
                }
                if saved.listen == OFF {
                    current.listen = None;
                } else {
                    match usable(&saved.listen).filter(|keys| *keys != current.stop) {
                        Some(keys) => current.listen = Some(keys),
                        None => current.problem = Some(unreadable.into()),
                    }
                }
            }
            Some(Err(err)) => {
                eprintln!("[alfred] Could not read hotkeys: {err}");
                current.problem = Some(unreadable.into());
            }
            _ => {}
        }
        // Stopping comes first if one of them fell back to the other's keys.
        if current.listen == Some(current.stop) {
            current.listen = None;
        }
        Self { current: Mutex::new(current), path, tray_item: Mutex::new(None) }
    }

    fn lock(&self) -> MutexGuard<'_, Current> {
        self.current.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    pub fn view(&self) -> HotkeyView {
        let current = self.lock();
        HotkeyView {
            listen: current.listen.map(label),
            stop: label(current.stop),
            problem: current.problem.clone(),
        }
    }

    /// Register the keys when Alfred opens, falling back to the standard ones.
    pub fn start(&self, registrar: &impl Registrar) {
        for action in [Action::Stop, Action::Listen] {
            let wanted = match action {
                Action::Stop => Some(self.lock().stop),
                Action::Listen => self.lock().listen,
            };
            let Some(wanted) = wanted else { continue };
            let Err(err) = registrar.add(wanted) else { continue };
            eprintln!("[alfred] Could not register {}: {err}", label(wanted));
            let standard = action.standard();
            let taken = action == Action::Listen && self.lock().stop == standard;
            let works = wanted != standard && !taken && registrar.add(standard).is_ok();
            let mut current = self.lock();
            let name = action.name();
            current.problem = Some(if works {
                match action {
                    Action::Stop => current.stop = standard,
                    Action::Listen => current.listen = Some(standard),
                }
                format!("macOS refused {} for {name}, so {} is used.", label(wanted), label(standard))
            } else {
                format!("{name} has no working keys: macOS refused {}. Choose others in Settings.", label(wanted))
            });
        }
    }

    /// What pressing these keys means now.
    pub fn press(&self, keys: &Shortcut) -> Pressed {
        let current = self.lock();
        match &current.trial {
            Some(trial) if trial.keys == *keys => Pressed::Tried(trial.id),
            _ if current.stop == *keys => Pressed::Run(Action::Stop),
            _ if current.listen == Some(*keys) => Pressed::Run(Action::Listen),
            _ => Pressed::Nothing,
        }
    }

    /// Start waiting for new keys. The old ones keep working.
    pub fn begin_trial(
        &self,
        registrar: &impl Registrar,
        action: Action,
        text: &str,
    ) -> Result<u64, String> {
        self.end_trial(registrar, None);
        let keys: Shortcut =
            text.parse().map_err(|_| "That key can't be used here. Choose another.".to_string())?;
        check(keys)?;
        {
            let current = self.lock();
            for (used_by, used) in
                [(Action::Stop, Some(current.stop)), (Action::Listen, current.listen)]
            {
                if used == Some(keys) {
                    return Err(format!("{} is already used for {}.", label(keys), used_by.name()));
                }
            }
        }
        // Not while locked: this waits for the main thread, which locks when keys are pressed.
        registrar.add(keys).map_err(|err| {
            eprintln!("[alfred] Could not register {}: {err}", label(keys));
            format!("macOS refused {}. Choose others.", label(keys))
        })?;
        let mut current = self.lock();
        current.last_trial += 1;
        let id = current.last_trial;
        current.trial = Some(Trial { id, action, keys });
        Ok(id)
    }

    /// Give up on new keys, if this trial is still running. None means any trial.
    pub fn end_trial(&self, registrar: &impl Registrar, id: Option<u64>) -> bool {
        let Some(trial) = self.take_trial(id) else { return false };
        registrar.remove(trial.keys);
        true
    }

    fn take_trial(&self, id: Option<u64>) -> Option<Trial> {
        let trial = &mut self.lock().trial;
        if id.is_some() && trial.as_ref().map(|trial| trial.id) != id {
            return None;
        }
        trial.take()
    }

    /// Use the keys that were tried, and only then release the old ones.
    pub fn accept(&self, registrar: &impl Registrar, id: u64) -> Option<(Action, Result<(), String>)> {
        let trial = self.take_trial(Some(id))?;
        let (old, result) = {
            let mut current = self.lock();
            let (listen, stop, old) = match trial.action {
                Action::Listen => (Some(trial.keys), current.stop, current.listen),
                Action::Stop => (current.listen, trial.keys, Some(current.stop)),
            };
            let result = self.save(listen, stop);
            if result.is_ok() {
                (current.listen, current.stop, current.problem) = (listen, stop, None);
            }
            (old, result)
        };
        match (&result, old) {
            (Ok(()), Some(old)) => registrar.remove(old),
            (Err(_), _) => registrar.remove(trial.keys),
            _ => {}
        }
        Some((trial.action, result))
    }

    pub fn turn_off_listen(&self, registrar: &impl Registrar) -> Result<(), String> {
        self.end_trial(registrar, None);
        let old = {
            let mut current = self.lock();
            self.save(None, current.stop)?;
            current.listen.take()
        };
        if let Some(old) = old {
            registrar.remove(old);
        }
        Ok(())
    }

    fn save(&self, listen: Option<Shortcut>, stop: Shortcut) -> Result<(), String> {
        let path = self.path.as_deref().ok_or("The keys could not be saved: no home folder.")?;
        save(path, listen, stop)
    }
}

pub fn build_plugin() -> TauriPlugin<tauri::Wry> {
    tauri_plugin_global_shortcut::Builder::new()
        .with_handler(|app, keys, event| {
            if event.state() != ShortcutState::Pressed {
                return;
            }
            let app = app.clone();
            match app.state::<Arc<HotkeyState>>().press(keys) {
                Pressed::Run(Action::Listen) => {
                    thread::spawn(move || {
                        let sidecar = app.state::<Arc<SidecarState>>().inner().clone();
                        if let Err(err) = sidecar.post_action("/api/voice/listen") {
                            eprintln!("[alfred] Listen hotkey failed: {err}");
                            let _ = app.emit("hotkey_error", err);
                        }
                    });
                }
                Pressed::Run(Action::Stop) => {
                    thread::spawn(move || {
                        let sidecar = app.state::<Arc<SidecarState>>().inner().clone();
                        if let Err(err) = sidecar.trigger_emergency_stop() {
                            eprintln!("[alfred] Emergency stop hotkey failed: {err}");
                            let _ = app.emit("sidecar_error", err);
                        }
                        let _ = app.emit("emergency_stop", ());
                    });
                }
                Pressed::Tried(id) => {
                    thread::spawn(move || {
                        let state = app.state::<Arc<HotkeyState>>().inner().clone();
                        if let Some((action, result)) = state.accept(&app, id) {
                            publish(&app);
                            let _ = app.emit(
                                "hotkey_trial",
                                TrialResult { action, problem: result.err() },
                            );
                        }
                    });
                }
                Pressed::Nothing => {}
            }
        })
        .build()
}

pub fn register_shortcuts(app: &AppHandle) {
    app.state::<Arc<HotkeyState>>().start(app);
    publish(app);
}

/// Keep this menu item's text in step with the emergency stop keys.
pub fn show_stop_keys_on(app: &AppHandle, item: MenuItem<tauri::Wry>) {
    *app.state::<Arc<HotkeyState>>().tray_item.lock().unwrap() = Some(item);
}

/// Show the current keys everywhere.
fn publish(app: &AppHandle) {
    let state = app.state::<Arc<HotkeyState>>();
    let view = state.view();
    let item = state.tray_item.lock().unwrap().clone();
    if let Some(item) = item {
        let _ = item.set_text(format!("Emergency Stop ({})", view.stop));
    }
    let _ = app.emit("hotkeys_changed", view);
}

/// Registering waits for the main thread, so commands must not run on it.
async fn off_main_thread<T: Send + 'static>(
    app: AppHandle,
    work: impl FnOnce(&AppHandle, &HotkeyState) -> T + Send + 'static,
) -> Result<T, String> {
    spawn_blocking(move || {
        let state = app.state::<Arc<HotkeyState>>().inner().clone();
        work(&app, &state)
    })
    .await
    .map_err(|err| format!("Hotkey task failed: {err}"))
}

#[tauri::command]
pub fn get_hotkeys(app: AppHandle) -> HotkeyView {
    app.state::<Arc<HotkeyState>>().view()
}

#[tauri::command]
pub async fn try_hotkey(app: AppHandle, action: Action, keys: String) -> Result<(), String> {
    off_main_thread(app, move |app, state| {
        let id = state.begin_trial(app, action, &keys)?;
        let app = app.clone();
        thread::spawn(move || {
            thread::sleep(TRIAL_TIME);
            let state = app.state::<Arc<HotkeyState>>().inner().clone();
            if state.end_trial(&app, Some(id)) {
                let problem = "Those keys never reached Alfred, so the old ones are kept. \
                               Another app may be using them.";
                let _ = app
                    .emit("hotkey_trial", TrialResult { action, problem: Some(problem.into()) });
            }
        });
        Ok(())
    })
    .await?
}

#[tauri::command]
pub async fn cancel_hotkey_trial(app: AppHandle) -> Result<(), String> {
    off_main_thread(app, |app, state| {
        state.end_trial(app, None);
    })
    .await
}

#[tauri::command]
pub async fn turn_off_listen_hotkey(app: AppHandle) -> Result<(), String> {
    off_main_thread(app, |app, state| {
        state.turn_off_listen(app)?;
        publish(app);
        Ok(())
    })
    .await?
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    #[derive(Default)]
    struct FakeMac {
        log: RefCell<Vec<String>>,
        refuses: Vec<&'static str>,
    }

    impl FakeMac {
        fn take_log(&self) -> Vec<String> {
            self.log.borrow_mut().drain(..).collect()
        }
    }

    impl Registrar for FakeMac {
        fn add(&self, keys: Shortcut) -> Result<(), String> {
            if self.refuses.contains(&label(keys).as_str()) {
                return Err("refused".into());
            }
            self.log.borrow_mut().push(format!("+{}", label(keys)));
            Ok(())
        }

        fn remove(&self, keys: Shortcut) {
            self.log.borrow_mut().push(format!("-{}", label(keys)));
        }
    }

    fn temp_file(name: &str) -> PathBuf {
        let folder = std::env::temp_dir().join(format!("alfred-hotkeys-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&folder);
        folder.join(FILENAME)
    }

    fn keys(text: &str) -> Shortcut {
        text.parse().unwrap()
    }

    fn shown(state: &HotkeyState) -> (Option<String>, String) {
        let view = state.view();
        (view.listen, view.stop)
    }

    #[test]
    fn starts_with_the_standard_keys() {
        let (mac, state) = (FakeMac::default(), HotkeyState::new(Some(temp_file("standard"))));
        state.start(&mac);
        assert_eq!(mac.take_log(), ["+⌃⌥Q", "+⌥Space"]);
        assert_eq!(state.view().problem, None);
        assert_eq!(state.press(&keys("alt+Space")), Pressed::Run(Action::Listen));
        assert_eq!(state.press(&keys("control+alt+KeyQ")), Pressed::Run(Action::Stop));
        assert_eq!(state.press(&keys("F5")), Pressed::Nothing);
    }

    #[test]
    fn new_keys_work_before_the_old_ones_are_released() {
        let path = temp_file("accept");
        let (mac, state) = (FakeMac::default(), HotkeyState::new(Some(path.clone())));
        state.start(&mac);
        mac.take_log();

        let id = state.begin_trial(&mac, Action::Stop, "Control+Super+KeyK").unwrap();
        assert_eq!(mac.take_log(), ["+⌃⌘K"]);
        // Until they are pressed, the old ones still stop him.
        assert_eq!(state.press(&keys("control+alt+KeyQ")), Pressed::Run(Action::Stop));
        assert_eq!(state.press(&keys("control+super+KeyK")), Pressed::Tried(id));

        assert_eq!(state.accept(&mac, id), Some((Action::Stop, Ok(()))));
        assert_eq!(mac.take_log(), ["-⌃⌥Q"]);
        assert_eq!(state.press(&keys("control+super+KeyK")), Pressed::Run(Action::Stop));
        assert_eq!(state.press(&keys("control+alt+KeyQ")), Pressed::Nothing);
        // Pressed twice quickly, or after the time is up.
        assert_eq!(state.accept(&mac, id), None);
        assert!(!state.end_trial(&mac, Some(id)));

        let reopened = HotkeyState::new(Some(path));
        assert_eq!(shown(&reopened), (Some("⌥Space".into()), "⌃⌘K".into()));
    }

    #[test]
    fn keys_that_never_arrive_change_nothing() {
        let (mac, state) = (FakeMac::default(), HotkeyState::new(Some(temp_file("timeout"))));
        state.start(&mac);
        mac.take_log();
        let first = state.begin_trial(&mac, Action::Listen, "F6").unwrap();
        let second = state.begin_trial(&mac, Action::Listen, "F7").unwrap();
        assert_eq!(mac.take_log(), ["+F6", "-F6", "+F7"]);
        // The first trial's time limit must not end the second.
        assert!(!state.end_trial(&mac, Some(first)));
        assert!(state.end_trial(&mac, Some(second)));
        assert_eq!(mac.take_log(), ["-F7"]);
        assert_eq!(shown(&state), (Some("⌥Space".into()), "⌃⌥Q".into()));
    }

    #[test]
    fn keys_that_cannot_be_saved_are_not_used() {
        let blocked = temp_file("unsaved");
        fs::create_dir_all(blocked.join("in the way")).unwrap();
        let (mac, state) = (FakeMac::default(), HotkeyState::new(Some(blocked)));
        state.start(&mac);
        mac.take_log();
        let id = state.begin_trial(&mac, Action::Stop, "F8").unwrap();
        let (_, result) = state.accept(&mac, id).unwrap();
        assert!(result.unwrap_err().contains("could not be saved"));
        assert_eq!(mac.take_log(), ["+F8", "-F8"]);
        assert_eq!(state.press(&keys("control+alt+KeyQ")), Pressed::Run(Action::Stop));
    }

    #[test]
    fn listen_can_be_turned_off_and_on_again() {
        let path = temp_file("off");
        let (mac, state) = (FakeMac::default(), HotkeyState::new(Some(path.clone())));
        state.start(&mac);
        state.turn_off_listen(&mac).unwrap();
        assert_eq!(mac.take_log(), ["+⌃⌥Q", "+⌥Space", "-⌥Space"]);

        let reopened = HotkeyState::new(Some(path));
        reopened.start(&mac);
        assert_eq!(mac.take_log(), ["+⌃⌥Q"]);
        let id = reopened.begin_trial(&mac, Action::Listen, "alt+Space").unwrap();
        reopened.accept(&mac, id);
        assert_eq!(mac.take_log(), ["+⌥Space"]);
        assert_eq!(shown(&reopened).0, Some("⌥Space".into()));
    }

    #[test]
    fn a_bad_file_or_a_refusal_falls_back_and_says_so() {
        for (name, text) in [
            ("broken", "{"),
            ("unsafe", r#"{"listen":"KeyA","stop":"off"}"#),
            ("same", r#"{"listen":"control+alt+KeyQ","stop":"control+alt+KeyQ"}"#),
        ] {
            let path = temp_file(name);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(&path, text).unwrap();
            let state = HotkeyState::new(Some(path));
            assert_eq!(shown(&state), (Some("⌥Space".into()), "⌃⌥Q".into()), "{name}");
            assert!(state.view().problem.is_some(), "{name}");
        }

        let path = temp_file("refused");
        save(&path, None, keys("F9")).unwrap();
        let state = HotkeyState::new(Some(path.clone()));
        state.start(&FakeMac { refuses: vec!["F9"], ..Default::default() });
        assert_eq!(shown(&state), (None, "⌃⌥Q".into()));
        assert!(state.view().problem.unwrap().contains("so ⌃⌥Q is used"));

        let state = HotkeyState::new(Some(path));
        state.start(&FakeMac { refuses: vec!["F9", "⌃⌥Q"], ..Default::default() });
        assert!(state.view().problem.unwrap().contains("no working keys"));
    }

    #[test]
    fn unsuitable_keys_are_refused() {
        for text in [
            "KeyA", "shift+KeyA", "alt+KeyA", "alt+shift+Digit2", "super+KeyC", "super+Space",
            "control+KeyC", "control+ArrowLeft", "super+shift+Digit4", "F11", "control+super+KeyQ",
            "alt+super+Escape", "MediaPlayPause", "control+alt+CapsLock",
        ] {
            assert!(check(keys(text)).is_err(), "{text}");
        }
        for text in ["alt+Space", "alt+shift+Space", "F5", "control+alt+KeyL", "super+alt+ArrowUp"] {
            assert_eq!(check(keys(text)), Ok(()), "{text}");
        }
        let (mac, state) = (FakeMac::default(), HotkeyState::new(Some(temp_file("used"))));
        let same = state.begin_trial(&mac, Action::Listen, "control+alt+KeyQ").unwrap_err();
        assert!(same.contains("already used for Emergency stop"));
        assert!(state.begin_trial(&mac, Action::Listen, "nonsense").is_err());
        assert!(mac.take_log().is_empty());
    }
}
