pub mod doctor;
pub mod integrity;
pub mod sidecar;

use doctor::DoctorReport;
use sidecar::{SidecarConfig, SidecarManager, SidecarStatus};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder};
use tauri_plugin_autostart::MacosLauncher;

const TRAY_OPEN_ID: &str = "open_workbench";
const TRAY_DOCTOR_ID: &str = "doctor_self_check";
const TRAY_RESTART_ID: &str = "restart_engine";
const TRAY_QUIT_ID: &str = "quit_app";
const DOCTOR_WINDOW_LABEL: &str = "doctor";

struct AppState {
    sidecar: Arc<Mutex<SidecarManager>>,
    cancel_boot: Arc<AtomicBool>,
}

fn focus_window(app: &AppHandle, label: &str) {
    if let Some(window) = app.get_webview_window(label) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn focus_main_window(app: &AppHandle) {
    focus_window(app, "main");
}

fn open_doctor_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(DOCTOR_WINDOW_LABEL) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
        let _ = window.eval("window.location.hash = '#doctor';");
        return;
    }

    let builder = WebviewWindowBuilder::new(
        app,
        DOCTOR_WINDOW_LABEL,
        WebviewUrl::App("index.html#doctor".into()),
    )
    .title("Team Up — Doctor Self-Check")
    .inner_size(640.0, 560.0)
    .min_inner_size(480.0, 420.0)
    .resizable(true)
    .center();

    if builder.build().is_err() {
        focus_main_window(app);
    }
}

#[tauri::command]
async fn sidecar_status(state: tauri::State<'_, AppState>) -> Result<SidecarStatus, String> {
    let sidecar = Arc::clone(&state.sidecar);
    tauri::async_runtime::spawn_blocking(move || match sidecar.lock() {
        Ok(mut mgr) => mgr.status(),
        Err(_) => SidecarStatus {
            running: false,
            managed_pid: None,
            url: SidecarConfig::default().base_url(),
            healthy: false,
            last_error: Some("sidecar state lock poisoned".to_string()),
            engine_mode: None,
        },
    })
    .await
    .map_err(|e| format!("sidecar_status task failed: {}", e))
}

#[tauri::command]
async fn restart_sidecar(state: tauri::State<'_, AppState>) -> Result<SidecarStatus, String> {
    let sidecar = Arc::clone(&state.sidecar);
    tauri::async_runtime::spawn_blocking(move || match sidecar.lock() {
        Ok(mut mgr) => mgr.restart(),
        Err(_) => SidecarStatus {
            running: false,
            managed_pid: None,
            url: SidecarConfig::default().base_url(),
            healthy: false,
            last_error: Some("sidecar state lock poisoned".to_string()),
            engine_mode: None,
        },
    })
    .await
    .map_err(|e| format!("restart_sidecar task failed: {}", e))
}

#[tauri::command]
async fn run_doctor(state: tauri::State<'_, AppState>) -> Result<DoctorReport, String> {
    let sidecar = Arc::clone(&state.sidecar);
    tauri::async_runtime::spawn_blocking(move || {
        let (host, port, resource_dir, bundled_sidecar_bin) = match sidecar.lock() {
            Ok(mgr) => (
                mgr.config().host.clone(),
                mgr.config().port,
                mgr.config().resource_dir.clone(),
                mgr.config().bundled_sidecar_bin.clone(),
            ),
            Err(_) => (
                sidecar::DEFAULT_HOST.to_string(),
                sidecar::DEFAULT_PORT,
                None,
                None,
            ),
        };
        doctor::run_doctor_with_context(
            &host,
            port,
            resource_dir.as_deref(),
            bundled_sidecar_bin.as_deref(),
        )
    })
    .await
    .map_err(|e| format!("run_doctor task failed: {}", e))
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
                open_doctor_window(app);
            }
            TRAY_RESTART_ID => {
                if let Some(state) = app.try_state::<AppState>() {
                    let sidecar = Arc::clone(&state.sidecar);
                    let app_handle = app.clone();
                    tauri::async_runtime::spawn_blocking(move || {
                        let status = match sidecar.lock() {
                            Ok(mut mgr) => Some(mgr.restart()),
                            Err(_) => None,
                        };
                        focus_main_window(&app_handle);
                        if let Some(window) = app_handle.get_webview_window("main") {
                            if let Some(st) = status {
                                if st.healthy {
                                    let _ = window.eval(&format!(
                                        "window.location.replace({:?});",
                                        st.url
                                    ));
                                    return;
                                }
                            }
                            let _ = window.eval("window.location.reload();");
                        }
                    });
                }
            }
            TRAY_QUIT_ID => {
                if let Some(state) = app.try_state::<AppState>() {
                    state.cancel_boot.store(true, Ordering::SeqCst);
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
    let cancel_boot = manager.cancel_token();

    let app = tauri::Builder::default()
        .manage(AppState {
            sidecar: Arc::new(Mutex::new(manager)),
            cancel_boot,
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
                let resource_dir = app.path().resource_dir().ok();
                if let Ok(mut mgr) = state.sidecar.lock() {
                    mgr.set_resource_dir(resource_dir);
                }
                let sidecar = Arc::clone(&state.sidecar);
                tauri::async_runtime::spawn_blocking(move || {
                    if let Ok(mut mgr) = sidecar.lock() {
                        let _ = mgr.ensure_running();
                    }
                });
            }
            setup_tray(app)?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Team Up desktop application");

    app.run(|app_handle, event| {
        if matches!(event, RunEvent::ExitRequested { .. } | RunEvent::Exit) {
            if let Some(state) = app_handle.try_state::<AppState>() {
                state.cancel_boot.store(true, Ordering::SeqCst);
                if let Ok(mut mgr) = state.sidecar.lock() {
                    mgr.shutdown();
                }
            }
        }
    });
}
