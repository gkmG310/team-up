use serde::{Deserialize, Serialize};
use std::io::{ErrorKind, Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

pub const CREATE_NO_WINDOW: u32 = 0x08000000;
pub const DEFAULT_HOST: &str = "127.0.0.1";
pub const DEFAULT_PORT: u16 = 8766;
pub const PYTHON_PREFLIGHT_TIMEOUT: Duration = Duration::from_secs(3);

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
}

impl Default for SidecarConfig {
    fn default() -> Self {
        Self {
            host: DEFAULT_HOST.to_string(),
            port: DEFAULT_PORT,
            python_candidates: default_python_candidates(),
            repo_root: detect_repo_root(),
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
}

/// Strictly restrict health probes to exact canonical loopback literals to prevent SSRF.
pub fn is_loopback_host(host: &str) -> bool {
    matches!(host, "127.0.0.1" | "localhost" | "::1" | "[::1]")
}

fn is_http_200_status_line(line: &str) -> bool {
    line.starts_with("HTTP/1.1 200 ") || line.starts_with("HTTP/1.0 200 ")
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

fn probe_single_addr(addr: SocketAddr, host: &str, port: u16, timeout: Duration) -> Result<bool, String> {
    let mut stream = TcpStream::connect_timeout(&addr, timeout)
        .map_err(|e| format!("connect {} failed: {}", addr, e))?;

    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));

    let host_header = if host == "::1" {
        format!("[::1]:{}", port)
    } else {
        format!("{}:{}", host, port)
    };
    let request = format!(
        "GET /api/snapshot HTTP/1.1\r\nHost: {}\r\nConnection: close\r\nUser-Agent: team-up-desktop/0.8.8\r\n\r\n",
        host_header
    );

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
        return Ok(false);
    }

    let head = String::from_utf8_lossy(&received);
    let first_line = head.lines().next().unwrap_or("");
    Ok(is_http_200_status_line(first_line))
}

/// Send a lightweight HTTP/1.1 GET /api/snapshot probe over resolved loopback TcpStreams.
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
        if candidate.join("src").join("teamupd").is_dir() {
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
            if dir.join("src").join("teamupd").is_dir() {
                return Some(dir.to_path_buf());
            }
            cursor = dir.parent();
        }
    }

    None
}

pub fn apply_repo_pythonpath(cmd: &mut Command, repo_root: Option<&Path>) {
    if let Some(root) = repo_root {
        cmd.current_dir(root);
        let src_dir = root.join("src");
        if src_dir.is_dir() {
            let pythonpath = match std::env::var_os("PYTHONPATH") {
                Some(existing) if !existing.is_empty() => {
                    let mut paths = vec![src_dir];
                    paths.extend(std::env::split_paths(&existing));
                    std::env::join_paths(paths).ok()
                }
                _ => Some(src_dir.into_os_string()),
            };
            if let Some(val) = pythonpath {
                cmd.env("PYTHONPATH", val);
            }
        }
    }
}

fn configure_hidden_command(cmd: &mut Command) {
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = cmd;
    }
}

