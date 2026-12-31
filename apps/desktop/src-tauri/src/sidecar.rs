use std::collections::HashSet;
use std::ffi::OsStr;
use std::io;
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use reqwest::blocking::Client;
use serde::{Deserialize, Serialize};
use sysinfo::{ProcessesToUpdate, System};

const LOOPBACK_HOST: &str = "127.0.0.1";
const HEALTH_POLL_INTERVAL: Duration = Duration::from_millis(150);
const KILL_POLL_INTERVAL: Duration = Duration::from_millis(25);
const SHUTDOWN_GRACE: Duration = Duration::from_secs(2);
const EMERGENCY_STOP_TIMEOUT: Duration = Duration::from_secs(2);
pub const DEFAULT_HEALTH_TIMEOUT: Duration = Duration::from_secs(30);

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

pub fn resolve_sidecar_dir() -> Result<PathBuf, String> {
    if let Ok(override_dir) = std::env::var("ALFRED_SIDECAR_DIR") {
        let trimmed = override_dir.trim();
        if !trimmed.is_empty() {
            let path = PathBuf::from(trimmed);
            if path.join("pyproject.toml").is_file() {
                return Ok(path.canonicalize().unwrap_or(path));
            }
            return Err(format!(
                "ALFRED_SIDECAR_DIR points to '{}' which does not contain pyproject.toml",
                path.display()
            ));
        }
    }

    let manifest_candidate = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../sidecar");
    if manifest_candidate.join("pyproject.toml").is_file() {
        return Ok(manifest_candidate
            .canonicalize()
            .unwrap_or(manifest_candidate));
    }

    if let Ok(exe) = std::env::current_exe() {
        for ancestor in exe.ancestors().skip(1) {
            let candidate = ancestor.join("sidecar");
            if candidate.join("pyproject.toml").is_file() {
                return Ok(candidate.canonicalize().unwrap_or(candidate));
            }
        }
    }

    Err("Could not locate Alfred sidecar directory (pyproject.toml). Set ALFRED_SIDECAR_DIR.".to_string())
}

fn is_executable_file(path: &Path) -> bool {
    match std::fs::metadata(path) {
        Ok(meta) => meta.is_file() && (meta.permissions().mode() & 0o111 != 0),
        Err(_) => false,
    }
}

fn resolve_uv_binary_from(path_env: Option<&OsStr>, fallback_candidates: &[PathBuf]) -> PathBuf {
    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            let candidate = dir.join("uv");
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

    PathBuf::from("uv")
}

pub fn resolve_uv_binary() -> PathBuf {
    let mut fallbacks = vec![
        PathBuf::from("/opt/homebrew/bin/uv"),
        PathBuf::from("/usr/local/bin/uv"),
    ];
    if let Some(home) = std::env::var_os("HOME") {
        fallbacks.push(PathBuf::from(home).join(".local/bin/uv"));
    }
    let path_env = std::env::var_os("PATH");
    resolve_uv_binary_from(path_env.as_deref(), &fallbacks)
}

