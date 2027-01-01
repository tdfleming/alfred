use std::collections::{HashSet, VecDeque};
use std::ffi::OsStr;
use std::io::{self, Write};
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread;
use std::time::{Duration, Instant};

use reqwest::blocking::Client;
use serde::{Deserialize, Serialize};

const LOOPBACK_HOST: &str = "127.0.0.1";
const HEALTH_POLL_INTERVAL: Duration = Duration::from_millis(150);
const KILL_POLL_INTERVAL: Duration = Duration::from_millis(25);
const EXIT_POLL_INTERVAL: Duration = Duration::from_millis(500);
/// Waits before each automatic restart. After this many within the window, Alfred stops trying.
const RESTART_DELAYS: [Duration; 3] = [
    Duration::from_millis(500),
    Duration::from_secs(2),
    Duration::from_secs(5),
];
const RESTART_WINDOW: Duration = Duration::from_secs(10 * 60);
const SHUTDOWN_GRACE: Duration = Duration::from_secs(2);
const EMERGENCY_STOP_TIMEOUT: Duration = Duration::from_secs(2);
const DEFAULT_HEALTH_TIMEOUT: Duration = Duration::from_secs(30);
/// First start, or first start after dependencies change, may download large packages.
const SETUP_HEALTH_TIMEOUT: Duration = Duration::from_secs(30 * 60);

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct SidecarConnection {
    pub base_url: String,
    pub ws_url: String,
    pub token: String,
}

impl SidecarConnection {
    pub fn from_port_and_token(port: u16, token: String) -> Self {
        Self {
            base_url: format!("http://{LOOPBACK_HOST}:{port}"),
            ws_url: format!("ws://{LOOPBACK_HOST}:{port}/ws"),
            token,
        }
    }
}

pub fn generate_auth_token() -> String {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).expect("OS CSPRNG failed to generate auth token");
    hex::encode(bytes)
}

pub fn allocate_free_port() -> io::Result<u16> {
    let listener = TcpListener::bind((LOOPBACK_HOST, 0))?;
    Ok(listener.local_addr()?.port())
}

/// Where the Python sidecar's code comes from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SidecarSource {
    /// The project folder, run through `uv run`. Used in development.
    Project(PathBuf),
    /// The copy inside an installed Alfred.app, run with its own Python environment.
    Bundled(PathBuf),
}

/// Return the `Contents` folder if `exe` is the main program of an app bundle.
pub fn app_contents_dir(exe: &Path) -> Option<&Path> {
    let macos = exe.parent()?;
    let contents = macos.parent()?;
    let is_bundle = macos.file_name()? == "MacOS"
        && contents.file_name()? == "Contents"
        && contents.parent()?.extension()? == "app";
    is_bundle.then_some(contents)
}

fn resolve_sidecar_source_from(
    override_dir: Option<&str>,
    exe: &Path,
    project_dir: &Path,
) -> Result<SidecarSource, String> {
    if let Some(dir) = override_dir.map(str::trim).filter(|dir| !dir.is_empty()) {
        let path = PathBuf::from(dir);
        if path.join("pyproject.toml").is_file() {
            return Ok(SidecarSource::Project(path.canonicalize().unwrap_or(path)));
        }
        return Err(format!(
            "ALFRED_SIDECAR_DIR points to '{dir}' which does not contain pyproject.toml"
        ));
    }

    // An installed app must never fall back to the project folder, where the code changes
    // with every branch.
    if let Some(contents) = app_contents_dir(exe) {
        let dir = contents.join("Resources/backend/sidecar");
        if dir.join("pyproject.toml").is_file() {
            return Ok(SidecarSource::Bundled(dir));
        }
        return Err("Alfred.app is missing its Python code. Please reinstall Alfred.".to_string());
    }

    if project_dir.join("pyproject.toml").is_file() {
        return Ok(SidecarSource::Project(
            project_dir
                .canonicalize()
                .unwrap_or_else(|_| project_dir.to_path_buf()),
        ));
    }
    Err("Could not locate the Alfred sidecar directory. Set ALFRED_SIDECAR_DIR.".to_string())
}

pub fn resolve_sidecar_source() -> Result<SidecarSource, String> {
    let exe = std::env::current_exe()
        .and_then(|path| path.canonicalize())
        .map_err(|err| format!("Could not determine Alfred's own location: {err}"))?;
    resolve_sidecar_source_from(
        std::env::var("ALFRED_SIDECAR_DIR").ok().as_deref(),
        &exe,
        &PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../sidecar"),
    )
}

fn is_executable_file(path: &Path) -> bool {
    match std::fs::metadata(path) {
        Ok(meta) => meta.is_file() && (meta.permissions().mode() & 0o111 != 0),
        Err(_) => false,
    }
}

fn resolve_binary_from(
    name: &str,
    path_env: Option<&OsStr>,
    fallback_candidates: &[PathBuf],
) -> PathBuf {
    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            let candidate = dir.join(name);
            if is_executable_file(&candidate) {
                return candidate;
            }
        }
    }

    for candidate in fallback_candidates {
        if is_executable_file(candidate) {
            return candidate.clone();
        }
    }

    PathBuf::from(name)
}

