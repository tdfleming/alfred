//! In-app updates from this project's GitHub releases.
//!
//! The address to check is in tauri.conf.json, and needs no login. The updater plugin only
//! installs packages signed with the key matching `pubkey` there.

use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde::Serialize;
use tauri::async_runtime::spawn_blocking;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_updater::{Error, Update, UpdaterExt};

use crate::sidecar::{app_contents_dir, SidecarState};

const FIRST_CHECK_DELAY: Duration = Duration::from_secs(15);
const CHECK_INTERVAL: Duration = Duration::from_secs(24 * 60 * 60);
const CHECK_TIMEOUT: Duration = Duration::from_secs(30);

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdatePhase {
    #[default]
    Idle,
    Checking,
    UpToDate,
    Available,
    Installing,
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct UpdateStatus {
    current_version: String,
    /// False for development builds, which are not an installed app.
    supported: bool,
    phase: UpdatePhase,
    version: Option<String>,
    notes: Option<String>,
    error: Option<String>,
}

#[derive(Default)]
pub struct UpdaterState {
    status: Mutex<UpdateStatus>,
    available: Mutex<Option<Update>>,
}

fn is_installed_app() -> bool {
    std::env::current_exe().is_ok_and(|exe| app_contents_dir(&exe).is_some())
}

fn status(app: &AppHandle) -> UpdateStatus {
    let mut status = app.state::<UpdaterState>().status.lock().unwrap().clone();
    status.current_version = app.package_info().version.to_string();
    status.supported = is_installed_app();
    status
}

fn publish(app: &AppHandle, phase: UpdatePhase, error: Option<String>) {
    {
        let state = app.state::<UpdaterState>();
        let available = state.available.lock().unwrap();
        let mut status = state.status.lock().unwrap();
        status.phase = phase;
        status.error = error;
        status.version = available.as_ref().map(|update| update.version.clone());
        status.notes = available.as_ref().and_then(|update| update.body.clone());
    }
    let _ = app.emit("update_status", status(app));
}

/// Move to a busy phase, unless a check or install is already running.
fn begin(app: &AppHandle, phase: UpdatePhase) -> bool {
    {
        let state = app.state::<UpdaterState>();
        let mut status = state.status.lock().unwrap();
        if matches!(status.phase, UpdatePhase::Checking | UpdatePhase::Installing) {
            return false;
        }
        status.phase = phase;
    }
    publish(app, phase, None);
    true
}

async fn find_update(app: &AppHandle) -> Result<Option<Update>, String> {
    let updater = app.updater().map_err(|err| err.to_string())?;
    tokio::time::timeout(CHECK_TIMEOUT, updater.check())
        .await
        .map_err(|_| "GitHub did not respond in time.".to_string())?
        .map_err(|err| match err {
            Error::Reqwest(_) => "Could not get update information from GitHub.".to_string(),
            Error::ReleaseNotFound => "No update information was found on GitHub.".to_string(),
            other => other.to_string(),
        })
}

async fn check(app: AppHandle, report_errors: bool) {
    if !is_installed_app() || !begin(&app, UpdatePhase::Checking) {
        return;
    }
    let result = find_update(&app).await;
    let error = match result {
        Ok(update) => {
            *app.state::<UpdaterState>().available.lock().unwrap() = update;
            None
        }
        Err(err) => {
            eprintln!("[alfred] Update check failed: {err}");
            report_errors.then_some(err)
        }
    };
    let found = app.state::<UpdaterState>().available.lock().unwrap().is_some();
    let phase = match (found, &error, report_errors) {
        (true, _, _) => UpdatePhase::Available,
        (false, None, true) => UpdatePhase::UpToDate,
        _ => UpdatePhase::Idle,
    };
    publish(&app, phase, error);
}

pub fn check_in_background(app: &AppHandle) {
    tauri::async_runtime::spawn(check(app.clone(), true));
}

pub fn start_periodic_checks(app: &AppHandle) {
    if !is_installed_app() {
        return;
    }
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(FIRST_CHECK_DELAY).await;
        loop {
            check(app.clone(), false).await;
            tokio::time::sleep(CHECK_INTERVAL).await;
        }
    });
}

/// Reopen the app once this process has exited. Opening it through macOS, rather than starting
/// the program directly, keeps its privacy permissions attached to Alfred.
fn reopen_after_exit() -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|err| err.to_string())?;
    let bundle = app_contents_dir(&exe)
        .and_then(|contents| contents.parent())
        .ok_or("Alfred is not running from an app bundle")?;
    Command::new("/bin/sh")
        .args([
            "-c",
            r#"while kill -0 "$1" 2>/dev/null; do sleep 0.2; done; exec /usr/bin/open "$2""#,
            "alfred-reopen",
        ])
        .arg(std::process::id().to_string())
        .arg(bundle)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map(|_| ())
        .map_err(|err| format!("The update is installed, but Alfred could not restart: {err}"))
}

async fn install(app: &AppHandle) -> Result<(), String> {
    let update = app.state::<UpdaterState>().available.lock().unwrap().clone();
    let update = update.ok_or("There is no update to install.")?;

    let sidecar = app.state::<Arc<SidecarState>>().inner().clone();
    // If the sidecar is not responding there is nothing to protect, and an update may fix it.
    let jobs_active = spawn_blocking(move || sidecar.has_active_jobs().unwrap_or(false))
        .await
        .map_err(|err| err.to_string())?;
    if jobs_active {
        return Err("A coding job is running. Update when it has finished.".to_string());
    }

    update
        .download_and_install(|_, _| {}, || {})
        .await
        .map_err(|err| format!("The update was not installed: {err}"))?;
    reopen_after_exit()?;
    app.exit(0);
    Ok(())
}

#[tauri::command]
pub fn get_update_status(app: AppHandle) -> UpdateStatus {
    status(&app)
}

#[tauri::command]
pub async fn check_for_update(app: AppHandle) {
    check(app, true).await;
}

#[tauri::command]
pub async fn install_update(app: AppHandle) {
    if !begin(&app, UpdatePhase::Installing) {
        return;
    }
    if let Err(err) = install(&app).await {
        publish(&app, UpdatePhase::Available, Some(err));
    }
}
