use crate::sidecar::{
    apply_repo_pythonpath, default_python_candidates, detect_bundled_engine_root,
    detect_bundled_sidecar_bin, detect_repo_root, format_loopback_url, probe_loopback_health,
};
use serde::{Deserialize, Serialize};
use std::io::Read;
use std::path::Path;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;
#[cfg(target_os = "windows")]
use std::path::PathBuf;

pub const CREATE_NO_WINDOW: u32 = 0x08000000;
pub const COMMAND_TIMEOUT: Duration = Duration::from_secs(3);
pub const AGENT_CLIS: [&str; 9] = [
    "codex",
    "agy",
    "opencode",
    "kimi",
    "zcode",
    "dsh",
    "codebuddy",
    "gemini",
    "gh",
];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DoctorCheck {
    pub name: String,
    pub ok: bool,
    pub status: String,
    pub detail: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DoctorReport {
    pub ok: bool,
    pub summary: String,
    pub checks: Vec<DoctorCheck>,
}

fn run_command_with_timeout(mut cmd: Command, timeout: Duration) -> Result<String, String> {
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd.spawn().map_err(|e| e.to_string())?;
    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();

    let stdout_thread = thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut pipe) = stdout_pipe {
            let _ = pipe.read_to_end(&mut buf);
        }
        buf
    });
    let stderr_thread = thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut pipe) = stderr_pipe {
            let _ = pipe.read_to_end(&mut buf);
        }
        buf
    });

    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(exit_status)) => break exit_status,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = stdout_thread.join();
                    let _ = stderr_thread.join();
                    return Err(format!("timed out after {}s", timeout.as_secs()));
                }
                thread::sleep(Duration::from_millis(25));
            }
            Err(err) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = stdout_thread.join();
                let _ = stderr_thread.join();
                return Err(err.to_string());
            }
        }
    };

    let stdout_bytes = stdout_thread.join().unwrap_or_default();
    let stderr_bytes = stderr_thread.join().unwrap_or_default();
    let stdout = String::from_utf8_lossy(&stdout_bytes).trim().to_string();
    let stderr = String::from_utf8_lossy(&stderr_bytes).trim().to_string();
    let combined = if !stdout.is_empty() { stdout } else { stderr };
    let first_line = combined.lines().next().unwrap_or("").trim().to_string();

    if status.success() {
        Ok(if first_line.is_empty() {
            "available".to_string()
        } else {
            first_line
        })
    } else {
        Err(if first_line.is_empty() {
            format!("exited with {}", status)
        } else {
            first_line
        })
    }
}

fn run_hidden_command(program: &str, args: &[&str]) -> Result<String, String> {
    let mut cmd = Command::new(program);
    cmd.args(args);
    run_command_with_timeout(cmd, COMMAND_TIMEOUT)
}

