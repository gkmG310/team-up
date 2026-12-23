pub mod doctor;
pub mod sidecar;

use doctor::DoctorReport;
use sidecar::{SidecarConfig, SidecarManager, SidecarStatus};
use std::sync::Mutex;
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent};
use tauri_plugin_autostart::MacosLauncher;

const TRAY_OPEN_ID: &str = "open_workbench";
const TRAY_DOCTOR_ID: &str = "doctor_self_check";
const TRAY_RESTART_ID: &str = "restart_engine";
const TRAY_QUIT_ID: &str = "quit_app";

struct AppState {
    sidecar: Mutex<SidecarManager>,
}

fn focus_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

#[tauri::command]
fn sidecar_status(state: tauri::State<'_, AppState>) -> SidecarStatus {
    match state.sidecar.lock() {
        Ok(mut mgr) => mgr.status(),
        Err(_) => SidecarStatus {
            running: false,
            managed_pid: None,
            url: SidecarConfig::default().base_url(),
            healthy: false,
            last_error: Some("sidecar state lock poisoned".to_string()),
        },
    }
}

#[tauri::command]
fn restart_sidecar(state: tauri::State<'_, AppState>) -> SidecarStatus {
    match state.sidecar.lock() {
        Ok(mut mgr) => mgr.restart(),
        Err(_) => SidecarStatus {
            running: false,
            managed_pid: None,
            url: SidecarConfig::default().base_url(),
            healthy: false,
            last_error: Some("sidecar state lock poisoned".to_string()),
        },
    }
}

#[tauri::command]
fn run_doctor(state: tauri::State<'_, AppState>) -> DoctorReport {
    let (host, port) = match state.sidecar.lock() {
        Ok(mgr) => (mgr.config().host.clone(), mgr.config().port),
        Err(_) => (
            sidecar::DEFAULT_HOST.to_string(),
            sidecar::DEFAULT_PORT,
        ),
    };
    doctor::run_doctor(&host, port)
}

fn setup_tray(app: &tauri::App) -> tauri::Result<()> {
    let open_item = MenuItem::with_id(app, TRAY_OPEN_ID, "Open Workbench", true, None::<&str>)?;
    let doctor_item =
        MenuItem::with_id(app, TRAY_DOCTOR_ID, "Doctor Self-Check", true, None::<&str>)?;
    let restart_item =
        MenuItem::with_id(app, TRAY_RESTART_ID, "Restart Engine", true, None::<&str>)?;
    let quit_item = MenuItem::with_id(app, TRAY_QUIT_ID, "Quit", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[&open_item, &doctor_item, &restart_item, &quit_item],
    )?;

    let mut builder = TrayIconBuilder::with_id("team-up-tray")
        .menu(&menu)
        .tooltip("Team Up")
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            TRAY_OPEN_ID => {
                focus_main_window(app);
            }
            TRAY_DOCTOR_ID => {
                focus_main_window(app);
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.eval("window.location.hash = '#doctor';");
                }
            }
            TRAY_RESTART_ID => {
                if let Some(state) = app.try_state::<AppState>() {
                    if let Ok(mut mgr) = state.sidecar.lock() {
                        let _ = mgr.restart();
                    }
                }
                focus_main_window(app);
            }
            TRAY_QUIT_ID => {
                if let Some(state) = app.try_state::<AppState>() {
                    if let Ok(mut mgr) = state.sidecar.lock() {
                        mgr.shutdown();
                    }
                }
                app.exit(0);
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                focus_main_window(tray.app_handle());
            }
        });

    if let Some(icon) = app.default_window_icon().cloned() {
        builder = builder.icon(icon);
    }

    let _tray = builder.build(app)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let manager = SidecarManager::new(SidecarConfig::default());

    let app = tauri::Builder::default()
        .manage(AppState {
            sidecar: Mutex::new(manager),
        })
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            focus_main_window(app);
        }))
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec![]),
        ))
        .invoke_handler(tauri::generate_handler![
            sidecar_status,
            restart_sidecar,
            run_doctor
        ])
        .setup(|app| {
            if let Some(state) = app.try_state::<AppState>() {
                if let Ok(mut mgr) = state.sidecar.lock() {
                    let _ = mgr.ensure_running();
                }
            }
            setup_tray(app)?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Team Up desktop application");

    app.run(|app_handle, event| {
        if matches!(event, RunEvent::ExitRequested { .. } | RunEvent::Exit) {
            if let Some(state) = app_handle.try_state::<AppState>() {
                if let Ok(mut mgr) = state.sidecar.lock() {
                    mgr.shutdown();
                }
            }
        }
    });
}
