# Team Up 启停与运维指南（Windows / macOS / Linux）

Team Up `v0.5.0` 采用单进程本机守护引擎（`teamupd`），仅监听 `127.0.0.1` 回环地址，无需管理员权限或系统服务安装。

---

## 一、Windows（PowerShell 5.1+）

### 启动守护进程

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_teamupd.ps1 -OpenBrowser
```

常用参数：

- `-DataDir <PATH>`：数据与日志目录（默认 `D:\Teamup\data` 若存在，否则 `%USERPROFILE%\.teamup\data`；也可用 `TEAMUP_DATA_ROOT` 指定）
- `-Port <1..65535>`：监听端口（默认 `8766`）
- `-PythonExe <PATH>`：显式指定 Python 3.11+ 可执行路径
- `-OpenBrowser`：就绪后自动打开 `http://127.0.0.1:<Port>`
- `-InstallStartup` / `-RemoveStartup`：写入或移除当前用户登录自启项（`HKCU\...\Run`）

### 停止守护进程

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\stop_teamupd.ps1 -Port 8766
```

---

## 二、macOS / Linux（Bash）

### 启动守护进程

```bash
chmod +x ./scripts/start_teamupd.sh ./scripts/stop_teamupd.sh
./scripts/start_teamupd.sh --open-browser
```

常用参数：

- `--data-dir <PATH>`：数据与日志目录（默认 `${TEAMUP_DATA_ROOT:-~/.teamup/data}`）
- `--port <1..65535>`：监听端口（默认 `8766`）
- `--python <BIN>`：显式指定 Python 3.11+ 解释器
- `--open-browser`：启动后通过 `open`（macOS）或 `xdg-open`（Linux）打开工作台

### 停止守护进程

```bash
./scripts/stop_teamupd.sh --port 8766
```

停止脚本会按 PID 文件或监听端口校验 `-m teamupd` 进程身份与规范化 `--data-dir`，依次发送 `SIGTERM` → 等待最多 8 秒 → 必要时 `SIGKILL`，不会误杀其他数据目录或无关进程；若端口仍开放但无法核验目标进程，会保留 PID 文件并以非零状态退出。

---

## 三、CLI 会话目录与健康核验

启动成功后，守护进程会自动原子发布 CLI 入口与 `cli-session.json`（先写入口再写会话文件）：

| 平台 | 会话目录 | CLI 入口 | 单实例锁 |
| --- | --- | --- | --- |
| Windows | `%LOCALAPPDATA%\TeamUp` | `teamup.cmd` | Win32 Named Mutex |
| macOS | `~/Library/Application Support/TeamUp` | `teamup` (`0700`) | `fcntl.flock` (`teamupd.lock`) |
| Linux | `${XDG_STATE_HOME:-~/.local/state}/teamup` | `teamup` (`0700`) | `fcntl.flock` (`teamupd.lock`) |

快速自检：

```bash
curl -s http://127.0.0.1:8766/api/ops/status
curl -s http://127.0.0.1:8766/api/hosts
```

日志位于 `<DataDir>/logs/teamupd.stdout.log` 与 `<DataDir>/logs/teamupd.stderr.log`。
