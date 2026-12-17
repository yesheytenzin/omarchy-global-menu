#!/bin/bash
set -uo pipefail

PLUGIN_ID="tenzin.omarchy-global-menu"
PLUGIN_DIR="$HOME/.config/omarchy/plugins/$PLUGIN_ID"
STATE_ROOT="${XDG_STATE_HOME:-$HOME/.local/state}/omarchy"
STATE_DIR="$STATE_ROOT/global-menu"
SERVICE_NAME="omarchy-global-menu.service"
SERVICE_PATH="$HOME/.config/systemd/user/$SERVICE_NAME"
ENV_CONF="$HOME/.config/environment.d/90-omarchy-global-menu.conf"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp}"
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

build_qtstyle() {
  local moc_bin tmp
  moc_bin="$(command -v moc 2>/dev/null || true)"
  [[ -z $moc_bin ]] && moc_bin="/usr/lib/qt6/moc"
  if [[ -f "$QTSTYLE_SOURCE/main.cpp" ]] && [[ -x $moc_bin ]] && command -v g++ >/dev/null 2>&1 && pkg-config --exists Qt6Widgets 2>/dev/null; then
    ensure_state_dir || return 1
    tmp="$STATE_DIR/.qtstyle-tmp"
    rm -rf "$tmp"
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
  if command -v hyprctl >/dev/null 2>&1; then
    hyprctl setenv QT_STYLE_OVERRIDE "" >/dev/null 2>&1 || true
    hyprctl setenv QT_PLUGIN_PATH "" >/dev/null 2>&1 || true
  fi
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
  rm -f "$RUNTIME_DIR"/omarchy-global-menu-*
}

full_cleanup() {
  cleanup_runtime
  rm -f "$STATE_ROOT/global-menu-web-menus.json"
  rm -f "$STATE_ROOT/global-menu-dynamic-menus.json"
  rm -f "$STATE_ROOT/global-menu.lock"
  rm -rf -- "$STATE_DIR"
}

setup() {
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
    enabled=$(omarchy plugin list --json 2>/dev/null \
      | jq -r --arg id "$PLUGIN_ID" '.[] | select(.id == $id) | .enabled' 2>/dev/null || true)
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
