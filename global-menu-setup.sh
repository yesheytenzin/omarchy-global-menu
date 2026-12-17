#!/bin/bash
set -uo pipefail

PLUGIN_ID="tenzin.omarchy-global-menu"
PLUGIN_DIR="$HOME/.config/omarchy/plugins/$PLUGIN_ID"
STATE_ROOT="${XDG_STATE_HOME:-$HOME/.local/state}/omarchy"
STATE_DIR="$STATE_ROOT/global-menu"
SERVICE_NAME="omarchy-global-menu.service"
SERVICE_PATH="$HOME/.config/systemd/user/$SERVICE_NAME"
ENV_CONF="$HOME/.config/environment.d/90-omarchy-global-menu.conf"
QT_ENV_ORIG="$STATE_DIR/qt-env-orig.json"
QTSTYLE_SOURCE="$PLUGIN_DIR/qtstyle"
QTSTYLE_BUILD="$STATE_DIR/qtstyle"

ensure_state_dir() {
  if [[ -L $STATE_DIR ]]; then
    rm -f "$STATE_DIR" 2>/dev/null || return 1
  fi
  mkdir -p -m 0700 "$STATE_DIR" 2>/dev/null || return 1
  chmod 0700 "$STATE_DIR" 2>/dev/null || true
  [[ -L $STATE_DIR || ! -d $STATE_DIR ]] && return 1
  return 0
}

runtime_dir() {
  local candidate
  for candidate in "${XDG_RUNTIME_DIR:-}" "/run/user/$(id -u)"; do
    [[ -n $candidate ]] || continue
    [[ -d $candidate && ! -L $candidate ]] || continue
    [[ -O $candidate ]] || continue
    local mode
    mode=$(stat -c '%a' "$candidate" 2>/dev/null || true)
    [[ $mode =~ ^0?[0-7]00$ ]] || continue
    printf '%s' "$candidate"
    return 0
  done
  return 1
}

prepare_cleanup_helper() {
  ensure_state_dir || return 1
  local source tmp
  source="${BASH_SOURCE[0]}"
  [[ -f $source && ! -L $source ]] || return 1
  tmp=$(mktemp -p "$STATE_DIR" .cleanup.XXXXXX) || return 1
  if ! cp -f "$source" "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  chmod 0700 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$STATE_DIR/cleanup" || return 1
  chmod 0700 "$STATE_DIR/cleanup" 2>/dev/null || true
}

save_hypr_env() {
  ensure_state_dir || return 1
  [[ -e $QT_ENV_ORIG ]] && return 0
  python3 - "$QT_ENV_ORIG" <<'PY'
import json
import os
import subprocess
import sys
import tempfile

path = sys.argv[1]

def ours(key, value):
    if not value:
        return False
    if key == "QT_STYLE_OVERRIDE":
        return value == "omarchyglobalmenu"
    if key == "QT_PLUGIN_PATH":
        return "omarchy-global-menu" in value and "qtstyle" in value
    return False

values = {}
try:
    out = subprocess.check_output(
        ["systemctl", "--user", "show-environment"],
        text=True,
        stderr=subprocess.DEVNULL,
    )
    for line in out.splitlines():
        if line.startswith(("QT_PLUGIN_PATH=", "QT_STYLE_OVERRIDE=")):
            key, value = line.split("=", 1)
            values[key] = value
except Exception:
    pass
for key in ("QT_PLUGIN_PATH", "QT_STYLE_OVERRIDE"):
    if key not in values and key in os.environ:
        values[key] = os.environ[key]
record = {
    key: ("" if ours(key, values.get(key, "")) else values.get(key, ""))
    for key in ("QT_PLUGIN_PATH", "QT_STYLE_OVERRIDE")
}
parent = os.path.dirname(path)
fd, tmp = tempfile.mkstemp(prefix=".qt-env-", dir=parent)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=True, separators=(",", ":"))
    os.replace(tmp, path)
except Exception:
    try:
        os.unlink(tmp)
    except Exception:
        pass
PY
}

