#!/usr/bin/env bash
# Start Team Up local-first daemon (teamupd) on macOS / Linux.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

DEFAULT_DATA_DIR="${TEAMUP_DATA_ROOT:-${HOME}/.teamup/data}"
DATA_DIR="${DEFAULT_DATA_DIR}"
DATA_DIR_EXPLICIT="0"
PORT="8766"
PYTHON_EXE=""
OPEN_BROWSER="0"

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
    --python)
      [[ $# -ge 2 ]] || { echo "Missing value for --python" >&2; exit 2; }
      PYTHON_EXE="$2"
      shift 2
      ;;
    --open-browser)
      OPEN_BROWSER="1"
      shift
      ;;
    -h|--help)
      echo "Usage: $(basename "$0") [--data-dir PATH] [--port PORT] [--python BIN] [--open-browser]"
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

if [[ -z "${PYTHON_EXE}" ]]; then
  for cand_name in python3 python; do
    if cand_path="$(command -v "${cand_name}" 2>/dev/null)" && "${cand_path}" -B -c "import sys" >/dev/null 2>&1; then
      PYTHON_EXE="${cand_path}"
      break
    fi
  done
  if [[ -z "${PYTHON_EXE}" ]]; then
    echo "python3 not found on PATH." >&2
    exit 1
  fi
fi

# Validate interpreter upfront so start and stop enforce identical supported interpreter rules.
if [[ ! -x "${PYTHON_EXE}" ]]; then
  if resolved_py="$(command -v "${PYTHON_EXE}" 2>/dev/null)"; then
    PYTHON_EXE="${resolved_py}"
  else
    echo "Python interpreter not executable: ${PYTHON_EXE}" >&2
    exit 2
  fi
