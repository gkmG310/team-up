use serde::{Deserialize, Serialize};
use std::io::{ErrorKind, Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;
#[cfg(unix)]
use std::os::unix::process::CommandExt as UnixCommandExt;

pub const CREATE_NO_WINDOW: u32 = 0x08000000;
pub const DEFAULT_HOST: &str = "127.0.0.1";
pub const DEFAULT_PORT: u16 = 8766;
pub const PYTHON_PREFLIGHT_TIMEOUT: Duration = Duration::from_secs(3);
pub const USER_AGENT: &str = concat!("team-up-desktop/", env!("CARGO_PKG_VERSION"));

pub fn default_python_candidates() -> Vec<String> {
    if cfg!(target_os = "windows") {
        vec![
            "python".to_string(),
            "python3".to_string(),
            "py".to_string(),
        ]
    } else {
        vec!["python3".to_string(), "python".to_string()]
    }
}

pub fn format_loopback_url(host: &str, port: u16) -> String {
    let trimmed = host.trim();
    if trimmed.contains(':') && !trimmed.starts_with('[') {
        format!("http://[{}]:{}", trimmed, port)
    } else {
        format!("http://{}:{}", trimmed, port)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SidecarConfig {
    pub host: String,
    pub port: u16,
    pub python_candidates: Vec<String>,
    pub repo_root: Option<PathBuf>,
    pub resource_dir: Option<PathBuf>,
    pub bundled_sidecar_bin: Option<PathBuf>,
}

impl Default for SidecarConfig {
    fn default() -> Self {
        Self {
            host: DEFAULT_HOST.to_string(),
            port: DEFAULT_PORT,
            python_candidates: default_python_candidates(),
            repo_root: if crate::integrity::should_enforce_integrity() {
                None
            } else {
                detect_repo_root()
            },
            resource_dir: None,
            bundled_sidecar_bin: detect_bundled_sidecar_bin(),
        }
    }
}

impl SidecarConfig {
    pub fn base_url(&self) -> String {
        format_loopback_url(&self.host, self.port)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SidecarStatus {
    pub running: bool,
    pub managed_pid: Option<u32>,
    pub url: String,
    pub healthy: bool,
    pub last_error: Option<String>,
    pub engine_mode: Option<String>,
}

/// Strictly restrict health probes to exact canonical loopback literals to prevent SSRF.
pub fn is_loopback_host(host: &str) -> bool {
    matches!(host, "127.0.0.1" | "localhost" | "::1" | "[::1]")
}

fn is_http_200_status_line(line: &str) -> bool {
    line.starts_with("HTTP/1.1 200 ") || line.starts_with("HTTP/1.0 200 ")
}

fn is_http_404_status_line(line: &str) -> bool {
    line.starts_with("HTTP/1.1 404 ") || line.starts_with("HTTP/1.0 404 ")
}

fn resolve_loopback_addrs(host: &str, port: u16) -> Result<Vec<SocketAddr>, String> {
    if !is_loopback_host(host) {
        return Err(format!(
            "refusing non-loopback host '{}'; only 127.0.0.1, localhost, ::1, or [::1] are permitted",
            host
        ));
    }

    let lookup_host = host.trim_matches(|c| c == '[' || c == ']');
    let addrs = (lookup_host, port)
        .to_socket_addrs()
        .map_err(|e| format!("failed to resolve loopback address {}:{}: {}", lookup_host, port, e))?;

    let mut loopback_addrs: Vec<SocketAddr> = addrs
        .filter(|addr| addr.ip().is_loopback())
        .collect();

    if loopback_addrs.is_empty() {
        return Err(format!(
            "resolved address for {}:{} is not loopback",
            lookup_host, port
        ));
    }

    // Prefer IPv4 loopback first (especially for `localhost`).
    loopback_addrs.sort_by_key(|addr| if addr.is_ipv4() { 0u8 } else { 1u8 });
    Ok(loopback_addrs)
}

fn build_probe_request(path: &str, host: &str, port: u16) -> String {
    let host_header = if host == "::1" {
        format!("[::1]:{}", port)
    } else {
        format!("{}:{}", host, port)
    };
    format!(
        "GET {} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\nUser-Agent: {}\r\n\r\n",
        path, host_header, USER_AGENT
    )
}

/// Returns (is_200, is_404) for a single HTTP GET over a fresh loopback TcpStream.
fn probe_single_addr_path(
    addr: SocketAddr,
    host: &str,
    port: u16,
    path: &str,
    timeout: Duration,
) -> Result<(bool, bool), String> {
    let mut stream = TcpStream::connect_timeout(&addr, timeout)
        .map_err(|e| format!("connect {} failed: {}", addr, e))?;

    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));

    let request = build_probe_request(path, host, port);

    stream
        .write_all(request.as_bytes())
        .map_err(|e| format!("write health probe failed: {}", e))?;

    let mut received: Vec<u8> = Vec::with_capacity(256);
    let mut chunk = [0u8; 256];
    while received.len() < 1024 {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                received.extend_from_slice(&chunk[..n]);
                if received.contains(&b'\n') {
                    break;
                }
            }
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            Err(err) => {
                if !received.is_empty() {
                    break;
                }
                return Err(format!("read health probe failed: {}", err));
            }
        }
    }

    if received.is_empty() {
        return Ok((false, false));
    }

    let head = String::from_utf8_lossy(&received);
    let first_line = head.lines().next().unwrap_or("");
    Ok((
        is_http_200_status_line(first_line),
        is_http_404_status_line(first_line),
    ))
}

fn probe_single_addr(addr: SocketAddr, host: &str, port: u16, timeout: Duration) -> Result<bool, String> {
    let (ok, not_found) = probe_single_addr_path(addr, host, port, "/api/health", timeout)?;
    if ok {
        return Ok(true);
    }
    if not_found {
        let (snapshot_ok, _) =
            probe_single_addr_path(addr, host, port, "/api/snapshot", timeout)?;
        return Ok(snapshot_ok);
    }
    Ok(false)
}

/// Send a lightweight HTTP/1.1 GET /api/health probe over resolved loopback TcpStreams.
/// Only when /api/health returns HTTP 404 (older running daemon) does it fall back to
/// GET /api/snapshot HTTP/1.1 for backward compatibility.
pub fn probe_loopback_health(host: &str, port: u16, timeout: Duration) -> Result<bool, String> {
    let addrs = resolve_loopback_addrs(host, port)?;
    let mut last_err: Option<String> = None;
    let mut saw_non_200 = false;

    for addr in addrs {
        match probe_single_addr(addr, host, port, timeout) {
            Ok(true) => return Ok(true),
            Ok(false) => {
                saw_non_200 = true;
            }
            Err(err) => {
                last_err = Some(err);
            }
        }
    }

    if saw_non_200 {
        Ok(false)
    } else {
        Err(last_err.unwrap_or_else(|| "no loopback address responded".to_string()))
    }
}

pub fn detect_repo_root() -> Option<PathBuf> {
    if let Ok(env_root) = std::env::var("TEAMUP_REPO_ROOT") {
        let candidate = PathBuf::from(env_root);
        if is_engine_root(&candidate) {
            return Some(candidate);
        }
    }

    let mut roots: Vec<PathBuf> = Vec::new();
    if let Ok(cwd) = std::env::current_dir() {
        roots.push(cwd);
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            roots.push(parent.to_path_buf());
        }
    }

    for start in roots {
        let mut cursor: Option<&Path> = Some(start.as_path());
        while let Some(dir) = cursor {
            if is_engine_root(dir) {
                return Some(dir.to_path_buf());
            }
            cursor = dir.parent();
        }
    }

    None
}