fn preflight_python(candidate: &str, repo_root: Option<&Path>, timeout: Duration) -> Result<(), String> {
    let mut cmd = Command::new(candidate);
    cmd.args([
        "-c",
        "import sys, teamupd; assert sys.version_info >= (3, 11)",
    ])
    .stdin(Stdio::null())
    .stdout(Stdio::null())
    .stderr(Stdio::null());

    apply_repo_pythonpath(&mut cmd, repo_root);
    configure_hidden_command(&mut cmd);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("{}: spawn failed ({})", candidate, e))?;

    let deadline = Instant::now() + timeout;
    loop {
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

pub struct SidecarManager {
    config: SidecarConfig,
    child: Option<Child>,
    last_error: Option<String>,
}

impl SidecarManager {
    pub fn new(config: SidecarConfig) -> Self {
        Self {
            config,
            child: None,
            last_error: None,
        }
    }

    pub fn config(&self) -> &SidecarConfig {
        &self.config
    }

    fn refresh_child_state(&mut self) {
        if let Some(child) = self.child.as_mut() {
            match child.try_wait() {
                Ok(Some(status)) => {
                    self.last_error = Some(format!("managed teamupd exited with {}", status));
                    self.child = None;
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
            Duration::from_millis(450),
        )
        .unwrap_or(false);
        let managed_pid = self.child.as_ref().map(|c| c.id());
        SidecarStatus {
            running: healthy || managed_pid.is_some(),
            managed_pid,
            url: self.config.base_url(),
            healthy,
            last_error: self.last_error.clone(),
        }
    }

    /// Reuse an already-running local teamupd instance, or spawn a managed Python sidecar.
    pub fn ensure_running(&mut self) -> SidecarStatus {
        self.refresh_child_state();
        if probe_loopback_health(
            &self.config.host,
            self.config.port,
            Duration::from_millis(450),
        )
        .unwrap_or(false)
        {
            self.last_error = None;
            return self.status();
        }

        if self.child.is_none() {
            if let Err(err) = self.spawn_python_sidecar() {
                self.last_error = Some(err);
                return self.status();
            }
        }

        let deadline = Instant::now() + Duration::from_secs(4);
        while Instant::now() < deadline {
            if probe_loopback_health(
                &self.config.host,
                self.config.port,
                Duration::from_millis(350),
            )
            .unwrap_or(false)
            {
                self.last_error = None;
                return self.status();
            }
            self.refresh_child_state();
            if self.child.is_none() {
                break;
            }
            thread::sleep(Duration::from_millis(200));
        }

        self.status()
    }

    fn spawn_python_sidecar(&mut self) -> Result<(), String> {
        if !is_loopback_host(&self.config.host) {
            return Err(format!(
                "refusing to bind sidecar to non-loopback host '{}'",
                self.config.host
            ));
        }

        let port_str = self.config.port.to_string();
        let mut errors: Vec<String> = Vec::new();
        for candidate in &self.config.python_candidates {
            if let Err(preflight_err) = preflight_python(
                candidate,
                self.config.repo_root.as_deref(),
                PYTHON_PREFLIGHT_TIMEOUT,
            ) {
                errors.push(preflight_err);
                continue;
            }

            let mut cmd = Command::new(candidate);
            cmd.args(["-m", "teamupd", "--port", &port_str])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .env("PYTHONUNBUFFERED", "1")
                .env("TEAMUP_HOST", &self.config.host)
                .env("TEAMUP_PORT", &port_str);

            apply_repo_pythonpath(&mut cmd, self.config.repo_root.as_deref());
            configure_hidden_command(&mut cmd);

            match cmd.spawn() {
                Ok(child) => {
                    self.child = Some(child);
                    self.last_error = None;
                    return Ok(());
                }
                Err(err) => {
                    errors.push(format!("{}: {}", candidate, err));
                }
            }
        }

        Err(format!(
            "unable to launch `python -m teamupd --port {}` ({})",
            port_str,
            errors.join("; ")
        ))
    }

    pub fn restart(&mut self) -> SidecarStatus {
        self.shutdown();
        self.ensure_running()
    }

    pub fn shutdown(&mut self) {
        if let Some(mut child) = self.child.take() {
            #[cfg(unix)]
            {
                let pid_str = child.id().to_string();
                let _ = Command::new("kill")
                    .args(["-TERM", &pid_str])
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
            }

            let _ = child.kill();
            let _ = child.wait();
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

    #[test]
    fn default_config_uses_loopback_8766() {
        let cfg = SidecarConfig::default();
        assert_eq!(cfg.host, "127.0.0.1");
        assert_eq!(cfg.port, 8766);
        assert_eq!(cfg.base_url(), "http://127.0.0.1:8766");
        assert!(!cfg.python_candidates.is_empty());
        assert!(cfg.python_candidates.iter().any(|c| c.starts_with("python")));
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
}
