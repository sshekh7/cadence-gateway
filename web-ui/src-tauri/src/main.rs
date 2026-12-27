//! Cadence Desktop Console — Tauri v2 native wrapper.
//!
//! * System tray: left-click / "Open Cadence Console" shows the window.
//! * Closing the window hides it to the tray; only "Quit Cadence" exits.
//! * The `cadence-gateway` FastAPI sidecar is spawned on startup only when
//!   `http://127.0.0.1:4533/health` is not already answering (dev mode with a
//!   manually started gateway is therefore respected), and is terminated
//!   cleanly on tray Quit.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::Mutex;
use std::time::Duration;

use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, TrayIconBuilder, TrayIconEvent};
use tauri::{Manager, WindowEvent};
use tauri_plugin_shell::process::CommandChild;
use tauri_plugin_shell::ShellExt;

const GATEWAY_ADDR: &str = "127.0.0.1:4533";
const GATEWAY_TOOLTIP: &str = "Cadence Gateway: Running (:4533)";

/// Holds the spawned sidecar process so tray-Quit can terminate it cleanly.
struct SidecarState(Mutex<Option<CommandChild>>);

/// True when something is already serving the gateway on :4533.
///
/// Deliberately dependency-free (plain TCP + HTTP/1.0 GET) so the check works
/// identically in dev and packaged builds without pulling in a client stack.
fn gateway_healthy() -> bool {
    let Ok(mut stream) = TcpStream::connect_timeout(
        &GATEWAY_ADDR.parse().expect("valid gateway addr"),
        Duration::from_millis(800),
    ) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(800)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(800)));
    let request = format!("GET /health HTTP/1.0\r\nHost: {GATEWAY_ADDR}\r\nConnection: close\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut buf = [0u8; 64];
    match stream.read(&mut buf) {
        Ok(0) => false,
        Ok(n) => {
            let head = String::from_utf8_lossy(&buf[..n]);
            head.starts_with("HTTP/1.0 200") || head.starts_with("HTTP/1.1 200")
        }
        Err(_) => false,
    }
}

fn show_main_window(app: &tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.set_focus();
        let _ = window.unminimize();
    }
}

fn kill_sidecar(app: &tauri::AppHandle) {
    if let Ok(mut guard) = app.state::<SidecarState>().0.lock() {
        if let Some(child) = guard.take() {
            let _ = child.kill();
        }
    }
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .manage(SidecarState(Mutex::new(None)))
        .setup(|app| {
            /* ---- system tray ---- */
            let open_item =
                MenuItem::with_id(app, "open", "Open Cadence Console", true, None::<&str>)?;
            let status_item = MenuItem::with_id(app, "status", GATEWAY_TOOLTIP, false, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", "Quit Cadence", true, None::<&str>)?;
            let separator = PredefinedMenuItem::separator(app)?;
            let menu = Menu::with_items(app, &[&open_item, &separator, &status_item, &quit_item])?;

            let tray_icon = tauri::image::Image::from_bytes(include_bytes!("../icons/icon.png"))
                .map_err(|e| format!("failed to decode tray icon: {e}"))?;

            let _tray = TrayIconBuilder::new()
                .menu(&menu)
                .tooltip(GATEWAY_TOOLTIP)
                .icon(tray_icon)
                .on_menu_event(|app_handle, event| match event.id().as_ref() {
                    "open" => show_main_window(app_handle),
                    "quit" => {
                        kill_sidecar(app_handle);
                        app_handle.exit(0);
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        ..
                    } = event
                    {
                        show_main_window(tray.app_handle());
                    }
                })
                .build(app)?;

            /* ---- gateway sidecar ---- */
            if gateway_healthy() {
                // Dev mode (or an already-running gateway): reuse it, never double-spawn.
                eprintln!("[cadence] gateway already healthy on {GATEWAY_ADDR} — reusing it");
            } else {
                match app.shell().sidecar("cadence-gateway") {
                    Ok(command) => match command.spawn() {
                        Ok((_stdout_rx, child)) => {
                            if let Ok(mut guard) = app.state::<SidecarState>().0.lock() {
                                *guard = Some(child);
                            }
                            eprintln!("[cadence] spawned cadence-gateway sidecar");
                        }
                        Err(e) => eprintln!("[cadence] sidecar spawn failed: {e}"),
                    },
                    Err(e) => eprintln!("[cadence] sidecar not found (run the PyInstaller build): {e}"),
                }
            }

            Ok(())
        })
        .on_window_event(|window, event| {
            // Close-to-tray: keep :4533 streaming when the window is dismissed.
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running the Cadence Console");
}