#!/bin/sh
# Team Up one-line installer for macOS / Linux.
# Usage: curl -fsSL https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.sh | sh
set -eu

INSTALL_DIR="${TEAMUP_INSTALL_DIR:-$HOME/.local/share/team-up}"
REPO_URL="${TEAMUP_REPO:-https://github.com/tiboman310/team-up.git}"
NO_START="${TEAMUP_NO_START:-0}"
OPEN_BROWSER="${TEAMUP_OPEN_BROWSER:-0}"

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

if [ -d "$INSTALL_DIR/.git" ]; then
  echo "Updating Team Up in $INSTALL_DIR ..."
  git -C "$INSTALL_DIR" pull --ff-only
elif [ -e "$INSTALL_DIR" ] && [ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]; then
  echo "Error: $INSTALL_DIR exists and is not a Team Up git checkout." >&2
  exit 1
else
  echo "Cloning Team Up into $INSTALL_DIR ..."
  mkdir -p "$(dirname "$INSTALL_DIR")"
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

if command -v uv >/dev/null 2>&1; then
  echo "Tip: uv detected. You can also run the CLI via: uvx --from git+$REPO_URL teamup --help"
fi

if [ "$NO_START" = "1" ]; then
  echo "Team Up installed at $INSTALL_DIR (daemon start skipped via TEAMUP_NO_START=1)."
  echo "Start later with: bash \"$INSTALL_DIR/scripts/start_teamupd.sh\""
  exit 0
fi

START_ARGS=""
if [ "$OPEN_BROWSER" = "1" ]; then
  START_ARGS="--open-browser"
fi

echo "Starting Team Up daemon from $INSTALL_DIR ..."
# shellcheck disable=SC2086
bash "$INSTALL_DIR/scripts/start_teamupd.sh" $START_ARGS

echo "Team Up is running at http://127.0.0.1:8766"