/// Find a command-line tool. Apps opened from Finder have a minimal PATH, so also check the
/// usual install locations.
pub fn resolve_binary(name: &str) -> PathBuf {
    let mut fallbacks = vec![
        Path::new("/opt/homebrew/bin").join(name),
        Path::new("/usr/local/bin").join(name),
    ];
    if let Some(home) = std::env::var_os("HOME") {
        fallbacks.push(PathBuf::from(home).join(".local/bin").join(name));
    }
    let path_env = std::env::var_os("PATH");
    resolve_binary_from(name, path_env.as_deref(), &fallbacks)
}

pub fn build_uv_command(sidecar_dir: &Path, port: u16) -> Command {
    let mut cmd = Command::new(resolve_binary("uv"));
    cmd.args(["run", "--project"])
        .arg(sidecar_dir)
        .args(["alfred-server", "--port"])
        .arg(port.to_string());
    cmd
}

/// Runs the server from a folder without installing it there or adding it to PYTHONPATH,
/// which shell commands and coding agents would inherit.
const PYTHON_ENTRY: &str = "import sys; sys.path.insert(0, sys.argv.pop(1)); \
from alfred.main import main; sys.exit(main())";

/// Prepares the Python environment, then becomes the server. The lock file is recorded last, so
/// an interrupted setup runs again. uv must not read standard input, which holds the auth token.
const SETUP_SCRIPT: &str = r#"set -e
uv=$1 sidecar=$2 venv=$3
shift 3
rm -f "$venv/alfred-uv.lock"
UV_PROJECT_ENVIRONMENT="$venv" \
  "$uv" sync --project "$sidecar" --locked --no-dev --no-install-project </dev/null
cp "$sidecar/uv.lock" "$venv/alfred-uv.lock"
exec "$venv/bin/python" "$@"
"#;

/// Python environment for the installed app. It lives outside Alfred.app because changing files
/// inside the app would break its signature.
fn bundled_venv_dir() -> Result<PathBuf, String> {
    std::env::var_os("HOME")
        .map(|home| PathBuf::from(home).join("Library/Application Support/Alfred/venv"))
        .ok_or_else(|| "HOME is not set".to_string())
}

/// Return whether the environment is missing or was built from a different lock file.
fn venv_needs_setup(sidecar_dir: &Path, venv: &Path) -> bool {
    let recorded = std::fs::read(venv.join("alfred-uv.lock")).ok();
    recorded.is_none()
        || recorded != std::fs::read(sidecar_dir.join("uv.lock")).ok()
        || !is_executable_file(&venv.join("bin/python"))
}

fn build_bundled_command(
    sidecar_dir: &Path,
    venv: &Path,
    needs_setup: bool,
    port: u16,
) -> Command {
    let mut cmd = if needs_setup {
        let mut cmd = Command::new("/bin/sh");
        cmd.args(["-c", SETUP_SCRIPT, "alfred-setup"])
            .arg(resolve_binary("uv"))
            .arg(sidecar_dir)
            .arg(venv);
        cmd
    } else {
        Command::new(venv.join("bin/python"))
    };
    // -B: writing bytecode caches into Alfred.app would break its signature.
    cmd.args(["-B", "-c", PYTHON_ENTRY])
        .arg(sidecar_dir)
        .arg("--port")
        .arg(port.to_string());
    cmd
}

fn process_group_alive(pgid: u32) -> bool {
    if pgid <= 1 {
        return false;
    }
    let res = unsafe { libc::kill(-(pgid as libc::pid_t), 0) };
    if res == 0 {
        return true;
    }
    io::Error::last_os_error().raw_os_error() == Some(libc::EPERM)
}

fn signal_process_group(pgid: u32, signal: libc::c_int) {
    if pgid <= 1 {
        return;
    }
    let current_pgid = unsafe { libc::getpgrp() } as u32;
    if pgid == current_pgid {
        return;
    }
    unsafe {
        libc::kill(-(pgid as libc::pid_t), signal);
    }
}

pub fn terminate_process_group(pgid: u32, child: &mut Option<Child>, grace: Duration) {
    let current_pgid = unsafe { libc::getpgrp() } as u32;
    if pgid <= 1 || pgid == current_pgid {
        if let Some(proc) = child.as_mut() {
            let _ = proc.kill();
            let _ = proc.wait();
        }
        *child = None;
        return;
    }

    signal_process_group(pgid, libc::SIGTERM);

    let deadline = Instant::now() + grace;
    loop {
        let mut child_done = child.is_none();
        if let Some(proc) = child.as_mut() {
            match proc.try_wait() {
                Ok(Some(_)) | Err(_) => child_done = true,
                Ok(None) => {}
            }
        }
        if child_done && !process_group_alive(pgid) {
            *child = None;
            return;
        }
        if Instant::now() >= deadline {
            break;
        }
        thread::sleep(KILL_POLL_INTERVAL);
    }

    signal_process_group(pgid, libc::SIGKILL);
    if let Some(mut proc) = child.take() {
        let _ = proc.wait();
    }
}

fn child_pids(parent: u32) -> Vec<u32> {
    let mut buffer = [0 as libc::pid_t; 1024];
    unsafe {
        libc::proc_listchildpids(
            parent as libc::pid_t,
            buffer.as_mut_ptr().cast(),
            std::mem::size_of_val(&buffer) as libc::c_int,
        );
    }
    buffer
        .iter()
        .filter(|&&pid| pid > 1)
        .map(|&pid| pid as u32)
        .collect()
}