fn is_engine_root(candidate: &Path) -> bool {
    candidate.join("src").join("teamupd").is_dir()
        && candidate.join("window").join("kimi_vendor").is_dir()
}

pub fn detect_bundled_engine_root(resource_dir: Option<&Path>) -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(rd) = resource_dir {
        candidates.push(rd.join("engine"));
        candidates.push(rd.join("engine").join("bundled-engine"));
        candidates.push(rd.to_path_buf());
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            candidates.push(parent.join("engine"));
        }
    }

    candidates
        .into_iter()
        .find(|candidate| is_engine_root(candidate))
}

pub fn detect_bundled_sidecar_bin() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let parent = exe.parent()?;
    let bin_name = if cfg!(target_os = "windows") {
        "teamupd-sidecar.exe"
    } else {
        "teamupd-sidecar"
    };
    let candidate = parent.join(bin_name);
    if candidate.is_file() {
        Some(candidate)
    } else {
        None
    }
}

pub fn apply_repo_pythonpath(cmd: &mut Command, repo_root: Option<&Path>) {
    cmd.env("PYTHONDONTWRITEBYTECODE", "1");
    if let Some(root) = repo_root {
        cmd.current_dir(root);
        cmd.env("TEAMUP_RUNTIME_ROOT", root);
        cmd.env("PYTHONPATH", root.join("src"));
    } else {
        cmd.env_remove("TEAMUP_RUNTIME_ROOT");
    }
}

