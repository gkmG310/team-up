use serde::{Deserialize, Serialize};
use std::io::{Read, Write};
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

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SidecarConfig {
    pub host: String,
    pub port: u16,
    pub python_candidates: Vec<String>,
    pub repo_root: Option<PathBuf>,
}

impl Default for SidecarConfig {
    fn default() -> Self {
        let python_candidates = if cfg!(target_os = "windows") {
            vec![
                "python".to_string(),
                "python3".to_string(),
                "py".to_string(),
            ]
        } else {
            vec!["python3".to_string(), "python".to_string()]
        };

        Self {
            host: DEFAULT_HOST.to_string(),
            port: DEFAULT_PORT,
            python_candidates,
            repo_root: detect_repo_root(),
        }
    }
}

impl SidecarConfig {
    pub fn base_url(&self) -> String {
        let host = if self.host.contains(':') && !self.host.starts_with('[') {
            format!("[{}]", self.host)
        } else {
            self.host.clone()
        };
        format!("http://{}:{}", host, self.port)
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

/// Strictly restrict health probes to local loopback addresses to prevent SSRF.
pub fn is_loopback_host(host: &str) -> bool {
    let trimmed = host.trim().trim_matches(|c| c == '[' || c == ']');
    trimmed.eq_ignore_ascii_case("127.0.0.1")
        || trimmed.eq_ignore_ascii_case("localhost")
        || trimmed == "::1"
}

fn resolve_loopback_addr(host: &str, port: u16) -> Result<SocketAddr, String> {
    if !is_loopback_host(host) {
        return Err(format!(
            "refusing non-loopback host '{}'; only 127.0.0.1, localhost, or ::1 are permitted",
            host
        ));
    }

    let trimmed = host.trim().trim_matches(|c| c == '[' || c == ']');
    let addrs = (trimmed, port)
        .to_socket_addrs()
        .map_err(|e| format!("failed to resolve loopback address {}:{}: {}", trimmed, port, e))?;

    for addr in addrs {
        if addr.ip().is_loopback() {
            return Ok(addr);
        }
    }

    Err(format!(
        "resolved address for {}:{} is not loopback",
        trimmed, port
    ))
}

/// Send a lightweight HTTP/1.1 GET /api/snapshot probe over a loopback TcpStream.
pub fn probe_loopback_health(host: &str, port: u16, timeout: Duration) -> Result<bool, String> {
    let addr = resolve_loopback_addr(host, port)?;
    let mut stream = TcpStream::connect_timeout(&addr, timeout)
        .map_err(|e| format!("connect {} failed: {}", addr, e))?;

    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));

    let host_header = if host.trim() == "::1" {
        format!("[::1]:{}", port)
    } else {
        format!("{}:{}", host.trim(), port)
    };
    let request = format!(
        "GET /api/snapshot HTTP/1.1\r\nHost: {}\r\nConnection: close\r\nUser-Agent: team-up-desktop/0.8.8\r\n\r\n",
        host_header
    );

    stream
        .write_all(request.as_bytes())
        .map_err(|e| format!("write health probe failed: {}", e))?;

    let mut buf = [0u8; 256];
    let n = stream
        .read(&mut buf)
        .map_err(|e| format!("read health probe failed: {}", e))?;
    if n == 0 {
        return Ok(false);
    }

    let head = String::from_utf8_lossy(&buf[..n]);
    let first_line = head.lines().next().unwrap_or("");
    Ok(first_line.starts_with("HTTP/1.1 200") || first_line.starts_with("HTTP/1.0 200"))
}

fn detect_repo_root() -> Option<PathBuf> {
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

        let mut errors: Vec<String> = Vec::new();
        for candidate in &self.config.python_candidates {
            let mut cmd = Command::new(candidate);
            cmd.args(["-m", "teamupd"])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .env("PYTHONUNBUFFERED", "1")
                .env("TEAMUP_HOST", &self.config.host)
                .env("TEAMUP_PORT", self.config.port.to_string());

            if let Some(root) = &self.config.repo_root {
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
            "unable to launch `python -m teamupd` ({})",
            errors.join("; ")
        ))
    }

    pub fn restart(&mut self) -> SidecarStatus {
        self.shutdown();
        self.ensure_running()
    }

    pub fn shutdown(&mut self) {
        if let Some(mut child) = self.child.take() {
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
    fn loopback_host_validation_blocks_ssrf() {
        assert!(is_loopback_host("127.0.0.1"));
        assert!(is_loopback_host("localhost"));
        assert!(is_loopback_host("LOCALHOST"));
        assert!(is_loopback_host("::1"));
        assert!(is_loopback_host("[::1]"));

        assert!(!is_loopback_host("0.0.0.0"));
        assert!(!is_loopback_host("192.168.1.10"));
        assert!(!is_loopback_host("169.254.169.254"));
        assert!(!is_loopback_host("example.com"));
        assert!(!is_loopback_host(""));
    }

    #[test]
    fn probe_rejects_non_loopback_host() {
        let err = probe_loopback_health("example.com", 8766, Duration::from_millis(100))
            .expect_err("non-loopback host must be rejected");
        assert!(err.contains("non-loopback"));
    }
}