/// Process groups led by descendants of `root` other than `root`'s own group. Coding jobs and
/// shell commands run in their own groups, so signalling only the sidecar's group misses them.
fn descendant_process_groups(root: u32) -> Vec<u32> {
    let mut descendants = HashSet::new();
    let mut unvisited = vec![root];
    while let Some(parent) = unvisited.pop() {
        for pid in child_pids(parent) {
            if descendants.insert(pid) {
                unvisited.push(pid);
            }
        }
    }
    descendants
        .into_iter()
        .filter(|&pid| unsafe { libc::getpgid(pid as libc::pid_t) } == pid as libc::pid_t)
        .collect()
}

#[derive(Default)]
struct ProcessState {
    child: Option<Child>,
    pgid: Option<u32>,
}

pub struct SidecarSupervisor {
    connection: SidecarConnection,
    process: Mutex<ProcessState>,
    /// The sidecar's process group, kept after it exits.
    pgid: u32,
    ready: AtomicBool,
    http: Client,
    health_timeout: Duration,
}

impl SidecarSupervisor {
    /// Start the sidecar. `resume` means it replaces one that stopped while Alfred was open.
    pub fn spawn(resume: bool) -> Result<Self, String> {
        let source = resolve_sidecar_source()?;
        let port = allocate_free_port()
            .map_err(|err| format!("Failed to allocate free loopback port: {err}"))?;
        let token = generate_auth_token();

        let http = Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(5))
            .build()
            .map_err(|err| format!("Failed to construct HTTP client: {err}"))?;

