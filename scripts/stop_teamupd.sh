#!/usr/bin/env bash
# Stop Team Up local-first daemon (teamupd) cleanly on macOS / Linux.
set -euo pipefail

DEFAULT_DATA_DIR="${TEAMUP_DATA_ROOT:-${HOME}/.teamup/data}"
DATA_DIR="${DEFAULT_DATA_DIR}"
DATA_DIR_EXPLICIT="0"
PORT="8766"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --data-dir)
      [[ $# -ge 2 ]] || { echo "Missing value for --data-dir" >&2; exit 2; }
      DATA_DIR="$2"
      DATA_DIR_EXPLICIT="1"
      shift 2
      ;;
    --port)
      [[ $# -ge 2 ]] || { echo "Missing value for --port" >&2; exit 2; }
      PORT="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $(basename "$0") [--data-dir PATH] [--port PORT]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if ! [[ "${PORT}" =~ ^[1-9][0-9]*$ ]] || (( 10#${PORT} < 1 || 10#${PORT} > 65535 )); then
  echo "Invalid --port: ${PORT}" >&2
  exit 2
fi
PORT="$((10#${PORT}))"

PYTHON_EXE=""
for cand_name in python3 python; do
  if cand_path="$(command -v "${cand_name}" 2>/dev/null)" && "${cand_path}" -B -c "import sys" >/dev/null 2>&1; then
    PYTHON_EXE="${cand_path}"
    break
  fi
done

canonicalize_dir() {
  local raw="$1"
  if [[ -n "${PYTHON_EXE}" ]]; then
    "${PYTHON_EXE}" -B -c "import os, sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))" "${raw}" 2>/dev/null && return 0
  fi
  if [[ -d "${raw}" ]]; then
    (cd -P "${raw}" && pwd) 2>/dev/null && return 0
  fi
  printf '%s\n' "${raw%/}"
}

DATA_DIR_CANON="$(canonicalize_dir "${DATA_DIR}")"
DEFAULT_DATA_DIR_CANON="$(canonicalize_dir "${DEFAULT_DATA_DIR}")"

PID_FILE="${DATA_DIR_CANON}/teamupd-${PORT}.pid"
TARGET_PID=""

get_cmdline() {
  local pid="$1"
  if [[ -r "/proc/${pid}/cmdline" ]]; then
    if [[ -n "${PYTHON_EXE}" ]]; then
      "${PYTHON_EXE}" -B -c "
import shlex, sys
try:
    raw = open(sys.argv[1], 'rb').read().rstrip(b'\x00')
    parts = [p.decode('utf-8', 'surrogateescape') for p in raw.split(b'\x00') if p]
    print('NULARGV:' + ' '.join(shlex.quote(p) for p in parts))
except OSError:
    pass
" "/proc/${pid}/cmdline" 2>/dev/null && return 0
    fi
    tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null || true
    return 0
  fi
  ps -ww -p "${pid}" -o args= 2>/dev/null || true
}

is_matching_teamupd_pid() {
  local pid="$1"
  [[ "${pid}" =~ ^[1-9][0-9]*$ ]] || return 1
  kill -0 "${pid}" 2>/dev/null || return 1
  local cmdline
  cmdline="$(get_cmdline "${pid}")"
  if [[ -n "${PYTHON_EXE}" ]]; then
    "${PYTHON_EXE}" -B - "${cmdline}" "${PORT}" "${DATA_DIR_CANON}" "${DEFAULT_DATA_DIR_CANON}" "${DATA_DIR_EXPLICIT}" "${pid}" 2>/dev/null <<'PYEOF'
import json, os, re, shlex, sys

cmdline, exp_port, exp_dd, def_dd, dd_explicit, cand_pid = sys.argv[1:7]
interp_re = re.compile(r"(?:^|[-_])(python|pypy)([0-9]+(\.[0-9]+)*)?(t|-dbg|\.exe)?$")

def _parse_shlex_argv(raw: str):
    try:
        tokens = shlex.split(raw)
    except ValueError:
        return None
    if not tokens:
        return None
    mod_idx = None
    rest_start = 0
    for i in range(1, len(tokens)):
        if tokens[i] == "-m" and i + 1 < len(tokens) and tokens[i + 1] == "teamupd":
            mod_idx = i
            rest_start = i + 2
            break
        if tokens[i] == "-mteamupd":
            mod_idx = i
            rest_start = i + 1
            break
    if mod_idx is None:
        return None
    pre = tokens[:mod_idx]
    while len(pre) > 1 and re.fullmatch(r"-[BuEsSOIqd]+", pre[-1]):
        pre.pop()
    if len(pre) != 1:
        return None
    exe_part = pre[0]
    rest_tokens = tokens[rest_start:]
    cmd_port = None
    cmd_dd = None
    j = 0
    while j < len(rest_tokens):
        t = rest_tokens[j]
        if t == "--port" and j + 1 < len(rest_tokens):
            cmd_port = rest_tokens[j + 1]
            j += 2
            continue
        if t.startswith("--port="):
            cmd_port = t.split("=", 1)[1]
            j += 1
            continue
        if t == "--data-dir" and j + 1 < len(rest_tokens):
            if j + 2 < len(rest_tokens) and not rest_tokens[j + 2].startswith("--"):
                return None
            cmd_dd = rest_tokens[j + 1]
            j += 2
            continue
        if t.startswith("--data-dir="):
            if j + 1 < len(rest_tokens) and not rest_tokens[j + 1].startswith("--"):
                return None
            cmd_dd = t.split("=", 1)[1]
            j += 1
            continue
        j += 1
    return exe_part, cmd_port, cmd_dd

def _extract_exe_and_args(raw: str):
    if raw.startswith("NULARGV:"):
        res = _parse_shlex_argv(raw[8:])
        return res if res is not None else (None, None, None)

    m_mod = re.search(r"(?:^|\s)(?:-m\s+teamupd|-mteamupd)(?=\s|$)", raw)
    if not m_mod:
        return None, None, None
    prefix = raw[:m_mod.start()].strip()
    rest = raw[m_mod.end():].strip()
    if not prefix:
        return None, None, None
    exe_part = re.sub(r"(?:\s+-[BuEsSOIqd]+)+\s*$", "", prefix).strip()
    if len(exe_part) >= 2 and exe_part[0] == exe_part[-1] and exe_part[0] in ('"', "'"):
        exe_part = exe_part[1:-1]
    elif re.search(r"\s-[A-Za-z]", exe_part):
        return None, None, None

    cmd_port = None
    m_port = re.search(r"(?:^|\s)--port(?:=|\s+)([0-9]+)(?=\s|$)", rest)
    if m_port:
        cmd_port = m_port.group(1)

    cmd_dd = None
    m_dd = re.search(
        r"(?:^|\s)--data-dir(?:=|\s+)(.+?)(?=\s+--(?:port|host|runtime-mode|skip-mutex|skip-session-publish)(?:=|\s|$)|\s*$)",
        rest,
    )
    if m_dd:
        cmd_dd = m_dd.group(1).strip()
    return exe_part, cmd_port, cmd_dd

exe_part, cmd_port, cmd_dd = _extract_exe_and_args(cmdline)
if not exe_part:
    sys.exit(1)
base = os.path.basename(exe_part).lower()
if not interp_re.search(base):
    sys.exit(1)
if cmd_port is not None and (str(cmd_port).lstrip("0") or "0") != str(exp_port):
    sys.exit(1)
exp_canon = os.path.realpath(os.path.expanduser(exp_dd))
if cmd_dd is not None:
    if os.path.realpath(os.path.expanduser(cmd_dd)) != exp_canon:
        sys.exit(1)
elif dd_explicit == "1" and os.path.realpath(os.path.expanduser(def_dd)) != exp_canon:
    sys.exit(1)

# Cross-check authoritative cli-session.json when it belongs to this (pid, port)
sess_env = os.environ.get("TEAMUP_SESSION_DIR", "").strip()
sess_dir = None
if sess_env and os.path.isabs(os.path.expanduser(sess_env)):
    sess_dir = os.path.expanduser(sess_env)
elif sys.platform == "darwin":
    sess_dir = os.path.expanduser("~/Library/Application Support/TeamUp")
else:
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg and os.path.isabs(os.path.expanduser(xdg)):
        sess_dir = os.path.join(os.path.expanduser(xdg), "teamup")
    else:
        sess_dir = os.path.expanduser("~/.local/state/teamup")
if sess_dir:
    sf = os.path.join(sess_dir, "cli-session.json")
    try:
        data = json.loads(open(sf, "r", encoding="utf-8").read())
        if (
            isinstance(data, dict)
            and str(data.get("pid", "")) == str(cand_pid)
            and str(data.get("port", "")) == str(exp_port)
            and data.get("dataDir")
        ):
            if os.path.realpath(os.path.expanduser(str(data["dataDir"]))) != exp_canon:
                sys.exit(1)
    except OSError:
        pass
    except ValueError:
        pass
sys.exit(0)
PYEOF
    return $?
  fi
  # Pure-bash fallback if python is unavailable on PATH (preserve spaces up to next known option).
  [[ "${cmdline}" =~ (.*)[[:space:]]-m[[:space:]]+teamupd([[:space:]](.*)|$) ]] || return 1
  local prefix="${BASH_REMATCH[1]}"
  local rest="${BASH_REMATCH[3]}"
  prefix="${prefix%% -*}"
  prefix="${prefix%\"}"; prefix="${prefix#\"}"
  prefix="${prefix%\'}"; prefix="${prefix#\'}"
  local base="${prefix##*/}"
  local base_lc
  base_lc="$(printf '%s' "${base}" | tr '[:upper:]' '[:lower:]')"
  [[ "${base_lc}" =~ (^|[-_])(python|pypy)([0-9]+(\.[0-9]+)*)?(t|-dbg|\.exe)?$ ]] || return 1
  if [[ "${rest}" =~ --port[[:space:]=]+([0-9]+) ]]; then
    [[ "${BASH_REMATCH[1]}" == "${PORT}" ]] || return 1
  fi
  if [[ "${rest}" =~ --data-dir[[:space:]=]+(.+) ]]; then
    local dd_tail="${BASH_REMATCH[1]}"
    dd_tail="${dd_tail%% --port*}"
    dd_tail="${dd_tail%% --host*}"
    dd_tail="${dd_tail%% --runtime-mode*}"
    dd_tail="${dd_tail%% --skip-*}"
    dd_tail="${dd_tail%\"}"; dd_tail="${dd_tail#\"}"
    dd_tail="${dd_tail%\'}"; dd_tail="${dd_tail#\'}"
    local cmd_dd_canon
    cmd_dd_canon="$(canonicalize_dir "${dd_tail}")"
    [[ "${cmd_dd_canon}" == "${DATA_DIR_CANON}" ]] || return 1
  elif [[ "${DATA_DIR_EXPLICIT}" == "1" && "${DEFAULT_DATA_DIR_CANON}" != "${DATA_DIR_CANON}" ]]; then
    return 1
  fi
  return 0
}

find_port_listeners() {
  local pids=""
  if command -v lsof >/dev/null 2>&1; then
    pids="$(lsof -nP -tiTCP@127.0.0.1:"${PORT}" -sTCP:LISTEN 2>/dev/null || true)"
  fi
  if [[ -z "${pids}" ]] && command -v ss >/dev/null 2>&1; then
    pids="$(ss -ltnp "sport = :${PORT}" 2>/dev/null | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' || true)"
  fi
  echo "${pids}"
}

port_is_open() {
  if [[ -n "${PYTHON_EXE}" ]]; then
    "${PYTHON_EXE}" -B -c "import socket, sys; s = socket.create_connection(('127.0.0.1', int(sys.argv[1])), 0.2); s.close()" "${PORT}" 2>/dev/null
    return $?
  fi
  if (exec 3<>"/dev/tcp/127.0.0.1/${PORT}") 2>/dev/null; then
    exec 3>&- 3<&-
    return 0
  fi
  [[ -n "$(find_port_listeners)" ]]
}

if [[ -f "${PID_FILE}" && ! -L "${PID_FILE}" ]]; then
  CAND="$(tr -d '[:space:]' < "${PID_FILE}" 2>/dev/null || true)"
  if is_matching_teamupd_pid "${CAND}"; then
    TARGET_PID="${CAND}"
  fi
fi

if [[ -z "${TARGET_PID}" ]]; then
  for p in $(find_port_listeners); do
    if is_matching_teamupd_pid "${p}"; then
      TARGET_PID="${p}"
      break
    fi
  done
fi

if [[ -z "${TARGET_PID}" ]]; then
  if port_is_open; then
    echo "Port 127.0.0.1:${PORT} is still open, but no matching teamupd process for data=${DATA_DIR_CANON} could be verified; PID file preserved." >&2
    exit 1
  fi
  echo "No teamupd listener found on 127.0.0.1:${PORT}"
  if [[ -f "${PID_FILE}" && ! -L "${PID_FILE}" ]]; then
    rm -f "${PID_FILE}"
  fi
  exit 0
fi

# Give teamupd >=8s graceful drain time (httpd poll 0.5s + scheduler.stop 5.0s + margin).
kill -TERM "${TARGET_PID}" 2>/dev/null || true
for _ in $(seq 1 32); do
  if ! kill -0 "${TARGET_PID}" 2>/dev/null; then
    break
  fi
  sleep 0.25
done

if kill -0 "${TARGET_PID}" 2>/dev/null; then
  kill -KILL "${TARGET_PID}" 2>/dev/null || true
  for _ in $(seq 1 8); do
    if ! kill -0 "${TARGET_PID}" 2>/dev/null; then
      break
    fi
    sleep 0.25
  done
fi

if kill -0 "${TARGET_PID}" 2>/dev/null; then
  echo "Failed to stop teamupd (PID ${TARGET_PID}); process is still alive." >&2
  exit 1
fi

RELEASED="0"
for _ in $(seq 1 20); do
  if ! port_is_open; then
    RELEASED="1"
    break
  fi
  sleep 0.25
done

if [[ "${RELEASED}" != "1" ]]; then
  echo "Port 127.0.0.1:${PORT} was not released within 5 seconds after stopping PID ${TARGET_PID}." >&2
  exit 1
fi

if [[ -f "${PID_FILE}" && ! -L "${PID_FILE}" ]]; then
  rm -f "${PID_FILE}"
fi
echo "Stopped teamupd (PID ${TARGET_PID})"