#[cfg(target_os = "windows")]
fn resolve_windows_allowlisted_cli(cli: &str) -> Option<PathBuf> {
    if !AGENT_CLIS.contains(&cli) {
        return None;
    }
    let path_env = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path_env) {
        for ext in [".exe", ".cmd", ".bat"] {
            let candidate = dir.join(format!("{}{}", cli, ext));
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn probe_agent_cli(cli: &str) -> Result<String, String> {
    if !AGENT_CLIS.contains(&cli) {
        return Err(format!("cli '{}' is not in allowlist", cli));
    }

    #[cfg(target_os = "windows")]
    {
        if let Some(resolved) = resolve_windows_allowlisted_cli(cli) {
            let ext = resolved
                .extension()
                .and_then(|e| e.to_str())
                .unwrap_or("")
                .to_ascii_lowercase();
            if ext == "cmd" || ext == "bat" {
                let resolved_str = resolved.to_string_lossy().to_string();
                let mut cmd = Command::new("cmd.exe");
                cmd.args(["/D", "/C", &resolved_str, "--version"]);
                return run_command_with_timeout(cmd, COMMAND_TIMEOUT);
            }
            let mut cmd = Command::new(resolved);
            cmd.arg("--version");
            return run_command_with_timeout(cmd, COMMAND_TIMEOUT);
        }
    }

    run_hidden_command(cli, &["--version"])
}

fn check_python_runtime(
    repo_root: Option<&Path>,
    bundled_engine_root: Option<&Path>,
    bundled_sidecar_bin: Option<&Path>,
) -> DoctorCheck {
    let candidates = default_python_candidates();
    let effective_root = repo_root.or(bundled_engine_root);
    let mut partial_version: Option<String> = None;

    for candidate in &candidates {
        let mut cmd = Command::new(candidate);
        cmd.args([
            "-B",
            "-c",
            "import sys, teamupd; assert sys.version_info >= (3, 11); print(f'Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')",
        ]);
        apply_repo_pythonpath(&mut cmd, effective_root);

        if let Ok(version) = run_command_with_timeout(cmd, COMMAND_TIMEOUT) {
            return DoctorCheck {
                name: "Python Runtime".to_string(),
                ok: true,
                status: "ok".to_string(),
                detail: format!(
                    "{} ({}, teamupd importable, reusing system Python)",
                    candidate, version
                ),
            };
        }

        if partial_version.is_none() {
            if let Ok(ver) = run_hidden_command(candidate, &["-B", "--version"]) {
                partial_version = Some(format!("{} ({})", candidate, ver));
            }
        }
    }

    if let Some(bin) = bundled_sidecar_bin {
        if bin.is_file() {
            return DoctorCheck {
                name: "Python Runtime".to_string(),
                ok: true,
                status: "ok".to_string(),
                detail: "Bundled standalone engine ready; system Python not required".to_string(),
            };
        }
    }

    let detail = match partial_version {
        Some(found) => format!(
            "Found {} but Python >= 3.11 with importable `teamupd` was not satisfied, and bundled sidecar is unavailable.",
            found
        ),
        None => format!(
            "No usable Python >= 3.11 found (checked: {}), and bundled sidecar is unavailable.",
            candidates.join(", ")
        ),
    };

    DoctorCheck {
        name: "Python Runtime".to_string(),
        ok: false,
        status: "error".to_string(),
        detail,
    }
}

fn check_git() -> DoctorCheck {
    match run_hidden_command("git", &["--version"]) {
        Ok(version) => DoctorCheck {
            name: "Git".to_string(),
            ok: true,
            status: "ok".to_string(),
            detail: version,
        },
        Err(err) => DoctorCheck {
            name: "Git".to_string(),
            ok: false,
            status: "error".to_string(),
            detail: format!("git unavailable: {}", err),
        },
    }
}

fn check_local_engine_port(host: &str, port: u16) -> DoctorCheck {
    let base_url = format_loopback_url(host, port);
    match probe_loopback_health(host, port, Duration::from_millis(1500)) {
        Ok(true) => DoctorCheck {
            name: format!("Local Engine ({})", base_url),
            ok: true,
            status: "ok".to_string(),
            detail: format!("{}/api/health responded HTTP 200", base_url),
        },
        Ok(false) => DoctorCheck {
            name: format!("Local Engine ({})", base_url),
            ok: false,
            status: "warn".to_string(),
            detail: format!("Port {} responded but /api/health (and fallback /api/snapshot) was not HTTP 200", port),
        },
        Err(err) => DoctorCheck {
            name: format!("Local Engine ({})", base_url),
            ok: false,
            status: "warn".to_string(),
            detail: format!("Not listening on {} ({})", base_url, err),
        },
    }
}

fn check_agent_clis() -> DoctorCheck {
    let mut found: Vec<String> = Vec::new();
    let mut missing: Vec<String> = Vec::new();

    for cli in AGENT_CLIS {
        if probe_agent_cli(cli).is_ok() {
            found.push(cli.to_string());
        } else {
            missing.push(cli.to_string());
        }
    }

    if found.is_empty() {
        DoctorCheck {
            name: "Agent CLIs".to_string(),
            ok: false,
            status: "warn".to_string(),
            detail: format!("None detected (checked: {})", AGENT_CLIS.join(", ")),
        }
    } else {
        DoctorCheck {
            name: "Agent CLIs".to_string(),
            ok: true,
            status: "ok".to_string(),
            detail: format!(
                "Installed: {} | Not found: {}",
                found.join(", "),
                if missing.is_empty() {
                    "none".to_string()
                } else {
                    missing.join(", ")
                }
            ),
        }
    }
}

pub fn build_summary(checks: &[DoctorCheck]) -> (bool, String) {
    let total = checks.len();
    let passed = checks.iter().filter(|c| c.ok).count();
    let hard_failures = checks.iter().filter(|c| c.status == "error").count();
    let ok = hard_failures == 0;
    let summary = format!(
        "{}/{} checks healthy ({} critical errors)",
        passed, total, hard_failures
    );
    (ok, summary)
}

pub fn run_doctor_with_context(
    host: &str,
    port: u16,
    resource_dir: Option<&Path>,
    bundled_sidecar_bin: Option<&Path>,
) -> DoctorReport {
    let repo_root = detect_repo_root();
    let bundled_engine_root = detect_bundled_engine_root(resource_dir);
    let checks = vec![
        check_python_runtime(
            repo_root.as_deref(),
            bundled_engine_root.as_deref(),
            bundled_sidecar_bin,
        ),
        check_git(),
        check_local_engine_port(host, port),
        check_agent_clis(),
    ];
    let (ok, summary) = build_summary(&checks);
    DoctorReport {
        ok,
        summary,
        checks,
    }
}

pub fn run_doctor(host: &str, port: u16) -> DoctorReport {
    let bundled_bin = detect_bundled_sidecar_bin();
    run_doctor_with_context(host, port, None, bundled_bin.as_deref())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn agent_cli_list_covers_expected_tools() {
        assert_eq!(
            AGENT_CLIS,
            [
                "codex",
                "agy",
                "opencode",
                "kimi",
                "zcode",
                "dsh",
                "codebuddy",
                "gemini",
                "gh",
            ]
        );
    }

    #[test]
    fn summary_marks_ok_when_no_hard_errors() {
        let checks = vec![
            DoctorCheck {
                name: "Python Runtime".to_string(),
                ok: true,
                status: "ok".to_string(),
                detail: "Python 3.12".to_string(),
            },
            DoctorCheck {
                name: "Agent CLIs".to_string(),
                ok: false,
                status: "warn".to_string(),
                detail: "None detected".to_string(),
            },
        ];
        let (ok, summary) = build_summary(&checks);
        assert!(ok);
        assert!(summary.contains("1/2"));
        assert!(summary.contains("0 critical errors"));
    }

    #[test]
    fn summary_fails_when_hard_error_present() {
        let checks = vec![DoctorCheck {
            name: "Python Runtime".to_string(),
            ok: false,
            status: "error".to_string(),
            detail: "missing".to_string(),
        }];
        let (ok, summary) = build_summary(&checks);
        assert!(!ok);
        assert!(summary.contains("1 critical errors"));
    }

    #[test]
    fn ipv6_local_engine_check_formats_brackets() {
        let check = check_local_engine_port("::1", 1);
        assert!(check.name.contains("http://[::1]:1"));
    }
}