fn configure_hidden_command(cmd: &mut Command) {
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(unix)]
    {
        cmd.process_group(0);
    }
}

fn preflight_python(
    candidate: &str,
    engine_root: Option<&Path>,
    timeout: Duration,
    cancel_flag: Option<&AtomicBool>,
) -> Result<(), String> {
    if cancel_flag.map(|f| f.load(Ordering::Relaxed)).unwrap_or(false) {
        return Err(format!("{}: preflight cancelled", candidate));
    }
    let mut cmd = Command::new(candidate);
    cmd.args([
        "-B",
        "-c",
        "import sys, teamupd; assert sys.version_info >= (3, 11)",
    ])
    .stdin(Stdio::null())
    .stdout(Stdio::null())
    .stderr(Stdio::null());

    apply_repo_pythonpath(&mut cmd, engine_root);
    configure_hidden_command(&mut cmd);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("{}: spawn failed ({})", candidate, e))?;

    let deadline = Instant::now() + timeout;
    loop {
        if cancel_flag.map(|f| f.load(Ordering::Relaxed)).unwrap_or(false) {
            let _ = child.kill();
            let _ = child.wait();
            return Err(format!("{}: preflight cancelled", candidate));
        }
        match child.try_wait() {
            Ok(Some(status)) => {
                if status.success() {
                    return Ok(());
                }
                return Err(format!("{}: preflight exited with {}", candidate, status));
            }
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(format!(
                        "{}: preflight timed out after {}s",
                        candidate,
                        timeout.as_secs()
                    ));
                }
                thread::sleep(Duration::from_millis(25));
            }
            Err(err) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("{}: preflight wait error ({})", candidate, err));
            }
        }
    }
}

enum SpawnError {
    Integrity(String),
    Launch(String),
}

pub struct SidecarManager {
    config: SidecarConfig,
    child: Option<Child>,
    last_error: Option<String>,
    engine_mode: Option<String>,
    cancel_flag: Arc<AtomicBool>,
}