pub fn build_uv_command(sidecar_dir: &Path, port: u16, token: &str) -> Command {
    let mut cmd = Command::new(resolve_uv_binary());
    cmd.args(["run", "--project"])
        .arg(sidecar_dir)
        .args(["alfred-server", "--port"])
        .arg(port.to_string())
        .env("ALFRED_AUTH_TOKEN", token);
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

/// Process groups led by descendants of `root` other than `root`'s own group. Coding jobs and
/// shell commands run in their own groups, so signalling only the sidecar's group misses them.
fn descendant_process_groups(root: u32) -> Vec<u32> {
    let mut system = System::new();
    system.refresh_processes(ProcessesToUpdate::All, true);

    let mut descendants = HashSet::from([root]);
    loop {
        let before = descendants.len();
        for (pid, process) in system.processes() {
            if process
                .parent()
                .is_some_and(|parent| descendants.contains(&parent.as_u32()))
            {
                descendants.insert(pid.as_u32());
            }
        }
        if descendants.len() == before {
            break;
        }
    }

    descendants
        .into_iter()
        .filter(|&pid| {
            pid != root && unsafe { libc::getpgid(pid as libc::pid_t) } == pid as libc::pid_t
        })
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
    ready: AtomicBool,
    http: Client,
}

impl SidecarSupervisor {
    pub fn spawn() -> Result<Self, String> {
        let sidecar_dir = resolve_sidecar_dir()?;
        let port = allocate_free_port()
            .map_err(|err| format!("Failed to allocate free loopback port: {err}"))?;
        let token = generate_auth_token();

        let http = Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(5))
            .build()
            .map_err(|err| format!("Failed to construct HTTP client: {err}"))?;

        let mut cmd = build_uv_command(&sidecar_dir, port, &token);
        cmd.stdin(Stdio::null())
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit());

        // Place the uv launcher and its Python descendant in a dedicated process group
        // so shutdown tears down the entire subtree cleanly.
        unsafe {
            cmd.pre_exec(|| {
                if libc::setpgid(0, 0) != 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }

        let child = cmd
            .spawn()
            .map_err(|err| format!("Failed to spawn sidecar via uv: {err}"))?;
        let pgid = child.id();

        Ok(Self {
            connection: SidecarConnection::from_port_and_token(port, token),
            process: Mutex::new(ProcessState {
                child: Some(child),
                pgid: Some(pgid),
            }),
            ready: AtomicBool::new(false),
            http,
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

pub struct SidecarState {
    pub connection: SidecarConnection,
    supervisor: Option<SidecarSupervisor>,
}

impl SidecarState {
    pub fn from_supervisor(supervisor: SidecarSupervisor) -> Self {
        let connection = supervisor.connection();
        Self {
            connection,
            supervisor: Some(supervisor),
        }
    }

    pub fn unavailable(error: &str) -> Self {
        eprintln!("[alfred] Sidecar failed to start: {error}");
        Self {
            connection: SidecarConnection::from_port_and_token(0, String::new()),
            supervisor: None,
        }
    }

    pub fn wait_for_health(&self, timeout: Duration) -> Result<(), String> {
        match &self.supervisor {
            Some(sup) => sup.wait_for_health(timeout),
            None => Err("Sidecar supervisor is not running".to_string()),
        }
    }

    pub fn post_action(&self, path: &str) -> Result<String, String> {
        match &self.supervisor {
            Some(sup) => sup.post_action(path),
            None => Err("Sidecar supervisor is not running".to_string()),
        }
    }

    pub fn toggle_voice(&self) -> Result<bool, String> {
        match &self.supervisor {
            Some(sup) => sup.toggle_voice(),
            None => Err("Sidecar supervisor is not running".to_string()),
        }
    }

    pub fn trigger_emergency_stop(&self) -> Result<(), String> {
        match &self.supervisor {
            Some(sup) => sup.trigger_emergency_stop(),
            None => Err("Sidecar supervisor is not running".to_string()),
        }
    }

    pub fn shutdown(&self) {
        if let Some(sup) = &self.supervisor {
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
    fn test_build_uv_command_passes_port_and_token() {
        let sidecar_dir = PathBuf::from("/tmp/example-repo/sidecar");
        let cmd = build_uv_command(&sidecar_dir, 43210, "deadbeef");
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
        let token_env = cmd
            .get_envs()
            .find(|(k, _)| *k == "ALFRED_AUTH_TOKEN")
            .and_then(|(_, v)| v)
            .map(|v| v.to_string_lossy().into_owned());
        assert_eq!(token_env.as_deref(), Some("deadbeef"));
    }

    #[test]
    fn test_resolve_uv_binary_falls_back_to_known_locations() {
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
        let resolved = resolve_uv_binary_from(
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

        let from_path = resolve_uv_binary_from(
            Some(path_dir.as_os_str()),
            &[fallback_uv],
        );
        assert_eq!(from_path, path_uv);

        // Absent everywhere -> defaults to bare "uv"
        let default = resolve_uv_binary_from(None, &[base.join("nonexistent/uv")]);
        assert_eq!(default, PathBuf::from("uv"));

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_allocate_free_port_returns_nonzero_port() {
        let port = allocate_free_port().expect("should bind an ephemeral loopback port");
        assert!(port > 0);
    }

    #[test]
    fn test_resolve_sidecar_dir_finds_repo_sidecar() {
        let dir = resolve_sidecar_dir().expect("should resolve sidecar dir dynamically");
        assert!(dir.join("pyproject.toml").is_file());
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
            ready: AtomicBool::new(true),
            http,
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
            ready: AtomicBool::new(true),
            http,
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
}