restore_hypr_env() {
  [[ -f $QT_ENV_ORIG && ! -L $QT_ENV_ORIG ]] || return 0
  python3 - "$QT_ENV_ORIG" <<'PY'
import json
import shutil
import subprocess
import sys

path = sys.argv[1]
try:
    with open(path, "r", encoding="utf-8") as handle:
        record = json.load(handle)
except Exception:
    record = {}
hyprctl = shutil.which("hyprctl")
if not hyprctl:
    sys.exit(0)
for key in ("QT_PLUGIN_PATH", "QT_STYLE_OVERRIDE"):
    value = record.get(key, "") if isinstance(record, dict) else ""
    if not isinstance(value, str):
        value = ""
    try:
        subprocess.run(
            [hyprctl, "setenv", key, value],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except Exception:
        pass
PY
}

build_qtstyle() {
  local moc_bin tmp
  moc_bin="$(command -v moc 2>/dev/null || true)"
  [[ -z $moc_bin ]] && moc_bin="/usr/lib/qt6/moc"
  if [[ -f "$QTSTYLE_SOURCE/main.cpp" ]] && [[ -x $moc_bin ]] && command -v g++ >/dev/null 2>&1 && pkg-config --exists Qt6Widgets 2>/dev/null; then
    ensure_state_dir || return 1
    tmp=$(mktemp -d "$STATE_DIR/.qtstyle-tmp.XXXXXX") || return 1
    mkdir -p "$tmp/moc" "$tmp/styles"
    if (cd "$QTSTYLE_SOURCE" && "$moc_bin" main.cpp -o "$tmp/moc/main.moc" && g++ -fPIC -shared -O2 main.cpp -o "$tmp/styles/libomarchyglobalmenu.so" -I"$tmp/moc" $(pkg-config --cflags --libs Qt6Widgets)); then
      rm -rf "$QTSTYLE_BUILD"
      mv "$tmp" "$QTSTYLE_BUILD"
    else
      rm -rf "$tmp"
      echo "Warning: failed to build Qt menu-bar style plugin" >&2
    fi
  else
    rm -rf "$QTSTYLE_BUILD"
    echo "Warning: Qt6 build tools unavailable; skipping Qt menu-bar style plugin" >&2
  fi
}

install_environment() {
  local plugin_path="$QTSTYLE_BUILD"
  local plugin_file="$plugin_path/styles/libomarchyglobalmenu.so"
  mkdir -p "$HOME/.config/environment.d"
  if [[ -f $plugin_file ]]; then
    cat > "$ENV_CONF" <<CONF
QT_PLUGIN_PATH=$plugin_path
QT_STYLE_OVERRIDE=omarchyglobalmenu
CONF
    local profile
    for profile in "$HOME/.bash_profile" "$HOME/.bashrc"; do
      python3 - "$profile" "$plugin_path" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
qt_dir = sys.argv[2]
start = "# >>> omarchy-global-menu >>>"
end = "# <<< omarchy-global-menu <<<"
block = f"""{start}
if [ -d "{qt_dir}" ]; then
  case ":${{QT_PLUGIN_PATH:-}}:" in
    *":{qt_dir}:"*) ;;
    *) export QT_PLUGIN_PATH="{qt_dir}${{QT_PLUGIN_PATH:+:$QT_PLUGIN_PATH}}" ;;
  esac
  export QT_STYLE_OVERRIDE=omarchyglobalmenu
fi
{end}
"""
text = path.read_text() if path.exists() else ""
text = re.sub(r"\n?" + re.escape(start) + r".*?" + re.escape(end) + r"\n?", "\n", text, flags=re.S)
if text and not text.endswith("\n"):
    text += "\n"
if text:
    text += "\n"
path.write_text(text + block)
PY
    done
    if command -v hyprctl >/dev/null 2>&1; then
      save_hypr_env || true
      hyprctl setenv QT_PLUGIN_PATH "$plugin_path" >/dev/null 2>&1 || true
      hyprctl setenv QT_STYLE_OVERRIDE omarchyglobalmenu >/dev/null 2>&1 || true
    fi
  else
    remove_environment
  fi
}

remove_environment() {
  rm -f "$ENV_CONF"
  local profile
  for profile in "$HOME/.bash_profile" "$HOME/.bashrc" "$HOME/.profile"; do
    [[ -f $profile ]] || continue
    python3 - "$profile" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
start = "# >>> omarchy-global-menu >>>"
end = "# <<< omarchy-global-menu <<<"
text = path.read_text()
text = re.sub(r"\n?" + re.escape(start) + r".*?" + re.escape(end) + r"\n?", "\n", text, flags=re.S)
path.write_text(text)
PY
  done
  restore_hypr_env || true
}

install_service() {
  mkdir -p "$HOME/.config/systemd/user"
  cat > "$SERVICE_PATH" <<UNIT
[Unit]
Description=Omarchy Global Application Menu backend
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
ExecStart=/usr/bin/python -B %h/.config/omarchy/plugins/$PLUGIN_ID/global_menu_backend.py
Restart=on-failure
RestartSec=1

[Install]
WantedBy=graphical-session.target
UNIT
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    systemctl --user enable "$SERVICE_NAME" >/dev/null 2>&1 || true
    systemctl --user restart "$SERVICE_NAME" >/dev/null 2>&1 || true
  fi
}

stop_service() {
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now "$SERVICE_NAME" >/dev/null 2>&1 || true
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
  rm -f "$SERVICE_PATH"
}

cleanup_runtime() {
  stop_service
  remove_environment
  local rt
  if rt=$(runtime_dir); then
    rm -f "$rt"/omarchy-global-menu-*
  fi
}

full_cleanup() {
  cleanup_runtime
  rm -f "$STATE_ROOT/global-menu-web-menus.json"
  rm -f "$STATE_ROOT/global-menu-dynamic-menus.json"
  rm -f "$STATE_ROOT/global-menu.lock"
  rm -rf -- "$STATE_DIR"
}

setup() {
  ensure_state_dir || return 1
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$STATE_DIR/setup.lock" || return 1
    flock -w 15 9 || return 1
  fi
  # Serialized setup runs may leave stale temporary build directories.
  rm -rf -- "$STATE_DIR"/.qtstyle-tmp.* 2>/dev/null || true
  prepare_cleanup_helper || true
  build_qtstyle
  install_environment
  install_service
}

cleanup_after_unload() {
  local i
  for i in {1..200}; do
    if [[ ! -d $PLUGIN_DIR ]]; then
      full_cleanup
      return 0
    fi
    sleep 0.01
  done
  local enabled=""
  if command -v omarchy >/dev/null 2>&1; then
    enabled=$(omarchy plugin list --json 2>/dev/null | python3 -c '
import json, sys
target = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for item in data if isinstance(data, list) else []:
    if isinstance(item, dict) and item.get("id") == target:
        print("true" if item.get("enabled") else "false")
        break
' "$PLUGIN_ID" 2>/dev/null || true)
  fi
  if [[ $enabled == false ]]; then
    cleanup_runtime
  fi
}

case "${1:-}" in
  --setup)
    setup
    ;;
  --cleanup-after-unload)
    cleanup_after_unload
    ;;
  --uninstall)
    full_cleanup
    ;;
  *)
    echo "Usage: $0 [--setup|--cleanup-after-unload|--uninstall]" >&2
    exit 2
    ;;
esac