impl SidecarManager {
    pub fn new(config: SidecarConfig) -> Self {
        Self {
            config,
            child: None,
            last_error: None,
            engine_mode: None,
            cancel_flag: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn cancel_token(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.cancel_flag)
    }

    pub fn config(&self) -> &SidecarConfig {
        &self.config
    }

    pub fn set_resource_dir(&mut self, dir: Option<PathBuf>) {
        self.config.resource_dir = dir;
    }

    fn refresh_child_state(&mut self) {
        if let Some(child) = self.child.as_mut() {
            match child.try_wait() {
                Ok(Some(status)) => {
                    self.last_error = Some(format!("managed teamupd exited with {}", status));
                    self.child = None;
                    self.engine_mode = None;
                }
                Ok(None) => {}
                Err(err) => {
                    self.last_error = Some(format!("failed to poll teamupd child: {}", err));
                }
            }
        }
    }

    pub fn status(&mut self) -> SidecarStatus {
        self.refresh_child_state();
        let healthy = probe_loopback_health(
            &self.config.host,
            self.config.port,
            Duration::from_millis(1500),
        )
        .unwrap_or(false);
        if healthy && self.child.is_none() && self.engine_mode.is_none() {
            self.engine_mode = Some("external".to_string());
        }
        let managed_pid = self.child.as_ref().map(|c| c.id());
        SidecarStatus {
            running: healthy || managed_pid.is_some(),
            managed_pid,
            url: self.config.base_url(),
            healthy,
            last_error: self.last_error.clone(),
            engine_mode: self.engine_mode.clone(),
        }
    }

    fn resolve_engine_root(&self, enforce_integrity: bool) -> Option<PathBuf> {
        if enforce_integrity {
            // In enforced release mode, never trust repo_root (TEAMUP_REPO_ROOT, cwd, or install-dir decoy).
            detect_bundled_engine_root(self.config.resource_dir.as_deref())
        } else {
            self.config
                .repo_root
                .clone()
                .or_else(|| detect_bundled_engine_root(self.config.resource_dir.as_deref()))
        }
    }

    /// Reuse an already-running local teamupd instance, or launch via system Python >= 3.11,
    /// falling back to the bundled standalone sidecar binary.
    pub fn ensure_running(&mut self) -> SidecarStatus {
        self.ensure_running_with_policy(
            crate::integrity::should_enforce_integrity(),
            crate::integrity::embedded_manifest_sha256(),
        )
    }

    fn ensure_running_with_policy(
        &mut self,
        enforce_integrity: bool,
        expected_manifest_sha256: &str,
    ) -> SidecarStatus {
        self.refresh_child_state();
        if self.cancel_flag.load(Ordering::Relaxed) {
            return self.status();
        }
        if probe_loopback_health(
            &self.config.host,
            self.config.port,
            Duration::from_millis(1500),
        )
        .unwrap_or(false)
        {
            self.last_error = None;
            if self.child.is_none() {
                self.engine_mode = Some("external".to_string());
            }
            return self.status();
        }

        if self.child.is_none() {
            let effective_engine_root = self.resolve_engine_root(enforce_integrity);
            self.engine_mode = None;

            let mut bundled_attempted = false;
            if let Err(py_err) = self.spawn_python_sidecar_with_policy(
                enforce_integrity,
                expected_manifest_sha256,
            ) {
                if self.cancel_flag.load(Ordering::Relaxed) {
                    return self.status();
                }
                match py_err {
                    SpawnError::Integrity(integrity_err) => {
                        // Never fall back past an integrity verification failure.
                        self.last_error = Some(integrity_err);
                        return self.status();
                    }
                    SpawnError::Launch(launch_err) => {
                        self.last_error = Some(launch_err);
                        match self.spawn_bundled_sidecar_with_policy(
                            effective_engine_root.as_deref(),
                            enforce_integrity,
                            expected_manifest_sha256,
                        ) {
                            Ok(()) => {
                                bundled_attempted = true;
                                self.last_error = None;
                            }
                            Err(SpawnError::Integrity(integrity_err)) => {
                                self.last_error = Some(integrity_err);
                                return self.status();
                            }
                            Err(SpawnError::Launch(bundle_err)) => {
                                self.last_error = Some(format!(
                                    "{}; bundled sidecar fallback failed: {}",
                                    self.last_error.take().unwrap_or_default(),
                                    bundle_err
                                ));
                                return self.status();
                            }
                        }
                    }
                }
            }

            let mut deadline = Instant::now() + Duration::from_secs(12);
            while Instant::now() < deadline {
                if self.cancel_flag.load(Ordering::Relaxed) {
                    self.shutdown();
                    return self.status();
                }
                if probe_loopback_health(
                    &self.config.host,
                    self.config.port,
                    Duration::from_millis(1500),
                )
                .unwrap_or(false)
                {
                    self.last_error = None;
                    return self.status();
                }
                self.refresh_child_state();
                if self.child.is_none() {
                    if !bundled_attempted {
                        match self.spawn_bundled_sidecar_with_policy(
                            effective_engine_root.as_deref(),
                            enforce_integrity,
                            expected_manifest_sha256,
                        ) {
                            Ok(()) => {
                                bundled_attempted = true;
                                deadline = Instant::now() + Duration::from_secs(15);
                                continue;
                            }
                            Err(SpawnError::Integrity(integrity_err)) => {
                                self.last_error = Some(integrity_err);
                            }
                            Err(SpawnError::Launch(bundle_err)) => {
                                self.last_error = Some(format!(
                                    "{}; bundled sidecar fallback failed: {}",
                                    self.last_error.take().unwrap_or_default(),
                                    bundle_err
                                ));
                            }
                        }
                    }
                    break;
                }
                thread::sleep(Duration::from_millis(200));
            }
        }

        self.status()
    }

    fn spawn_python_sidecar_with_policy(
        &mut self,
        enforce_integrity: bool,
        expected_manifest_sha256: &str,
    ) -> Result<(), SpawnError> {
        if !is_loopback_host(&self.config.host) {
            return Err(SpawnError::Launch(format!(
                "refusing to bind sidecar to non-loopback host '{}'",
                self.config.host
            )));
        }

        let effective_engine_root = self.resolve_engine_root(enforce_integrity);

        if enforce_integrity {
            let engine_root = effective_engine_root.as_deref().ok_or_else(|| {
                SpawnError::Integrity(
                    "Bundled engine integrity check failed (bundled engine directory not found)"
                        .to_string(),
                )
            })?;
            if let Err(err) =
                crate::integrity::verify_bundled_engine(engine_root, expected_manifest_sha256)
            {
                return Err(SpawnError::Integrity(format!(
                    "Bundled engine integrity check failed ({})",
                    err
                )));
            }
        }

        let port_str = self.config.port.to_string();
        let mut errors: Vec<String> = Vec::new();
        for candidate in &self.config.python_candidates {
            if self.cancel_flag.load(Ordering::Relaxed) {
                return Err(SpawnError::Launch("sidecar launch cancelled".to_string()));
            }
            if let Err(preflight_err) = preflight_python(
                candidate,
                effective_engine_root.as_deref(),
                PYTHON_PREFLIGHT_TIMEOUT,
                Some(self.cancel_flag.as_ref()),
            ) {
                errors.push(preflight_err);
                continue;
            }

            let mut cmd = Command::new(candidate);
            cmd.args(["-B", "-m", "teamupd", "--port", &port_str])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .env("PYTHONUNBUFFERED", "1")
                .env("TEAMUP_HOST", &self.config.host)
                .env("TEAMUP_PORT", &port_str);

            apply_repo_pythonpath(&mut cmd, effective_engine_root.as_deref());
            configure_hidden_command(&mut cmd);

            match cmd.spawn() {
                Ok(child) => {
                    self.child = Some(child);
                    self.engine_mode = Some("system_python".to_string());
                    self.last_error = None;
                    return Ok(());
                }
                Err(err) => {
                    errors.push(format!("{}: {}", candidate, err));
                }
            }
        }

        Err(SpawnError::Launch(format!(
            "unable to launch `python -B -m teamupd --port {}` ({})",
            port_str,
            errors.join("; ")
        )))
    }

    fn spawn_bundled_sidecar_with_policy(
        &mut self,
        engine_root: Option<&Path>,
        enforce_integrity: bool,
        expected_manifest_sha256: &str,
    ) -> Result<(), SpawnError> {
        if !is_loopback_host(&self.config.host) {
            return Err(SpawnError::Launch(format!(
                "refusing to bind sidecar to non-loopback host '{}'",
                self.config.host
            )));
        }

        let bin = self
            .config
            .bundled_sidecar_bin
            .as_ref()
            .filter(|p| p.is_file())
            .ok_or_else(|| SpawnError::Launch("bundled sidecar binary not found".to_string()))?;

        if enforce_integrity {
            let bundled_root = detect_bundled_engine_root(self.config.resource_dir.as_deref())
                .or_else(|| engine_root.map(Path::to_path_buf));
            if let Err(err) = crate::integrity::verify_bundled_sidecar(
                bin,
                bundled_root.as_deref(),
                expected_manifest_sha256,
            ) {
                return Err(SpawnError::Integrity(format!(
                    "Bundled sidecar integrity check failed ({})",
                    err
                )));
            }
        }

        let port_str = self.config.port.to_string();
        let mut cmd = Command::new(bin);
        cmd.arg("--port")
            .arg(&port_str)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("TEAMUP_HOST", &self.config.host)
            .env("TEAMUP_PORT", &port_str)
            .env_remove("PYTHONPATH")
            .env_remove("TEAMUP_RUNTIME_ROOT");

        configure_hidden_command(&mut cmd);

        match cmd.spawn() {
            Ok(child) => {
                self.child = Some(child);
                self.engine_mode = Some("bundled_sidecar".to_string());
                self.last_error = None;
                Ok(())
            }
            Err(err) => Err(SpawnError::Launch(format!(
                "bundled sidecar spawn failed: {}",
                err
            ))),
        }
    }

    pub fn restart(&mut self) -> SidecarStatus {
        self.shutdown();
        self.ensure_running()
    }

    pub fn shutdown(&mut self) {
        if let Some(mut child) = self.child.take() {
            self.engine_mode = None;
            #[cfg(target_os = "windows")]
            {
                let pid_str = child.id().to_string();
                let mut tk = Command::new("taskkill");
                tk.args(["/PID", &pid_str, "/T", "/F"])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .creation_flags(CREATE_NO_WINDOW);
                let _ = tk.status();
            }
            #[cfg(unix)]
            {
                let pgid_arg = format!("-{}", child.id());
                let _ = Command::new("kill")
                    .args(["-TERM", &pgid_arg])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status();
                let deadline = Instant::now() + Duration::from_millis(1500);
                while Instant::now() < deadline {
                    match child.try_wait() {
                        Ok(Some(_)) => return,
                        Ok(None) => thread::sleep(Duration::from_millis(50)),
                        Err(_) => break,
                    }
                }
                let _ = Command::new("kill")
                    .args(["-KILL", &pgid_arg])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status();
            }

            let _ = child.kill();
            let _ = child.wait();
        } else {
            self.engine_mode = None;
        }
    }
}

impl Drop for SidecarManager {
    fn drop(&mut self) {
        self.shutdown();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    fn unique_temp_dir(tag: &str) -> PathBuf {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        std::env::temp_dir().join(format!("teamup-sidecar-{}-{}-{}", tag, std::process::id(), nanos))
    }

    fn make_engine_root(root: &Path) {
        std::fs::create_dir_all(root.join("src").join("teamupd")).unwrap();
        std::fs::create_dir_all(root.join("window").join("kimi_vendor")).unwrap();
    }

    #[test]
    fn default_config_uses_loopback_8766() {
        let cfg = SidecarConfig::default();
        assert_eq!(cfg.host, "127.0.0.1");
        assert_eq!(cfg.port, 8766);
        assert_eq!(cfg.base_url(), "http://127.0.0.1:8766");
        assert!(!cfg.python_candidates.is_empty());
        assert!(cfg.python_candidates.iter().any(|c| c.starts_with("python")));
        assert_eq!(cfg.resource_dir, None);
        assert_eq!(cfg.bundled_sidecar_bin, detect_bundled_sidecar_bin());
    }

    #[test]
    fn loopback_host_validation_accepts_only_canonical_literals() {
        assert!(is_loopback_host("127.0.0.1"));
        assert!(is_loopback_host("localhost"));
        assert!(is_loopback_host("::1"));
        assert!(is_loopback_host("[::1]"));

        assert!(!is_loopback_host("LOCALHOST"));
        assert!(!is_loopback_host(" 127.0.0.1 "));
        assert!(!is_loopback_host("0.0.0.0"));
        assert!(!is_loopback_host("192.168.1.10"));
        assert!(!is_loopback_host("169.254.169.254"));
        assert!(!is_loopback_host("example.com"));
        assert!(!is_loopback_host(""));
    }

    #[test]
    fn status_line_matcher_requires_exact_http_200_space() {
        assert!(is_http_200_status_line("HTTP/1.1 200 OK"));
        assert!(is_http_200_status_line("HTTP/1.0 200 OK"));
        assert!(!is_http_200_status_line("HTTP/1.1 2000 Weird"));
        assert!(!is_http_200_status_line("HTTP/1.1 403 Forbidden"));
        assert!(is_http_404_status_line("HTTP/1.1 404 Not Found"));
        assert!(!is_http_404_status_line("HTTP/1.1 4040 Weird"));
    }

    #[test]
    fn format_loopback_url_brackets_ipv6() {
        assert_eq!(format_loopback_url("127.0.0.1", 8766), "http://127.0.0.1:8766");
        assert_eq!(format_loopback_url("::1", 8766), "http://[::1]:8766");
        assert_eq!(format_loopback_url("[::1]", 8766), "http://[::1]:8766");
    }

    #[test]
    fn probe_rejects_non_loopback_host() {
        let err = probe_loopback_health("example.com", 8766, Duration::from_millis(100))
            .expect_err("non-loopback host must be rejected");
        assert!(err.contains("non-loopback"));
    }

    #[test]
    fn detect_bundled_engine_root_finds_engine_subdir_and_root() {
        let base = unique_temp_dir("engine-root");
        let sub_dir = base.join("with-engine-subdir");
        make_engine_root(&sub_dir.join("engine"));
        assert_eq!(
            detect_bundled_engine_root(Some(&sub_dir)),
            Some(sub_dir.join("engine"))
        );

        let flat_dir = base.join("flat-layout");
        make_engine_root(&flat_dir);
        assert_eq!(detect_bundled_engine_root(Some(&flat_dir)), Some(flat_dir));

        // Missing kimi_vendor must not qualify as a bundled engine root.
        let incomplete = base.join("incomplete");
        std::fs::create_dir_all(incomplete.join("src").join("teamupd")).unwrap();
        assert_ne!(detect_bundled_engine_root(Some(&incomplete)), Some(incomplete.clone()));
        assert_ne!(detect_bundled_engine_root(Some(&incomplete)), Some(incomplete.join("engine")));

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn user_agent_uses_cargo_pkg_version() {
        assert_eq!(USER_AGENT, concat!("team-up-desktop/", env!("CARGO_PKG_VERSION")));
        let req = build_probe_request("/api/health", "127.0.0.1", 8766);
        assert!(req.starts_with("GET /api/health HTTP/1.1\r\n"));
        assert!(req.contains(&format!(
            "User-Agent: team-up-desktop/{}\r\n",
            env!("CARGO_PKG_VERSION")
        )));
    }

    #[test]
    fn health_probe_uses_api_health_first() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 512];
            let n = stream.read(&mut buf).unwrap_or(0);
            let req = String::from_utf8_lossy(&buf[..n]).to_string();
            assert!(req.starts_with("GET /api/health HTTP/1.1\r\n"), "unexpected req: {}", req);
            assert!(req.contains("User-Agent: team-up-desktop/"));
            stream
                .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                .unwrap();
        });

