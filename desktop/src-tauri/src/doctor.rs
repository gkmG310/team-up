use crate::sidecar::probe_loopback_health;
use serde::{Deserialize, Serialize};
use std::process::{Command, Stdio};
use std::time::Duration;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

pub const CREATE_NO_WINDOW: u32 = 0x08000000;
pub const AGENT_CLIS: [&str; 6] = ["codex", "agy", "claude", "kimi", "opencode", "gh"];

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

fn run_hidden_command(program: &str, args: &[&str]) -> Result<String, String> {
    let mut cmd = Command::new(program);
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let output = cmd.output().map_err(|e| e.to_string())?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    let combined = if !stdout.is_empty() { stdout } else { stderr };
    let first_line = combined.lines().next().unwrap_or("").trim().to_string();

    if output.status.success() {
        Ok(if first_line.is_empty() {
            "available".to_string()
        } else {
            first_line
        })
    } else {
        Err(if first_line.is_empty() {
            format!("exited with {}", output.status)
        } else {
            first_line
        })
    }
}

fn check_python() -> DoctorCheck {
    for candidate in ["python", "python3"] {
        if let Ok(version) = run_hidden_command(candidate, &["--version"]) {
            return DoctorCheck {
                name: "Python Runtime".to_string(),
                ok: true,
                status: "ok".to_string(),
                detail: format!("{} ({})", candidate, version),
            };
        }
    }

    DoctorCheck {
        name: "Python Runtime".to_string(),
        ok: false,
        status: "error".to_string(),
        detail: "Neither `python` nor `python3` was found in PATH.".to_string(),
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
    match probe_loopback_health(host, port, Duration::from_millis(500)) {
        Ok(true) => DoctorCheck {
            name: format!("Local Engine ({}:{})", host, port),
            ok: true,
            status: "ok".to_string(),
            detail: format!("http://{}:{}/api/snapshot responded HTTP 200", host, port),
        },
        Ok(false) => DoctorCheck {
            name: format!("Local Engine ({}:{})", host, port),
            ok: false,
            status: "warn".to_string(),
            detail: format!("Port {} responded but /api/snapshot was not HTTP 200", port),
        },
        Err(err) => DoctorCheck {
            name: format!("Local Engine ({}:{})", host, port),
            ok: false,
            status: "warn".to_string(),
            detail: format!("Not listening on {}:{} ({})", host, port, err),
        },
    }
}

fn check_agent_clis() -> DoctorCheck {
    let mut found: Vec<String> = Vec::new();
    let mut missing: Vec<String> = Vec::new();

    for cli in AGENT_CLIS {
        if run_hidden_command(cli, &["--version"]).is_ok() {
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

pub fn run_doctor(host: &str, port: u16) -> DoctorReport {
    let checks = vec![
        check_python(),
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn agent_cli_list_covers_expected_tools() {
        assert_eq!(
            AGENT_CLIS,
            ["codex", "agy", "claude", "kimi", "opencode", "gh"]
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
}
