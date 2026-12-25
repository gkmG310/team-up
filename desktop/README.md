# Team Up Desktop (Tauri v2, Rust Thin Shell)

Lightweight native desktop wrapper for Team Up built with **Tauri v2** (Rust host, zero Electron).
It reuses the existing local Team Up Web Workbench served by the Python `teamupd` engine on `http://127.0.0.1:8766` without rewriting the Web UI or Python kernel.

## Architecture

- **Boot Page (`desktop/ui/index.html`, `desktop/ui/boot.js`)**: Zero external dependencies, strict CSP (no inline event handlers). Polls `http://127.0.0.1:8766/api/snapshot` and redirects to the local workbench once ready, or runs the Rust Doctor self-check if the engine fails to respond.
- **Sidecar Manager (`desktop/src-tauri/src/sidecar.rs`)**: Pure Rust `std::net` loopback health probe (`127.0.0.1` / `localhost` / `::1` only). Reuses an already-running `teamupd` instance or launches `python -m teamupd` (with `CREATE_NO_WINDOW` / `0x08000000` on Windows) and cleans up managed child processes on exit.
- **Doctor Self-Check (`desktop/src-tauri/src/doctor.rs`)**: Checks `python`/`python3`, `git`, local port `8766`, and installed CLI agents (`codex`, `agy`, `opencode`, `kimi`, `zcode`, `dsh`, `codebuddy`, `gemini`, `gh`).
- **Native Shell (`desktop/src-tauri/src/lib.rs`)**: Registers `tauri-plugin-single-instance`, `tauri-plugin-autostart`, system tray menu (`Open Workbench`, `Doctor Self-Check`, `Restart Engine`, `Quit`), and Tauri IPC commands (`sidecar_status`, `restart_sidecar`, `run_doctor`).

## Prerequisites

- Rust toolchain (`rustc` + `cargo`, Rust 2021 edition)
- Node.js 20+ (for `@tauri-apps/cli`)
- Python 3.11+ with `teamupd` available
- Platform WebView libraries:
  - **Windows**: WebView2 Runtime (preinstalled on Windows 10/11)
  - **macOS**: Xcode Command Line Tools
  - **Linux**: `libwebkit2gtk-4.1-dev`, `libayatana-appindicator3-dev`, `librsvg2-dev`, `patchelf`

## Local Development

```bash
cd desktop
npm install
npm run dev
```

## Cross-Platform Production Builds

```bash
cd desktop
npm install

# Build native installers for the current platform (NSIS on Windows, DMG on macOS, AppImage on Linux)
npm run build
```

Target-specific examples:

```bash
# Windows (NSIS)
npm run tauri -- build --bundles nsis

# macOS (DMG)
npm run tauri -- build --bundles dmg

# Linux (AppImage)
npm run tauri -- build --bundles appimage
```

## Rust Unit Tests

```bash
cargo test --manifest-path desktop/src-tauri/Cargo.toml
```

## Homebrew Cask (macOS)

The Homebrew Cask template lives at `packaging/homebrew/team-up.rb` and targets GitHub Releases on `gkmG310/team-up` (`v0.8.8`).