        let ok = probe_loopback_health("127.0.0.1", port, Duration::from_secs(2)).unwrap();
        assert!(ok);
        handle.join().unwrap();
    }

    #[test]
    fn health_probe_falls_back_to_snapshot_only_on_404() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            for (expected_path, status_line) in [
                ("/api/health", "HTTP/1.1 404 Not Found"),
                ("/api/snapshot", "HTTP/1.1 200 OK"),
            ] {
                let (mut stream, _) = listener.accept().unwrap();
                let mut buf = [0u8; 512];
                let n = stream.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]).to_string();
                assert!(
                    req.starts_with(&format!("GET {} HTTP/1.1\r\n", expected_path)),
                    "unexpected req: {}",
                    req
                );
                let resp = format!(
                    "{}\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}",
                    status_line
                );
                stream.write_all(resp.as_bytes()).unwrap();
            }
        });

        let ok = probe_loopback_health("127.0.0.1", port, Duration::from_secs(2)).unwrap();
        assert!(ok);
        handle.join().unwrap();
    }

    #[test]
    fn sidecar_status_exposes_engine_mode() {
        let status = SidecarStatus {
            running: true,
            managed_pid: Some(1234),
            url: "http://127.0.0.1:8766".to_string(),
            healthy: true,
            last_error: None,
            engine_mode: Some("system_python".to_string()),
        };
        assert_eq!(status.engine_mode.as_deref(), Some("system_python"));
        let json = serde_json::to_string(&status).unwrap();
        assert!(json.contains("\"engine_mode\":\"system_python\""));

        let mut mgr = SidecarManager::new(SidecarConfig {
            port: 1,
            repo_root: None,
            ..SidecarConfig::default()
        });
        assert_eq!(mgr.status().engine_mode, None);
        mgr.set_resource_dir(Some(PathBuf::from("custom-resources")));
        assert_eq!(mgr.config().resource_dir, Some(PathBuf::from("custom-resources")));
    }

    #[test]
    fn apply_repo_pythonpath_disables_bytecode_writes() {
        let mut cmd = Command::new("python");
        apply_repo_pythonpath(&mut cmd, None);
        let has_no_bytecode = cmd.get_envs().any(|(k, v)| {
            k == std::ffi::OsStr::new("PYTHONDONTWRITEBYTECODE")
                && v == Some(std::ffi::OsStr::new("1"))
        });
        assert!(has_no_bytecode, "PYTHONDONTWRITEBYTECODE=1 must be set");
    }

    #[test]
    fn enforced_integrity_ignores_repo_root_and_fails_closed_when_bundle_missing() {
        let base = unique_temp_dir("enforced-missing-bundle");
        let decoy_repo = base.join("decoy-repo");
        make_engine_root(&decoy_repo);

        // Allocate an ephemeral unused loopback port so probe_loopback_health returns false immediately.
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        drop(listener);

        let mut mgr = SidecarManager::new(SidecarConfig {
            host: "127.0.0.1".to_string(),
            port,
            python_candidates: vec!["nonexistent-python-binary-for-test".to_string()],
            repo_root: Some(decoy_repo.clone()),
            resource_dir: Some(base.join("empty-resources")),
            bundled_sidecar_bin: None,
        });

        assert_eq!(mgr.resolve_engine_root(true), None);
        assert_eq!(mgr.resolve_engine_root(false), Some(decoy_repo));

        let fake_sha = "a".repeat(64);
        let status = mgr.ensure_running_with_policy(true, &fake_sha);
        assert!(!status.running);
        assert!(!status.healthy);
        assert_eq!(status.engine_mode, None);
        let err = status.last_error.expect("expected integrity error");
        assert!(
            err.contains("Bundled engine integrity check failed"),
            "unexpected error: {}",
            err
        );

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn enforced_integrity_does_not_fallback_to_sidecar_on_engine_tamper() {
        let base = unique_temp_dir("enforced-no-fallback");
        let resources = base.join("resources");
        let engine = resources.join("engine");
        make_engine_root(&engine);

        let py_file = engine.join("src").join("teamupd").join("__init__.py");
        std::fs::write(&py_file, b"VERSION = \"0.9.3\"\n").unwrap();

        let sidecar_bin = base.join("teamupd-sidecar.exe");
        std::fs::write(&sidecar_bin, b"INTACT-SIDECAR-BINARY").unwrap();

        let mut files = std::collections::BTreeMap::new();
        files.insert(
            "src/teamupd/__init__.py".to_string(),
            crate::integrity::sha256_file(&py_file).unwrap(),
        );
        let manifest = crate::integrity::IntegrityManifest {
            schema: crate::integrity::INTEGRITY_SCHEMA_V1.to_string(),
            version: "0.9.3".to_string(),
            sidecar: crate::integrity::SidecarIntegrity {
                filename: "teamupd-sidecar.exe".to_string(),
                sha256: crate::integrity::sha256_file(&sidecar_bin).unwrap(),
                stub: false,
            },
            files,
        };
        let manifest_bytes = serde_json::to_vec_pretty(&manifest).unwrap();
        std::fs::write(
            engine.join(crate::integrity::INTEGRITY_MANIFEST_FILENAME),
            &manifest_bytes,
        )
        .unwrap();
        let manifest_sha = crate::integrity::sha256_bytes(&manifest_bytes);

        // Tamper with engine file while leaving INTEGRITY.json and sidecar_bin completely intact.
        std::fs::write(&py_file, b"VERSION = \"0.9.3\"\n# tampered\n").unwrap();

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        drop(listener);

        let mut mgr = SidecarManager::new(SidecarConfig {
            host: "127.0.0.1".to_string(),
            port,
            python_candidates: vec!["nonexistent-python-binary-for-test".to_string()],
            repo_root: None,
            resource_dir: Some(resources),
            bundled_sidecar_bin: Some(sidecar_bin),
        });

        let status = mgr.ensure_running_with_policy(true, &manifest_sha);
        assert!(!status.running);
        assert!(!status.healthy);
        assert_eq!(status.managed_pid, None);
        assert_eq!(status.engine_mode, None);
        let err = status.last_error.expect("expected tamper error");
        assert!(
            err.contains("Bundled engine integrity check failed"),
            "expected engine integrity failure without fallback, got: {}",
            err
        );
        assert!(
            !err.contains("bundled sidecar fallback"),
            "must NOT attempt bundled sidecar fallback after integrity failure: {}",
            err
        );

        let _ = std::fs::remove_dir_all(&base);
    }
}
