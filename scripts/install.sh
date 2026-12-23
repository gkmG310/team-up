#!/bin/sh
# Team Up one-line installer for macOS / Linux.
# Usage: curl -fsSL https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.sh | sh
set -eu

if [ -n "${TEAMUP_INSTALL_DIR:-}" ]; then
  INSTALL_DIR="$TEAMUP_INSTALL_DIR"
elif [ -n "${HOME:-}" ]; then
  INSTALL_DIR="$HOME/.local/share/team-up"
else
  echo "Error: HOME is not set; set TEAMUP_INSTALL_DIR explicitly." >&2
  exit 1
fi
REPO_URL="${TEAMUP_REPO:-https://github.com/tiboman310/team-up.git}"
NO_START="${TEAMUP_NO_START:-0}"
OPEN_BROWSER="${TEAMUP_OPEN_BROWSER:-0}"

case "$INSTALL_DIR" in
  -*)
    echo "Error: TEAMUP_INSTALL_DIR must not start with '-'." >&2
    exit 1
    ;;
esac

case "$REPO_URL" in
  -*)
    echo "Error: TEAMUP_REPO must not start with '-'." >&2
    exit 1
    ;;
  https://*|http://*|git@*|ssh://*)
    ;;
  *)
    echo "Error: TEAMUP_REPO must start with https://, http://, git@, or ssh://." >&2
    exit 1
    ;;
esac

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 >= 3.11 is required but was not found in PATH." >&2
  exit 1
fi
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Error: python3 >= 3.11 is required (found $(python3 --version 2>&1))." >&2
  exit 1
fi
if ! command -v git >/dev/null 2>&1; then
  echo "Error: git is required but was not found in PATH." >&2
  exit 1
fi

if [ -d "$INSTALL_DIR/.git" ] && [ ! -L "$INSTALL_DIR" ]; then
  echo "Updating Team Up in $INSTALL_DIR ..."
  git -C "$INSTALL_DIR" pull --ff-only
elif { [ -e "$INSTALL_DIR" ] || [ -L "$INSTALL_DIR" ]; } && { [ -L "$INSTALL_DIR" ] || [ ! -d "$INSTALL_DIR" ] || [ -n "$(ls -A -- "$INSTALL_DIR" 2>/dev/null)" ]; }; then
  echo "Error: $INSTALL_DIR exists and is not a Team Up git checkout." >&2
  exit 1
else
  echo "Cloning Team Up into $INSTALL_DIR ..."
  mkdir -p -- "$(dirname -- "$INSTALL_DIR")"
  git clone --depth 1 -- "$REPO_URL" "$INSTALL_DIR"
fi

if command -v uv >/dev/null 2>&1; then
  case "$REPO_URL" in
    https://*)
      echo "Tip: uv detected. You can also run the CLI via: uvx --from git+$REPO_URL teamup --help"
      ;;
  esac
fi

if [ "$NO_START" = "1" ]; then
  echo "Team Up installed at $INSTALL_DIR (daemon start skipped via TEAMUP_NO_START=1)."
  echo "Start later with: bash \"$INSTALL_DIR/scripts/start_teamupd.sh\""
  exit 0
fi

if ! command -v bash >/dev/null 2>&1; then
  echo "Error: bash is required to start Team Up daemon but was not found in PATH." >&2
  exit 1
fi

echo "Starting Team Up daemon from $INSTALL_DIR ..."
if [ "$OPEN_BROWSER" = "1" ]; then
  bash "$INSTALL_DIR/scripts/start_teamupd.sh" --open-browser
else
  bash "$INSTALL_DIR/scripts/start_teamupd.sh"
fi

echo "Team Up is running at http://127.0.0.1:8766"