        let mut health_timeout = DEFAULT_HEALTH_TIMEOUT;
        let mut cmd = match &source {
            SidecarSource::Project(dir) => build_uv_command(dir, port),
            SidecarSource::Bundled(dir) => {
                let venv = bundled_venv_dir()?;
                let needs_setup = venv_needs_setup(dir, &venv);
                if needs_setup {
                    health_timeout = SETUP_HEALTH_TIMEOUT;
                }
                build_bundled_command(dir, &venv, needs_setup, port)
            }
        };
        if resume {
            cmd.arg("--resume");
        }
        // Other programs can read a process's environment and arguments, but not this pipe.
        cmd.arg("--token-stdin")
            .stdin(Stdio::piped())
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit());

        // Place the launcher and its Python descendant in a dedicated process group
        // so shutdown tears down the entire subtree cleanly.
        unsafe {
            cmd.pre_exec(|| {
                if libc::setpgid(0, 0) != 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }

        let mut child = cmd
            .spawn()
            .map_err(|err| format!("Failed to start the sidecar: {err}"))?;
        if let Some(mut stdin) = child.stdin.take() {
            // If this fails, the sidecar exits, which the health check reports.
            let _ = writeln!(stdin, "{token}");
        }
        let pgid = child.id();

        Ok(Self {
            connection: SidecarConnection::from_port_and_token(port, token),
            process: Mutex::new(ProcessState {
                child: Some(child),
                pgid: Some(pgid),
            }),
            pgid,
            ready: AtomicBool::new(false),
            http,
            health_timeout,
        })
    }

    pub fn connection(&self) -> SidecarConnection {
        self.connection.clone()
    }

    pub fn is_ready(&self) -> bool {
        self.ready.load(Ordering::Acquire)
    }

    pub fn wait_for_health(&self, timeout: Duration) -> Result<(), String> {
        let url = format!("{}/health", self.connection.base_url);
        let deadline = Instant::now() + timeout;

        loop {
            if let Ok(mut guard) = self.process.lock() {
                if let Some(child) = guard.child.as_mut() {
                    if let Ok(Some(status)) = child.try_wait() {
                        return Err(format!("Sidecar exited before becoming healthy: {status}"));
                    }
                } else {
                    return Err("Sidecar process was terminated before becoming healthy".to_string());
                }
            }

            if let Ok(resp) = self
                .http
                .get(&url)
                .timeout(Duration::from_millis(750))
                .send()
            {
                if resp.status().is_success() {
                    self.ready.store(true, Ordering::Release);
                    return Ok(());
                }
            }

            if Instant::now() >= deadline {
                return Err(format!(
                    "Timed out waiting for sidecar health check at {url}"
                ));
            }
            thread::sleep(HEALTH_POLL_INTERVAL);
        }
    }

    pub fn post_action(&self, path: &str) -> Result<String, String> {
        let url = format!("{}{}", self.connection.base_url, path);
        let resp = self
            .http
            .post(&url)
            .bearer_auth(&self.connection.token)
            .send()
            .map_err(|err| format!("POST {path} failed: {err}"))?;
        let status = resp.status();
        let body = resp.text().unwrap_or_default();
        if !status.is_success() {
            return Err(format!("POST {path} returned {status}: {body}"));
        }
        Ok(body)
    }

    /// Return whether a coding job is queued or running.
    pub fn has_active_jobs(&self) -> Result<bool, String> {
        let jobs: serde_json::Value = self
            .http
            .get(format!("{}/api/coding/jobs", self.connection.base_url))
            .bearer_auth(&self.connection.token)
            .send()
            .and_then(|resp| resp.error_for_status())
            .and_then(|resp| resp.json())
            .map_err(|err| format!("GET /api/coding/jobs failed: {err}"))?;
        Ok(jobs["jobs"].as_array().is_some_and(|jobs| {
            jobs.iter()
                .any(|job| matches!(job["status"].as_str(), Some("queued" | "running")))
        }))
    }

    pub fn toggle_voice(&self) -> Result<bool, String> {
        let status_url = format!("{}/api/status", self.connection.base_url);
        let status_resp = self
            .http
            .get(&status_url)
            .bearer_auth(&self.connection.token)
            .send()
            .map_err(|err| format!("GET /api/status failed: {err}"))?;
        if !status_resp.status().is_success() {
            return Err(format!(
                "GET /api/status returned {}",
                status_resp.status()
            ));
        }
        let status_json: serde_json::Value = status_resp
            .json()
            .map_err(|err| format!("Invalid JSON from /api/status: {err}"))?;
        let currently_enabled = status_json
            .get("voice_enabled")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let target = !currently_enabled;

        let toggle_url = format!("{}/api/voice/toggle", self.connection.base_url);
        let toggle_resp = self
            .http
            .post(&toggle_url)
            .bearer_auth(&self.connection.token)
            .json(&serde_json::json!({ "enabled": target }))
            .send()
            .map_err(|err| format!("POST /api/voice/toggle failed: {err}"))?;
        let status = toggle_resp.status();
        if !status.is_success() {
            let body = toggle_resp.text().unwrap_or_default();
            return Err(format!("POST /api/voice/toggle returned {status}: {body}"));
        }
        let toggle_json: serde_json::Value = toggle_resp
            .json()
            .map_err(|err| format!("Invalid JSON from /api/voice/toggle: {err}"))?;
        Ok(toggle_json
            .get("enabled")
            .and_then(|v| v.as_bool())
            .unwrap_or(target))
    }

    pub fn trigger_emergency_stop(&self) -> Result<(), String> {
        self.trigger_emergency_stop_with_timeouts(EMERGENCY_STOP_TIMEOUT, SHUTDOWN_GRACE)
    }

    fn force_terminate_process_group(&self, grace: Duration) -> bool {
        let (mut child, pgid) = match self.process.lock() {
            Ok(mut guard) => (guard.child.take(), guard.pgid.take()),
            Err(poisoned) => {
                let mut guard = poisoned.into_inner();
                (guard.child.take(), guard.pgid.take())
            }
        };
        self.ready.store(false, Ordering::Release);
        if let Some(pgid) = pgid {
            // Collect these first: they are reparented once the sidecar dies.
            let job_groups = descendant_process_groups(pgid);
            for &group in &job_groups {
                signal_process_group(group, libc::SIGTERM);
            }
            terminate_process_group(pgid, &mut child, grace);
            for &group in &job_groups {
                signal_process_group(group, libc::SIGKILL);
            }
            true
        } else {
            false
        }
    }

    fn trigger_emergency_stop_with_timeouts(
        &self,
        http_timeout: Duration,
        kill_grace: Duration,
    ) -> Result<(), String> {
        let url = format!("{}/api/stop", self.connection.base_url);
        let resp = match self
            .http
            .post(&url)
            .bearer_auth(&self.connection.token)
            .timeout(http_timeout)
            .send()
        {
            Ok(resp) => resp,
            Err(err) => {
                eprintln!(
                    "[alfred] POST /api/stop failed ({err}); activating hard emergency-stop fallback"
                );
                let terminated = self.force_terminate_process_group(kill_grace);
                let detail = if terminated {
                    "hard fallback terminated sidecar process group"
                } else {
                    "hard fallback skipped (no managed process group)"
                };
                return Err(format!("POST /api/stop failed ({err}); {detail}"));
            }
        };
        if !resp.status().is_success() {
            let status = resp.status();
            let body = resp.text().unwrap_or_default();
            return Err(format!("POST /api/stop returned {status}: {body}"));
        }
        Ok(())
    }

    fn has_exited(&self) -> bool {
        match lock(&self.process).child.as_mut() {
            Some(child) => !matches!(child.try_wait(), Ok(None)),
            None => true,
        }
    }

    /// Wait for the sidecar to exit, and return the process groups it had last started. They
    /// cannot be found afterwards, because its children then get a new parent.
    fn watch_until_exit(&self) -> Vec<u32> {
        let mut job_groups = Vec::new();
        while !self.has_exited() {
            job_groups = descendant_process_groups(self.pgid);
            thread::sleep(EXIT_POLL_INTERVAL);
        }
        job_groups
    }

    /// End everything an exited sidecar left running, so a coding job can't continue unseen.
    fn clean_up(&self, job_groups: &[u32]) {
        for &group in job_groups {
            signal_process_group(group, libc::SIGTERM);
        }
        self.force_terminate_process_group(SHUTDOWN_GRACE);
        // An emergency stop may still be ending the same processes.
        let deadline = Instant::now() + SHUTDOWN_GRACE;
        while Instant::now() < deadline
            && (process_group_alive(self.pgid) || job_groups.iter().any(|&g| process_group_alive(g)))
        {
            thread::sleep(KILL_POLL_INTERVAL);
        }
        for &group in job_groups {
            signal_process_group(group, libc::SIGKILL);
        }
    }

    pub fn shutdown(&self) {
        let (mut child, pgid) = match self.process.lock() {
            Ok(mut guard) => (guard.child.take(), guard.pgid.take()),
            Err(poisoned) => {
                let mut guard = poisoned.into_inner();
                (guard.child.take(), guard.pgid.take())
            }
        };
        self.ready.store(false, Ordering::Release);
        if let Some(pgid) = pgid {
            terminate_process_group(pgid, &mut child, SHUTDOWN_GRACE);
        }
    }
}