fi
PY_BASE_LC="$(printf '%s' "${PYTHON_EXE##*/}" | tr '[:upper:]' '[:lower:]')"
if ! [[ "${PY_BASE_LC}" =~ (^|[-_])(python|pypy)([0-9]+(\.[0-9]+)*)?(t|-dbg|\.exe)?$ ]]; then
  echo "Unsupported --python interpreter name (must end with python* or pypy*): ${PYTHON_EXE}" >&2
  exit 2
fi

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

mkdir -p "${DATA_DIR_CANON}/logs"
PID_FILE="${DATA_DIR_CANON}/teamupd-${PORT}.pid"
LOCK_DIR="${DATA_DIR_CANON}/.start-teamupd-${PORT}.lock"
OUT_LOG="${DATA_DIR_CANON}/logs/teamupd.stdout.log"
ERR_LOG="${DATA_DIR_CANON}/logs/teamupd.stderr.log"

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

cmdline_check() {
  local cmdline="$1"
  local check_scope="$2"  # "any" or "match"
  local candidate_pid="${3:-}"
  "${PYTHON_EXE}" -B - "${cmdline}" "${check_scope}" "${PORT}" "${DATA_DIR_CANON}" "${DEFAULT_DATA_DIR_CANON}" "${DATA_DIR_EXPLICIT}" "${candidate_pid}" 2>/dev/null <<'PYEOF'
import os, re, shlex, sys

cmdline, scope, exp_port, exp_dd, def_dd, dd_explicit, cand_pid = sys.argv[1:8]
known_flags = ("--port", "--host", "--runtime-mode", "--skip-mutex", "--skip-session-publish")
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
    # 1) Explicit Linux /proc NUL-delimited argv (lossless shlex.join)
    if raw.startswith("NULARGV:"):
        res = _parse_shlex_argv(raw[8:])
        return res if res is not None else (None, None, None)

    # 2) Flattened macOS/BSD `ps` text: DO NOT run shlex.split over literal quotes like
    #    /Users/me/John's/Team's or /Users/me/Team" A"/Reports!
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
if scope == "any":
    sys.exit(0)
if cmd_port is not None and (str(cmd_port).lstrip("0") or "0") != str(exp_port):
    sys.exit(1)
exp_canon = os.path.realpath(os.path.expanduser(exp_dd))
if cmd_dd is not None:
    if os.path.realpath(os.path.expanduser(cmd_dd)) != exp_canon:
        sys.exit(1)
elif dd_explicit == "1" and os.path.realpath(os.path.expanduser(def_dd)) != exp_canon:
    sys.exit(1)
sys.exit(0)
PYEOF
}

is_any_teamupd_pid() {
  local pid="$1"
  [[ "${pid}" =~ ^[1-9][0-9]*$ ]] || return 1
  kill -0 "${pid}" 2>/dev/null || return 1
  local cmdline
  cmdline="$(get_cmdline "${pid}")"
  cmdline_check "${cmdline}" "any" "${pid}"
}

is_teamupd_pid() {
  local pid="$1"
  [[ "${pid}" =~ ^[1-9][0-9]*$ ]] || return 1
  kill -0 "${pid}" 2>/dev/null || return 1
  local cmdline
  cmdline="$(get_cmdline "${pid}")"
  cmdline_check "${cmdline}" "match" "${pid}"
}

find_port_listener_pid() {
  local p=""
  if command -v lsof >/dev/null 2>&1; then
    p="$(lsof -nP -tiTCP@127.0.0.1:"${PORT}" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
  fi
  if [[ -z "${p}" ]] && command -v ss >/dev/null 2>&1; then
    p="$(ss -ltnp "sport = :${PORT}" 2>/dev/null | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' | head -n 1 || true)"
  fi
  if [[ "${p}" =~ ^[1-9][0-9]*$ ]]; then
    echo "${p}"
  fi
}

port_is_open() {
  "${PYTHON_EXE}" -B -c "import socket, sys; s = socket.create_connection(('127.0.0.1', int(sys.argv[1])), 0.2); s.close()" "${PORT}" 2>/dev/null
}

probe_ready() {
  local owner_pid="$1"
  "${PYTHON_EXE}" -B -c "
import importlib.util, sys
spec = importlib.util.spec_from_file_location('tu_cli', sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(mod.probe_cli_ready(int(sys.argv[2]), int(sys.argv[3]), 1.0, expected_data_dir=sys.argv[4]))
" "${SCRIPT_DIR}/teamup_cli.py" "${owner_pid}" "${PORT}" "${DATA_DIR_CANON}" 2>/dev/null || echo "not_ready"
}

open_url() {
  local url="http://127.0.0.1:${PORT}"
  if [[ "${OPEN_BROWSER}" != "1" ]]; then
    return 0
  fi
  if command -v open >/dev/null 2>&1; then
    open "${url}" >/dev/null 2>&1 || true
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "${url}" >/dev/null 2>&1 || true
  fi
}

write_pid_atomic() {
  local pid="$1"
  if [[ -L "${PID_FILE}" ]]; then
    echo "Refusing to overwrite symlink PID file: ${PID_FILE}" >&2
    return 1
  fi
  local tmp="${DATA_DIR_CANON}/.teamupd-${PORT}.$$.pid.tmp"
  printf '%s\n' "${pid}" > "${tmp}"
  mv -f "${tmp}" "${PID_FILE}"
}

cleanup_owned_pid_file() {
  local owned_pid="$1"
  if [[ -f "${PID_FILE}" && ! -L "${PID_FILE}" ]]; then
    local cur
    cur="$(tr -d '[:space:]' < "${PID_FILE}" 2>/dev/null || true)"
    if [[ "${cur}" == "${owned_pid}" ]]; then
      rm -f "${PID_FILE}"
    fi
  fi
}

is_stale_empty_lock() {
  local lock_dir="$1"
  [[ -d "${lock_dir}" && ! -L "${lock_dir}" ]] || return 1
  "${PYTHON_EXE}" -B -c "
import os, sys, time
lock_dir = sys.argv[1]
pid_path = os.path.join(lock_dir, 'pid')
if os.path.exists(pid_path):
    try:
        if open(pid_path, 'r', encoding='ascii', errors='ignore').read().strip():
            sys.exit(1)
    except OSError:
        pass
try:
    age = time.time() - os.path.getmtime(lock_dir)
except OSError:
    sys.exit(1)
sys.exit(0 if age >= 2.0 else 1)
" "${lock_dir}" 2>/dev/null
}

# Serialize concurrent start invocations using an atomic lock directory (stale + empty-lock safe).
LOCK_ACQUIRED="0"
cleanup_lock() {
  if [[ "${LOCK_ACQUIRED}" == "1" ]]; then
    rm -rf "${LOCK_DIR}" 2>/dev/null || true
  fi
}
trap cleanup_lock EXIT

if [[ -L "${LOCK_DIR}" ]]; then
  echo "Refusing to use symlink startup lock: ${LOCK_DIR}" >&2
  exit 1
fi

for _ in $(seq 1 40); do
  if mkdir "${LOCK_DIR}" 2>/dev/null; then
    if printf '%s\n' "$$" > "${LOCK_DIR}/pid" 2>/dev/null; then
      LOCK_ACQUIRED="1"
      break
    fi
    rm -rf "${LOCK_DIR}" 2>/dev/null || true
    echo "Failed to record PID in startup lock ${LOCK_DIR}." >&2
    exit 1
  fi
  HOLDER="$(tr -d '[:space:]' < "${LOCK_DIR}/pid" 2>/dev/null || true)"
  if [[ -n "${HOLDER}" && "${HOLDER}" =~ ^[1-9][0-9]*$ ]]; then
    if ! kill -0 "${HOLDER}" 2>/dev/null; then
      rm -rf "${LOCK_DIR}" 2>/dev/null || true
      continue
    fi
  elif is_stale_empty_lock "${LOCK_DIR}"; then
    rm -rf "${LOCK_DIR}" 2>/dev/null || true
    continue
  fi
  sleep 0.25
done
if [[ "${LOCK_ACQUIRED}" != "1" ]]; then
  echo "Timed out waiting for start_teamupd startup lock on port ${PORT}." >&2
  exit 1
fi

# Check whether port is already bound before spawning anything.
EXISTING_PID="$(find_port_listener_pid || true)"
if [[ -z "${EXISTING_PID}" && -f "${PID_FILE}" && ! -L "${PID_FILE}" ]]; then
  CAND="$(tr -d '[:space:]' < "${PID_FILE}" 2>/dev/null || true)"
  if is_teamupd_pid "${CAND}"; then
    EXISTING_PID="${CAND}"
  fi
fi

if [[ -n "${EXISTING_PID}" ]]; then
  if is_teamupd_pid "${EXISTING_PID}"; then
    STATE="not_ready"
    for _ in $(seq 1 20); do
      STATE="$(probe_ready "${EXISTING_PID}")"
      [[ "${STATE}" == "ready" || "${STATE}" == "data_dir_mismatch" ]] && break
      sleep 0.25
    done
    if [[ "${STATE}" == "ready" ]]; then
      write_pid_atomic "${EXISTING_PID}" || true
      echo "teamupd already listening on http://127.0.0.1:${PORT} (PID ${EXISTING_PID}, data=${DATA_DIR_CANON})"
      open_url
      exit 0
    fi
    if [[ "${STATE}" == "data_dir_mismatch" ]]; then
      echo "Port 127.0.0.1:${PORT} is bound by teamupd PID ${EXISTING_PID} for a different data directory; refusing to reuse or write PID file." >&2
      exit 1
    fi
    echo "teamupd PID ${EXISTING_PID} is listening on 127.0.0.1:${PORT}, but readiness state is ${STATE}." >&2
    exit 1
  elif is_any_teamupd_pid "${EXISTING_PID}"; then
    echo "Port 127.0.0.1:${PORT} is already in use by teamupd PID ${EXISTING_PID} for a different data directory. Stop it or choose another --port." >&2
    exit 1
  fi
  echo "Port 127.0.0.1:${PORT} is already in use by non-teamupd PID ${EXISTING_PID}. Stop it or choose another --port." >&2
  exit 1
fi

if port_is_open; then
  echo "Port 127.0.0.1:${PORT} is already in use (unable to verify owning PID for data=${DATA_DIR_CANON}). Stop it or choose another --port." >&2
  exit 1
fi

export PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
export TEAMUP_DATA_ROOT="${DATA_DIR_CANON}"

nohup "${PYTHON_EXE}" -B -m teamupd --data-dir "${DATA_DIR_CANON}" --port "${PORT}" \
  </dev/null >>"${OUT_LOG}" 2>>"${ERR_LOG}" &
DAEMON_PID=$!

for _ in $(seq 1 60); do
  sleep 0.25
  if ! kill -0 "${DAEMON_PID}" 2>/dev/null; then
    echo "teamupd exited immediately; check ${ERR_LOG}" >&2
    cleanup_owned_pid_file "${DAEMON_PID}"
    exit 1
  fi
  STATE="$(probe_ready "${DAEMON_PID}")"
  if [[ "${STATE}" == "ready" ]]; then
    write_pid_atomic "${DAEMON_PID}"
    VER="$("${PYTHON_EXE}" -B -c "import sys; sys.path.insert(0, sys.argv[1]); import teamupd; print(teamupd.VERSION)" "${REPO_ROOT}/src" 2>/dev/null || echo "0.5.0")"
    echo "teamupd v${VER} started (PID ${DAEMON_PID}) -> http://127.0.0.1:${PORT} (data=${DATA_DIR_CANON})"
    open_url
    exit 0
  fi
done

echo "Timed out waiting for teamupd on 127.0.0.1:${PORT} (PID ${DAEMON_PID})" >&2
kill -TERM "${DAEMON_PID}" 2>/dev/null || true
sleep 0.5
kill -KILL "${DAEMON_PID}" 2>/dev/null || true
cleanup_owned_pid_file "${DAEMON_PID}"
exit 1