impl Drop for SidecarSupervisor {
    fn drop(&mut self) {
        self.shutdown();
    }
}

#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum SidecarPhase {
    Starting,
    Ready,
    Restarting,
    Failed,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct SidecarStatus {
    pub phase: SidecarPhase,
    pub message: Option<String>,
}

/// Limits automatic restarts, so a sidecar that keeps crashing is not restarted forever.
#[derive(Default)]
struct RestartPolicy {
    recent: VecDeque<Instant>,
}

impl RestartPolicy {
    /// Return how long to wait before restarting, or None to give up.
    fn next_delay(&mut self, now: Instant) -> Option<Duration> {
        self.recent
            .retain(|&restart| now.duration_since(restart) < RESTART_WINDOW);
        let delay = RESTART_DELAYS.get(self.recent.len()).copied();
        if delay.is_some() {
            self.recent.push_back(now);
        }
        delay
    }
}

/// The running sidecar, which `supervise` replaces if it stops.
pub struct SidecarState {
    current: Mutex<Result<Arc<SidecarSupervisor>, String>>,
    status: Mutex<SidecarStatus>,
    shutting_down: AtomicBool,
    restart_requests: Sender<()>,
    restart_receiver: Mutex<Option<Receiver<()>>>,
}

impl Default for SidecarState {
    fn default() -> Self {
        let (sender, receiver) = mpsc::channel();
        Self {
            current: Mutex::new(Err("Alfred's backend is starting.".to_string())),
            status: Mutex::new(SidecarStatus {
                phase: SidecarPhase::Starting,
                message: None,
            }),
            shutting_down: AtomicBool::new(false),
            restart_requests: sender,
            restart_receiver: Mutex::new(Some(receiver)),
        }
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

impl SidecarState {
    fn current(&self) -> Result<Arc<SidecarSupervisor>, String> {
        lock(&self.current).clone()
    }

    /// Return the current connection, which has an empty token while nothing is running.
    pub fn connection(&self) -> SidecarConnection {
        self.current().map_or_else(
            |_| SidecarConnection::from_port_and_token(0, String::new()),
            |sup| sup.connection(),
        )
    }

    pub fn status(&self) -> SidecarStatus {
        lock(&self.status).clone()
    }

    fn is_shutting_down(&self) -> bool {
        self.shutting_down.load(Ordering::Acquire)
    }

    /// Make a new sidecar current, or stop it if Alfred is quitting.
    fn adopt(&self, supervisor: SidecarSupervisor) -> Option<Arc<SidecarSupervisor>> {
        let supervisor = Arc::new(supervisor);
        let mut current = lock(&self.current);
        // Checked under the lock, which `shutdown` takes after setting the flag.
        if self.is_shutting_down() {
            supervisor.shutdown();
            return None;
        }
        *current = Ok(supervisor.clone());
        Some(supervisor)
    }

    /// Start the sidecar and keep it running until Alfred quits.
    ///
    /// `spawn` is told whether this replaces an earlier sidecar. `notify` is called after each
    /// status change. A sidecar that cannot start is not retried until the user asks.
    pub fn supervise(
        &self,
        spawn: impl Fn(bool) -> Result<SidecarSupervisor, String>,
        notify: impl Fn(&SidecarStatus),
    ) {
        let Some(requests) = lock(&self.restart_receiver).take() else {
            return;
        };
        let publish = |phase, message: Option<String>| {
            let status = SidecarStatus { phase, message };
            *lock(&self.status) = status.clone();
            notify(&status);
        };
        let mut policy = RestartPolicy::default();
        let mut resume = false;

        loop {
            while requests.try_recv().is_ok() {}
            let mut failure = None;
            match spawn(resume) {
                Ok(supervisor) => {
                    let Some(supervisor) = self.adopt(supervisor) else {
                        return;
                    };
                    let mut job_groups = Vec::new();
                    loop {
                        match supervisor.wait_for_health(supervisor.health_timeout) {
                            Ok(()) => {
                                publish(SidecarPhase::Ready, None);
                                job_groups = supervisor.watch_until_exit();
                                break;
                            }
                            Err(err) if supervisor.has_exited() => {
                                failure = Some(err);
                                break;
                            }
                            // It may only be slow, so keep waiting.
                            Err(err) => publish(SidecarPhase::Failed, Some(err)),
                        }
                    }
                    *lock(&self.current) = Err("Alfred's backend is not running.".to_string());
                    supervisor.clean_up(&job_groups);
                }
                Err(err) => failure = Some(err),
            }
            resume = true;

            if self.is_shutting_down() {
                return;
            }
            if requests.try_recv().is_ok() {
                policy = RestartPolicy::default();
                publish(SidecarPhase::Restarting, None);
                continue;
            }
            if failure.is_none() {
                match policy.next_delay(Instant::now()) {
                    Some(delay) => {
                        eprintln!("[alfred] Sidecar stopped unexpectedly; restarting");
                        publish(SidecarPhase::Restarting, None);
                        // A request or quitting ends the wait early.
                        let _ = requests.recv_timeout(delay);
                        if self.is_shutting_down() {
                            return;
                        }
                        continue;
                    }
                    None => {
                        failure = Some("Alfred's backend keeps stopping unexpectedly.".to_string())
                    }
                }
            }
            if let Some(err) = &failure {
                eprintln!("[alfred] Sidecar is not running: {err}");
            }
            publish(SidecarPhase::Failed, failure);
            if requests.recv().is_err() || self.is_shutting_down() {
                return;
            }
            policy = RestartPolicy::default();
            publish(SidecarPhase::Restarting, None);
        }
    }

    /// Stop the sidecar if it is running, and start it again.
    pub fn restart(&self) {
        // Sent first, so the exit is recognized as intended.
        let _ = self.restart_requests.send(());
        if let Ok(sup) = self.current() {
            sup.force_terminate_process_group(SHUTDOWN_GRACE);
        }
    }

    pub fn post_action(&self, path: &str) -> Result<String, String> {
        self.current()?.post_action(path)
    }

    pub fn has_active_jobs(&self) -> Result<bool, String> {
        self.current()?.has_active_jobs()
    }

    pub fn toggle_voice(&self) -> Result<bool, String> {
        self.current()?.toggle_voice()
    }

    pub fn trigger_emergency_stop(&self) -> Result<(), String> {
        self.current()?.trigger_emergency_stop()
    }

    pub fn shutdown(&self) {
        self.shutting_down.store(true, Ordering::Release);
        let _ = self.restart_requests.send(());
        if let Ok(sup) = self.current() {
            sup.shutdown();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_generate_auth_token_is_64_hex_chars() {
        let first = generate_auth_token();
        let second = generate_auth_token();
        assert_eq!(first.len(), 64);
        assert!(first.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(first, second);
    }

    #[test]
    fn test_build_uv_command_passes_port() {
        let sidecar_dir = PathBuf::from("/tmp/example-repo/sidecar");
        let cmd = build_uv_command(&sidecar_dir, 43210);
        assert_eq!(Path::new(cmd.get_program()).file_name(), Some(OsStr::new("uv")));
        let args: Vec<String> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert_eq!(
            args,
            vec![
                "run",
                "--project",
                "/tmp/example-repo/sidecar",
                "alfred-server",
                "--port",
                "43210",
            ]
        );
    }

    #[test]
    fn test_resolve_binary_falls_back_to_known_locations() {
        let base = std::env::temp_dir().join(format!("alfred_uv_test_{}", std::process::id()));
        let path_dir = base.join("path_bin");
        let fallback_dir = base.join("fallback_bin");
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&path_dir).unwrap();
        std::fs::create_dir_all(&fallback_dir).unwrap();

        let fallback_uv = fallback_dir.join("uv");
        std::fs::write(&fallback_uv, "#!/bin/sh\n").unwrap();
        let mut perms = std::fs::metadata(&fallback_uv).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&fallback_uv, perms).unwrap();

        // Missing from PATH -> resolves to executable fallback candidate
        let resolved = resolve_binary_from(
            "uv",
            Some(path_dir.as_os_str()),
            &[base.join("nonexistent/uv"), fallback_uv.clone()],
        );
        assert_eq!(resolved, fallback_uv);

        // Present in PATH -> prefers PATH over fallbacks
        let path_uv = path_dir.join("uv");
        std::fs::write(&path_uv, "#!/bin/sh\n").unwrap();
        let mut pperms = std::fs::metadata(&path_uv).unwrap().permissions();
        pperms.set_mode(0o755);
        std::fs::set_permissions(&path_uv, pperms).unwrap();

        let from_path = resolve_binary_from(
            "uv",
            Some(path_dir.as_os_str()),
            &[fallback_uv],
        );
        assert_eq!(from_path, path_uv);

        // Absent everywhere -> defaults to bare "uv"
        let default = resolve_binary_from("uv", None, &[base.join("nonexistent/uv")]);
        assert_eq!(default, PathBuf::from("uv"));

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_allocate_free_port_returns_nonzero_port() {
        let port = allocate_free_port().expect("should bind an ephemeral loopback port");
        assert!(port > 0);
    }

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("alfred {name} {}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn test_development_build_uses_the_project_folder() {
        let source = resolve_sidecar_source().expect("should find the project sidecar");
        assert!(matches!(source, SidecarSource::Project(dir) if dir.join("uv.lock").is_file()));
    }

    #[test]
    fn test_installed_app_uses_only_its_own_code() {
        let base = temp_dir("bundle");
        let project = base.join("project");
        std::fs::create_dir_all(&project).unwrap();
        std::fs::write(project.join("pyproject.toml"), "").unwrap();
        let exe = base.join("Alfred.app/Contents/MacOS/alfred-desktop");

        // A missing bundle is an error, never a silent fallback to the project.
        let err = resolve_sidecar_source_from(None, &exe, &project).unwrap_err();
        assert!(err.contains("reinstall"));

        let bundled = base.join("Alfred.app/Contents/Resources/backend/sidecar");
        std::fs::create_dir_all(&bundled).unwrap();
        std::fs::write(bundled.join("pyproject.toml"), "").unwrap();
        assert_eq!(
            resolve_sidecar_source_from(Some(" "), &exe, &project),
            Ok(SidecarSource::Bundled(bundled))
        );
        assert!(matches!(
            resolve_sidecar_source_from(project.to_str(), &exe, &base),
            Ok(SidecarSource::Project(_))
        ));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_bundled_setup_runs_until_it_succeeds_and_passes_arguments_through() {
        let base = temp_dir("setup");
        let (sidecar, venv) = (base.join("sidecar"), base.join("venv"));
        std::fs::create_dir_all(&sidecar).unwrap();
        std::fs::write(sidecar.join("uv.lock"), "v1").unwrap();
        let write_script = |path: &Path, body: &str| {
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, body).unwrap();
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
        };
        let uv = base.join("uv");
        let run = || {
            let mut child = Command::new("/bin/sh")
                .args(["-c", SETUP_SCRIPT, "alfred-setup"])
                .args([&uv, &sidecar, &venv])
                .args(["-B", "two words"])
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .spawn()
                .unwrap();
            let _ = child.stdin.take().unwrap().write_all(b"secret\n");
            child.wait_with_output().unwrap()
        };

        assert!(venv_needs_setup(&sidecar, &venv));
        write_script(&uv, "#!/bin/sh\nexit 1\n");
        assert!(!run().status.success());
        assert!(venv_needs_setup(&sidecar, &venv));

        write_script(
            &venv.join("bin/python"),
            "#!/bin/sh\nread -r token\nprintf '%s|' \"$@\" \"$token\" \"$UV_PROJECT_ENVIRONMENT\"\n",
        );
        write_script(&uv, "#!/bin/sh\nread -r token\necho \"uv:${token:-none}\"\n");
        let output = String::from_utf8(run().stdout).unwrap();
        // The server gets the token but not uv's environment setting; uv gets no token.
        assert_eq!(output, "uv:none\n-B|two words|secret||");
        assert!(!venv_needs_setup(&sidecar, &venv));

        std::fs::write(sidecar.join("uv.lock"), "v2").unwrap();
        assert!(venv_needs_setup(&sidecar, &venv));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_terminate_process_group_reaps_child_and_group() {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "sleep 30 & wait"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        unsafe {
            cmd.pre_exec(|| {
                if libc::setpgid(0, 0) != 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let child = cmd.spawn().expect("spawn test process group");
        let pgid = child.id();
        assert!(process_group_alive(pgid));

        let mut opt_child = Some(child);
        terminate_process_group(pgid, &mut opt_child, Duration::from_millis(300));
        assert!(opt_child.is_none());
        assert!(!process_group_alive(pgid));
    }

    #[test]
    fn test_emergency_stop_hard_fallback_terminates_unresponsive_sidecar() {
        let listener = TcpListener::bind((LOOPBACK_HOST, 0)).expect("bind hanging server");
        listener
            .set_nonblocking(true)
            .expect("set listener nonblocking");
        let port = listener.local_addr().unwrap().port();
        let stop_server = std::sync::Arc::new(AtomicBool::new(false));
        let stop_flag = stop_server.clone();
        let server_thread = thread::spawn(move || {
            let mut held_stream = None;
            let deadline = Instant::now() + Duration::from_secs(2);
            while !stop_flag.load(Ordering::Acquire) && Instant::now() < deadline {
                if held_stream.is_none() {
                    if let Ok((stream, _)) = listener.accept() {
                        held_stream = Some(stream);
                    }
                }
                thread::sleep(Duration::from_millis(10));
            }
            drop(held_stream);
        });

        let mut cmd = Command::new("sh");
        // The perl child stands in for a coding job: own session, ignores SIGTERM.
        cmd.args([
            "-c",
            "perl -MPOSIX -e '$SIG{TERM}=\"IGNORE\"; POSIX::setsid(); sleep 30' & wait",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
        unsafe {
            cmd.pre_exec(|| {
                if libc::setpgid(0, 0) != 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let child = cmd.spawn().expect("spawn dummy sidecar group");
        let pgid = child.id();
        assert!(process_group_alive(pgid));
        let deadline = Instant::now() + Duration::from_secs(5);
        let mut job_groups = descendant_process_groups(pgid);
        while job_groups.is_empty() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
            job_groups = descendant_process_groups(pgid);
        }
        assert_eq!(job_groups.len(), 1);

        let http = Client::builder().no_proxy().build().unwrap();
        let sup = SidecarSupervisor {
            connection: SidecarConnection::from_port_and_token(port, "test-tok".to_string()),
            process: Mutex::new(ProcessState {
                child: Some(child),
                pgid: Some(pgid),
            }),
            pgid,
            ready: AtomicBool::new(true),
            http,
            health_timeout: DEFAULT_HEALTH_TIMEOUT,
        };

        let err = sup
            .trigger_emergency_stop_with_timeouts(
                Duration::from_millis(150),
                Duration::from_millis(300),
            )
            .expect_err("timeout should return error after hard fallback");
        stop_server.store(true, Ordering::Release);
        let _ = server_thread.join();

        assert!(err.contains("hard fallback terminated sidecar process group"));
        assert!(!sup.is_ready());
        assert!(!process_group_alive(pgid));
        let deadline = Instant::now() + Duration::from_secs(5);
        while process_group_alive(job_groups[0]) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        assert!(!process_group_alive(job_groups[0]));
    }

    #[test]
    fn test_emergency_stop_hard_fallback_without_pgid_does_not_panic() {
        let port = allocate_free_port().unwrap();
        let http = Client::builder().no_proxy().build().unwrap();
        let sup = SidecarSupervisor {
            connection: SidecarConnection::from_port_and_token(port, "test-tok".to_string()),
            process: Mutex::new(ProcessState {
                child: None,
                pgid: None,
            }),
            pgid: 0,
            ready: AtomicBool::new(true),
            http,
            health_timeout: DEFAULT_HEALTH_TIMEOUT,
        };

        let err = sup
            .trigger_emergency_stop_with_timeouts(
                Duration::from_millis(150),
                Duration::from_millis(100),
            )
            .expect_err("dead endpoint should return error");
        assert!(err.contains("hard fallback skipped"));
        assert!(!sup.is_ready());
    }

    #[test]
    fn test_restart_policy_gives_up_and_recovers() {
        let mut policy = RestartPolicy::default();
        let start = Instant::now();
        for delay in RESTART_DELAYS {
            assert_eq!(policy.next_delay(start), Some(delay));
        }
        assert_eq!(policy.next_delay(start), None);
        assert_eq!(
            policy.next_delay(start + RESTART_WINDOW),
            Some(RESTART_DELAYS[0])
        );
    }

    /// A stand-in sidecar that answers health checks and starts a "coding job" in its own group.
    fn fake_sidecar() -> SidecarSupervisor {
        const SERVER: &str = r#"
use IO::Socket::INET; use POSIX;
if (!fork) { POSIX::setsid(); $SIG{TERM} = "IGNORE"; sleep 30; exit }
my $s = IO::Socket::INET->new(LocalAddr => "127.0.0.1", LocalPort => $ARGV[0], Listen => 5, ReuseAddr => 1) or die;
while (my $c = $s->accept) { sysread $c, my $b, 4096; print $c "HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"; close $c }
"#;
        let port = allocate_free_port().unwrap();
        let mut cmd = Command::new("perl");
        cmd.args(["-e", SERVER, &port.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .process_group(0);
        let child = cmd.spawn().unwrap();
        let pgid = child.id();
        SidecarSupervisor {
            connection: SidecarConnection::from_port_and_token(port, generate_auth_token()),
            process: Mutex::new(ProcessState {
                child: Some(child),
                pgid: Some(pgid),
            }),
            pgid,
            ready: AtomicBool::new(false),
            http: Client::builder().no_proxy().build().unwrap(),
            health_timeout: Duration::from_secs(5),
        }
    }

    #[test]
    fn test_supervise_restarts_after_a_crash_and_stops_when_quitting() {
        let state = Arc::new(SidecarState::default());
        assert_eq!(state.connection().token, "");
        let (phases, seen) = mpsc::channel();
        let spawns = Arc::new(Mutex::new(Vec::new()));
        let worker = {
            let (state, spawns) = (state.clone(), spawns.clone());
            thread::spawn(move || {
                state.supervise(
                    |resume| {
                        lock(&spawns).push(resume);
                        // The third start fails, as if the environment were broken.
                        if lock(&spawns).len() == 3 {
                            return Err("broken".to_string());
                        }
                        Ok(fake_sidecar())
                    },
                    |status| phases.send(status.clone()).unwrap(),
                )
            })
        };
        let next = || {
            let status = seen.recv_timeout(Duration::from_secs(10)).unwrap();
            (status.phase, status.message)
        };
        assert_eq!(next(), (SidecarPhase::Ready, None));
        let first = state.current().unwrap();
        let token = state.connection().token;

        // Let the supervisor notice the job, then crash only the sidecar itself.
        let deadline = Instant::now() + Duration::from_secs(5);
        while descendant_process_groups(first.pgid).is_empty() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        let jobs = descendant_process_groups(first.pgid);
        assert_eq!(jobs.len(), 1);
        thread::sleep(EXIT_POLL_INTERVAL * 2);
        unsafe { libc::kill(first.pgid as libc::pid_t, libc::SIGKILL) };

        assert_eq!(next(), (SidecarPhase::Restarting, None));
        let deadline = Instant::now() + Duration::from_secs(2);
        while process_group_alive(jobs[0]) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        assert!(!process_group_alive(jobs[0]));
        assert_eq!(next(), (SidecarPhase::Ready, None));
        assert_ne!(state.connection().token, token);

        // A failed start waits for the user, whose request starts it again.
        state.restart();
        assert_eq!(next(), (SidecarPhase::Restarting, None));
        assert_eq!(next(), (SidecarPhase::Failed, Some("broken".to_string())));
        assert_eq!(state.status().phase, SidecarPhase::Failed);
        assert!(state.post_action("/x").is_err());
        state.restart();
        assert_eq!(next(), (SidecarPhase::Restarting, None));
        assert_eq!(next(), (SidecarPhase::Ready, None));

        let last = state.current().unwrap();
        state.shutdown();
        worker.join().unwrap();
        assert!(!process_group_alive(last.pgid));
        assert_eq!(*lock(&spawns), [false, true, true, true]);
    }
}
