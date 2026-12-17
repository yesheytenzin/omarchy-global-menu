#!/usr/bin/python
import copy
import fcntl
import json
import os
import stat
import struct
import tempfile
import warnings
import re
import shlex
import socket
import subprocess
import threading
import time
import configparser
import xml.etree.ElementTree as ElementTree

PLUGIN_ID = "tenzin.omarchy-global-menu"
MAX_CLIENT_BUFFER = 64 * 1024
LOCK_PATH = os.path.expanduser("~/.local/state/omarchy/global-menu.lock")
WEB_MENU_CACHE_PATH = os.path.join(
    os.path.dirname(LOCK_PATH), "global-menu-web-menus.json"
)
DYNAMIC_MENU_CACHE_PATH = os.path.join(
    os.path.dirname(LOCK_PATH), "global-menu-dynamic-menus.json"
)
WEB_MENU_CACHE_LOCK = threading.Lock()


def is_owner_only_directory(path):
    try:
        info = os.stat(path)
    except Exception:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and (stat.S_IMODE(info.st_mode) & 0o077) == 0
    )


def secure_runtime_dir():
    """Return an owner-only runtime directory, never shared /tmp."""
    candidates = []
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        candidates.append(runtime)
    candidates.append(f"/run/user/{os.getuid()}")
    for candidate in candidates:
        if is_owner_only_directory(candidate):
            return candidate
    return os.path.join(os.path.dirname(LOCK_PATH), "runtime")


RUNTIME_DIR = secure_runtime_dir()
SOCKET_PATH = os.path.join(
    RUNTIME_DIR,
    "omarchy-global-menu-" + os.environ.get("USER", str(os.getuid())) + ".sock",
)

lock_file = None
clients = set()
current_menu = None
desktop_entry_cache = {}
a11y_connection = None
atspi_menu_cache = {}
desktop_actions_cache = {}
dbusmenu_cache = {}
window_menu_cache = {}
window_revalidate_inflight = set()
window_revalidate_lock = threading.Lock()
app_profile_cache = {}
refresh_pending = threading.Event()
refresh_worker_started = False
atspi_interaction_lock = threading.RLock()
native_menubar_autohide_done = set()
native_hide_done = set()
chromium_prime_failures = {}

ATSPI_STATIC_TTL = 60.0
ATSPI_DYNAMIC_TTL = 900.0
DBUSMENU_TTL = 60.0
GTK_ACTIONS_TTL = 60.0
WINDOW_MENU_STALE_TTL = 900.0
WINDOW_MENU_REVALIDATE_AFTER = 8.0


def window_cache_key(window):
    if not window:
        return None
    return (
        int(window.get("pid", 0) or 0),
        safe_name(window.get("address") if window else ""),
    )


def safe_name(value):
    if not value:
        return ""
    text = str(value)
    return "".join(ch for ch in text if ch.isprintable()).strip()[:160]

# ----------------------------------------------------------------------
# Global menu enable flag and native menubar hide settings
# ----------------------------------------------------------------------
global_menu_enabled = True  # set to True when the service starts; can be toggled via command

NATIVE_MENUBAR_HIDE_CLASSES = {
    "firefox", "firefox-esr", "librewolf", "zen",
    "codium", "code", "vscode",
    "kitty", "alacritty", "foot", "tilix", "st", "sway",
}


def should_hide_native_menubar(window):
    """Return True when the global menu is enabled and native menus should be hidden."""
    return bool(global_menu_enabled and window)


def shell_config_path():
    config_root = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(config_root, "omarchy", "shell.json")


def _coerce_bool(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return default


def plugin_settings():
    """Read per-widget opt-out settings from the shell.json layout entry."""
    settings = {
        "manageNativeMenuBars": True,
        "allowKeyboardFallback": True,
    }
    try:
        with open(shell_config_path(), "r", encoding="utf-8") as handle:
            config = json.load(handle)
    except Exception:
        return settings
    entry = None
    layout = config.get("bar", {}).get("layout", {}) if isinstance(config, dict) else {}
    if isinstance(layout, dict):
        for section in layout.values():
            if not isinstance(section, list):
                continue
            for item in section:
                if isinstance(item, dict) and item.get("id") == PLUGIN_ID:
                    entry = item
                    break
            if entry is not None:
                break
    if entry is None and isinstance(config, dict):
        for item in config.get("plugins", []) or []:
            if isinstance(item, dict) and item.get("id") == PLUGIN_ID:
                entry = item
                break
    if isinstance(entry, dict):
        for key in list(settings):
            if key in entry:
                settings[key] = _coerce_bool(entry[key], settings[key])
    return settings


def manage_native_menu_bars_enabled():
    return bool(plugin_settings().get("manageNativeMenuBars", True))


def allow_keyboard_fallback_enabled():
    return bool(plugin_settings().get("allowKeyboardFallback", True))


# ----------------------------------------------------------------------
# Minimal JSONC and INI editors used to manage application settings
# safely (preserving comments and trailing commas).
# ----------------------------------------------------------------------

def _jsonc_skip_ws_comments(text, index):
    n = len(text)
    while index < n:
        ch = text[index]
        if ch in " \t\r\n":
            index += 1
            continue
        if ch == "/" and index + 1 < n and text[index + 1] == "/":
            end = text.find("\n", index + 2)
            index = n if end < 0 else end + 1
            continue
        if ch == "/" and index + 1 < n and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            index = n if end < 0 else end + 2
            continue
        break
    return index


def _jsonc_parse_string(text, index):
    i = index + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == '"':
            raw = text[index:i + 1]
            try:
                return json.loads(raw), i + 1
            except Exception:
                return raw[1:-1], i + 1
        i += 1
    return text[index + 1:], i


def _jsonc_skip_value(text, index):
    i = _jsonc_skip_ws_comments(text, index)
    n = len(text)
    if i >= n:
        return i
    ch = text[i]
    if ch == '"':
        _, i = _jsonc_parse_string(text, i)
        return i
    if ch in "{[":
        depth = 0
        while i < n:
            ch = text[i]
            if ch == '"':
                _, i = _jsonc_parse_string(text, i)
                continue
            if ch == "/" and i + 1 < n and text[i + 1] in "/*":
                i = _jsonc_skip_ws_comments(text, i)
                continue
            if ch in "{[":
                depth += 1
                i += 1
                continue
            if ch in "}]":
                depth -= 1
                i += 1
                if depth == 0:
                    return i
                continue
            i += 1
        return i
    while i < n and text[i] not in ",}]" and text[i] not in " \t\r\n/":
        i += 1
    return i


def _jsonc_parse_root(text):
    open_idx = _jsonc_skip_ws_comments(text, 0)
    if open_idx >= len(text) or text[open_idx] != "{":
        return None
    i = open_idx + 1
    n = len(text)
    props = []
    while i < n:
        i = _jsonc_skip_ws_comments(text, i)
        if i >= n:
            break
        if text[i] == "}":
            return {"open": open_idx, "close": i, "props": props}
        if text[i] == ",":
            i += 1
            continue
        if text[i] == '"':
            key, key_end = _jsonc_parse_string(text, i)
            j = _jsonc_skip_ws_comments(text, key_end)
            if j < n and text[j] == ":":
                value_start = _jsonc_skip_ws_comments(text, j + 1)
                value_end = _jsonc_skip_value(text, value_start)
                props.append({
                    "key": key,
                    "key_start": i,
                    "key_end": key_end,
                    "value_start": value_start,
                    "value_end": value_end,
                })
                i = value_end
                continue
            i = key_end
            continue
        i += 1
    return None


def jsonc_set_top_level(text, key, value):
    info = _jsonc_parse_root(text)
    if info is None:
        return text
    value_json = json.dumps(value, ensure_ascii=False)
    for prop in info["props"]:
        if prop["key"] == key:
            raw = text[prop["value_start"]:prop["value_end"]].strip()
            if raw == value_json:
                return text
            return text[:prop["value_start"]] + value_json + text[prop["value_end"]:]

    close_idx = info["close"]
    props = info["props"]
    indent = "  "
    if props:
        line_start = text.rfind("\n", 0, props[0]["key_start"]) + 1
        line_prefix = text[line_start:props[0]["key_start"]]
        if not line_prefix.strip():
            indent = line_prefix or "  "
    if props:
        last = props[-1]
        j = _jsonc_skip_ws_comments(text, last["value_end"])
        has_comma = j < info["close"] and text[j] == ","
        if not has_comma:
            text = text[:last["value_end"]] + "," + text[last["value_end"]:]
            close_idx += 1
    prop_text = indent + json.dumps(key, ensure_ascii=False) + ": " + value_json + "\n"
    prefix = text[:close_idx]
    suffix = text[close_idx:]
    if not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + prop_text + suffix


def safe_config_write_target(path):
    """Resolve a config file's real target, preserving user symlinks.

    Returns None for non-regular targets and files owned by another user.
    """
    if not isinstance(path, str) or not path:
        return None
    target = os.path.realpath(path) if os.path.islink(path) else path
    try:
        info = os.stat(target)
    except FileNotFoundError:
        return target if os.path.isdir(os.path.dirname(target) or ".") else target
    except Exception:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        return None
    return target


def atomic_config_write(target, text):
    """Write a config file atomically with a unique temp file and safe mode."""
    try:
        parent = os.path.dirname(target) or "."
        os.makedirs(parent, exist_ok=True)
        mode = None
        try:
            info = os.stat(target)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return False
            mode = stat.S_IMODE(info.st_mode)
        except FileNotFoundError:
            mode = 0o600
        fd, tmp = tempfile.mkstemp(prefix=".global-menu-", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = None
                handle.write(text)
            os.chmod(tmp, mode)
            os.replace(tmp, target)
            return True
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            try:
                os.unlink(tmp)
            except Exception:
                pass
            return False
    except Exception:
        return False


def read_private_json(path):
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return None


def write_private_json(path, data):
    try:
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".global-menu-", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = None
                json.dump(data, handle, ensure_ascii=True, separators=(",", ":"))
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except Exception:
                pass
            return True
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            try:
                os.unlink(tmp)
            except Exception:
                pass
            return False
    except Exception:
        return False


def jsonc_update_file(path, key, value):
    target = safe_config_write_target(path)
    if target is None:
        return False
    try:
        with open(target, "r", encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        if not os.path.isdir(os.path.dirname(target) or "."):
            return False
        text = "{}\n"
    except Exception:
        return False
    new_text = jsonc_set_top_level(text, key, value)
    if new_text == text:
        return False
    return atomic_config_write(target, new_text)


def ini_set_setting(path, section, key, value):
    target = safe_config_write_target(path)
    if target is None:
        return False
    try:
        with open(target, "r", encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        text = ""
    except Exception:
        return False
    lines = text.splitlines()
    header = "[" + section + "]"
    section_start = None
    section_end = len(lines)
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if section_start is not None:
                section_end = index
                break
            if stripped == header:
                section_start = index
    if section_start is None:
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.append(header)
        lines.append(f"{key}={value}")
    else:
        found = False
        for index in range(section_start + 1, section_end):
            line = lines[index]
            if "=" in line and line.split("=", 1)[0].strip() == key:
                lines[index] = f"{key}={value}"
                found = True
                break
        if not found:
            insert_at = section_end
            while insert_at > section_start + 1 and lines[insert_at - 1].strip() == "":
                insert_at -= 1
            lines.insert(insert_at, f"{key}={value}")
    new_text = "\n".join(lines) + "\n"
    if new_text == text:
        return False
    return atomic_config_write(target, new_text)


def vscode_family_tokens(window):
    classes = {
        safe_name(window.get(key) if window else "").strip().lower()
        for key in ("class", "initialClass")
        if window and safe_name(window.get(key))
    }
    entry = desktop_entry_for(window) or {}
    tokens = set(classes)
    for value in (entry.get("stem", ""), entry.get("wm_class", "")):
        if value:
            tokens.add(str(value).lower())
    return tokens


def vscode_settings_paths(window):
    tokens = vscode_family_tokens(window)
    config_root = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    dirs = []
    for token in tokens:
        if "codium" in token:
            dirs.extend(["VSCodium", "VSCodium - Insiders"])
        elif "cursor" in token:
            dirs.append("Cursor")
        elif "windsurf" in token:
            dirs.append("Windsurf")
        elif "code" in token or "vscode" in token:
            dirs.extend(["Code", "Code - OSS", "Code - Insiders"])
    seen = []
    for name in dirs:
        path = os.path.join(config_root, name, "User", "settings.json")
        if path not in seen and (
            os.path.exists(path) or os.path.isdir(os.path.dirname(path))
        ):
            seen.append(path)
    return seen


def vscode_argv_paths(window):
    tokens = vscode_family_tokens(window)
    home = os.path.expanduser("~")
    candidates = []
    for token in tokens:
        if "codium" in token:
            candidates.extend([".vscode-oss", ".vscode-oss-insiders"])
        elif "cursor" in token:
            candidates.append(".cursor")
        elif "windsurf" in token:
            candidates.append(".windsurf")
        elif "code" in token or "vscode" in token:
            candidates.extend([".vscode", ".vscode-insiders"])
    paths = []
    for name in candidates:
        path = os.path.join(home, name, "argv.json")
        if path not in paths and os.path.exists(path):
            paths.append(path)
    return paths


GTK3_MENUBAR_CSS_MARKER = "/* omarchy-global-menu: hide native GTK3 menu bars */"

GTK3_MENUBAR_CSS = """menubar {
  min-height: 0;
  padding: 0;
  margin: 0;
  border: none;
  background: none;
  box-shadow: none;
  opacity: 0;
}
menubar > menuitem {
  min-height: 0;
  padding: 0;
  margin: 0;
  font-size: 0;
}
"""


def ensure_gtk3_menubar_css():
    """Collapse classic GtkMenuBar widgets via the user GTK3 stylesheet.

    GTK3 apps that use a traditional GtkMenuBar (Emacs, Xournal++, etc.)
    don't honour gtk-shell-shows-menubar, so hide the menu bar with a
    narrowly scoped CSS rule appended to ~/.config/gtk-3.0/gtk.css. Existing
    CSS is preserved.
    """
    config_root = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    path = os.path.join(config_root, "gtk-3.0", "gtk.css")
    target = safe_config_write_target(path)
    if target is None:
        return False
    try:
        with open(target, "r", encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        text = ""
    except Exception:
        return False
    if GTK3_MENUBAR_CSS_MARKER in text:
        return False
    block = GTK3_MENUBAR_CSS_MARKER + "\n" + GTK3_MENUBAR_CSS
    prefix = text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    if prefix:
        prefix += "\n"
    return atomic_config_write(target, prefix + block)


def apply_native_menubar_hide(window, hide):
    """Hide the focused app's own menu bar while the global menu is on."""
    if not hide or not manage_native_menu_bars_enabled():
        return
    key = window_cache_key(window)
    if key is not None and key in native_hide_done:
        return
    tokens = vscode_family_tokens(window)
    if any(token for token in tokens if "codium" in token or "code" in token or "vscode" in token or "cursor" in token or "windsurf" in token):
        for path in vscode_settings_paths(window):
            jsonc_update_file(path, "window.menuBarVisibility", "hidden")
            jsonc_update_file(path, "editor.accessibilitySupport", "on")
        for path in vscode_argv_paths(window):
            jsonc_update_file(path, "force-renderer-accessibility", True)
    # Ask GTK apps to hide their in-window menu bar; the global menu replaces it.
    for version in ("3.0", "4.0"):
        path = os.path.join(
            os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
            f"gtk-{version}",
            "settings.ini",
        )
        ini_set_setting(path, "Settings", "gtk-shell-shows-menubar", "1")
    ensure_gtk3_menubar_css()
    if key is not None:
        native_hide_done.add(key)


def apply_startup_integration():
    """Apply menu-bar hiding/accessibility settings before apps launch."""
    if not manage_native_menu_bars_enabled():
        return
    config_root = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    home = os.path.expanduser("~")
    for name in (
        "VSCodium", "VSCodium - Insiders",
        "Code", "Code - OSS", "Code - Insiders",
        "Cursor", "Windsurf",
    ):
        settings = os.path.join(config_root, name, "User", "settings.json")
        if os.path.exists(settings) or os.path.isdir(os.path.dirname(settings)):
            jsonc_update_file(settings, "window.menuBarVisibility", "hidden")
            jsonc_update_file(settings, "editor.accessibilitySupport", "on")
    for name in (
        ".vscode-oss", ".vscode-oss-insiders",
        ".vscode", ".vscode-insiders",
        ".cursor", ".windsurf",
    ):
        argv = os.path.join(home, name, "argv.json")
        if os.path.exists(argv):
            jsonc_update_file(argv, "force-renderer-accessibility", True)
    for version in ("3.0", "4.0"):
        path = os.path.join(config_root, f"gtk-{version}", "settings.ini")
        ini_set_setting(path, "Settings", "gtk-shell-shows-menubar", "1")
    ensure_gtk3_menubar_css()


def desktop_dir_list():
    return [
        os.path.expanduser("~/.local/share/applications"),
        "/usr/local/share/applications",
        "/usr/share/applications",
        "/var/lib/flatpak/exports/share/applications",
        "/var/lib/snapd/desktop/applications",
    ]


def desktop_exec_argv(exec_line):
    """Turn a .desktop Exec= line into an argv list, dropping field codes."""
    try:
        tokens = shlex.split(exec_line or "")
    except ValueError:
        tokens = []
    argv = []
    for token in tokens:
        cleaned = re.sub(r"%[fFuUdDnNickvmM]", "", token)
        cleaned = cleaned.replace("%%", "%").strip()
        if cleaned:
            argv.append(cleaned)
    return argv


def parse_desktop_file(path, filename=""):
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    try:
        parser.read(path, encoding="utf-8")
        entry = parser["Desktop Entry"]
    except Exception:
        return None
    if entry.get("Type", "Application") != "Application":
        return None
    if entry.get("NoDisplay", "false").lower() == "true":
        return None
    if entry.get("Hidden", "false").lower() == "true":
        return None

    actions = []
    for action_id in (entry.get("Actions", "") or "").split(";"):
        action_id = action_id.strip()
        if not action_id:
            continue
        section = parser["Desktop Action " + action_id] if parser.has_section(
            "Desktop Action " + action_id
        ) else None
        if section is None:
            continue
        argv = desktop_exec_argv(section.get("Exec", ""))
        name = safe_name(section.get("Name", "")) or action_id
        if argv:
            actions.append({"name": name, "exec": argv})

    return {
        "filename": filename,
        "stem": os.path.splitext(filename)[0].lower(),
        "name": safe_name(entry.get("Name", "")),
        "icon": safe_name(entry.get("Icon", "")),
        "exec": desktop_exec_argv(entry.get("Exec", "")),
        "wm_class": (entry.get("StartupWMClass", "") or "").strip().lower(),
        "categories": [
            item.strip().lower()
            for item in (entry.get("Categories", "") or "").split(";")
            if item.strip()
        ],
        "actions": actions,
    }


def desktop_match_score(entry, needle):
    """Higher is better; prefer the main app entry over URL/tool handlers."""
    if not needle:
        return 0
    stem = entry.get("stem", "")
    wm_class = entry.get("wm_class", "")
    argv = entry.get("exec") or []
    exec_basename = argv[0].rsplit("/", 1)[-1].lower() if argv else ""
    normalized_needle = re.sub(r"[^a-z0-9]", "", needle)
    normalized_stem = re.sub(r"[^a-z0-9]", "", stem)
    score = 0
    if wm_class == needle:
        score = max(score, 100)
    if stem == needle:
        score = max(score, 90)
    if normalized_stem and normalized_stem == normalized_needle:
        score = max(score, 80)
    if exec_basename == needle:
        score = max(score, 50)
    # Flatpak/desktop ids like com.mitchellh.ghostty match their reverse-DNS stem.
    if stem.endswith("." + needle) or needle.endswith("." + stem):
        score = max(score, 85)
    lowered_name = (entry.get("name", "") or "").lower()
    normalized_name = re.sub(r"[^a-z0-9]", "", lowered_name)
    if normalized_name and len(normalized_name) >= 4:
        if normalized_name == normalized_needle:
            score = max(score, 75)
        elif normalized_name in normalized_needle:
            score = max(score, 60)
    if "url handler" in lowered_name or "handler" in lowered_name:
        score -= 40
    return max(score, 0)


def desktop_entry_for(window):
    if not window:
        return None
    class_name = safe_name(window.get("class") if window else "")
    initial_class = safe_name(window.get("initialClass") if window else "")
    if not class_name and not initial_class:
        return None

    cache_key = (class_name.lower(), initial_class.lower())
    if cache_key in desktop_entry_cache:
        return desktop_entry_cache[cache_key]

    needles = {
        value.strip().lower()
        for value in (class_name, initial_class)
        if value and value.strip()
    }
    best = None
    best_score = 0
    for directory in desktop_dir_list():
        if not os.path.isdir(directory):
            continue
        try:
            filenames = sorted(os.listdir(directory))
        except OSError:
            continue
        for filename in filenames:
            if not filename.endswith(".desktop"):
                continue
            entry = parse_desktop_file(os.path.join(directory, filename), filename)
            if not entry or not entry.get("name"):
                continue
            score = max((desktop_match_score(entry, needle) for needle in needles), default=0)
            if score > best_score:
                best = entry
                best_score = score
            if best_score >= 100:
                break
        if best_score >= 100:
            break

    desktop_entry_cache[cache_key] = best
    return best


def read_desktop_entry_name(window):
    entry = desktop_entry_for(window)
    name = (entry or {}).get("name", "")
    if name:
        name = name.replace(" (Beta)", "").replace(" (Nightly)", "")
    return safe_name(name)


def desktop_entry_name_from_window(window):
    return read_desktop_entry_name(window)


def hypr_active_window():
    try:
        out = subprocess.check_output(
            ["hyprctl", "activewindow", "-j"],
            text=True,
            timeout=1,
        )
        data = json.loads(out)
        if not isinstance(data, dict):
            return None
        if not data.get("mapped") or data.get("address") == "0x0":
            return None
        return data
    except Exception:
        return None


def app_name(window):
    if not window:
        return ""
    desktop_name = read_desktop_entry_name(window)
    if desktop_name:
        return desktop_name
    title = safe_name(window.get("title"))
    class_name = safe_name(window.get("class"))
    initial_class = safe_name(window.get("initialClass"))
    if class_name:
        return class_name
    if initial_class:
        return initial_class
    if title:
        return title
    return ""


def atspi_app_by_pid(pid):
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        if not pid:
            return None
        desktop = Atspi.get_desktop(0)
        if desktop is None:
            return None
        for index in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(index)
            if app is None:
                continue
            try:
                if app.get_process_id() == int(pid):
                    return app
            except Exception:
                continue
    except Exception:
        pass
    return None


def atspi_app(window):
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        pid = int(window.get("pid", 0) or 0)
        desktop = Atspi.get_desktop(0)
        if desktop is None:
            return None, None

        matches = []
        for index in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(index)
            if app is None:
                continue
            try:
                app_pid = app.get_process_id()
            except Exception:
                app_pid = 0
            if pid and app_pid == pid:
                matches.append(app)

        if not matches:
            wanted = {
                re.sub(r"[^a-z0-9]", "", text)
                for text in (
                    app_name(window),
                    safe_name(window.get("class")),
                    safe_name(window.get("initialClass")),
                )
                if text
            }
            wanted = {value for value in wanted if len(value) >= 3}
            for index in range(desktop.get_child_count()):
                app = desktop.get_child_at_index(index)
                if app is None:
                    continue
                name = re.sub(r"[^a-z0-9]", "", safe_name(app.get_name()).lower())
                if not name or len(name) < 3:
                    continue
                if any(name in value or value in name for value in wanted):
                    matches.append(app)
        return Atspi, (matches[0] if matches else None)
    except Exception:
        return None, None


def atspi_role_name(accessible):
    try:
        text = str(accessible.get_role_name() or "").strip().lower().replace("_", " ")
        if text.startswith("atspi role "):
            text = text[len("atspi role "):]
        if text:
            return text
    except Exception:
        pass
    try:
        role = accessible.get_role()
        text = str(getattr(role, "value_name", "") or "").strip().lower().replace("_", " ")
        if text.startswith("atspi role "):
            text = text[len("atspi role "):]
        return text
    except Exception:
        return ""


def atspi_name(accessible):
    try:
        name = accessible.get_name()
        return safe_name(name)
    except Exception:
        return ""


def atspi_accelerator(accessible):
    try:
        if hasattr(accessible, "get_key_binding"):
            return safe_name(accessible.get_key_binding())
    except Exception:
        pass
    return ""


def atspi_states_contain(accessible, state_name):
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        state = getattr(Atspi.StateType, state_name)
        states = accessible.get_state_set()
        if states is None:
            return None
        return bool(states.contains(state))
    except Exception:
        return None


def atspi_enabled(accessible):
    sensitive = atspi_states_contain(accessible, "SENSITIVE")
    if sensitive is None:
        return True
    return sensitive


def atspi_checked(accessible):
    result = atspi_states_contain(accessible, "CHECKED")
    return bool(result)


def atspi_attributes(accessible):
    try:
        attrs = accessible.get_attributes()
        if isinstance(attrs, dict):
            return {str(key): str(value) for key, value in attrs.items()}
    except Exception:
        pass
    return {}


def atspi_children(accessible):
    rows = []
    try:
        count = accessible.get_child_count()
    except Exception:
        count = 0
    for index in range(count):
        try:
            child = accessible.get_child_at_index(index)
            if child is not None:
                rows.append(child)
        except Exception:
            continue
    return rows


def atspi_item_role(role):
    return role in ("menu item", "check menu item", "radio menu item")


def atspi_role_matches(actual, wanted):
    actual = str(actual or "").lower()
    wanted = str(wanted or "").lower()
    if wanted == "menu item":
        return actual in ("menu item", "check menu item", "radio menu item")
    return actual == wanted


def atspi_has_popup(accessible):
    if atspi_states_contain(accessible, "HAS_POPUP"):
        return True
    attrs = atspi_attributes(accessible)
    haspopup = (attrs.get("haspopup") or "").strip().lower()
    return haspopup in ("menu", "true", "1")


def atspi_node_index(accessible):
    try:
        return int(accessible.get_index_in_parent())
    except Exception:
        pass
    try:
        parent = accessible.get_parent()
        target_path = str(getattr(accessible, "path", "") or "")
        target_name = atspi_name(accessible)
        target_role = atspi_role_name(accessible)
        for index, child in enumerate(atspi_children(parent)):
            if target_path and str(getattr(child, "path", "") or "") == target_path:
                return index
            if atspi_name(child) == target_name and atspi_role_name(child) == target_role:
                return index
    except Exception:
        pass
    return -1


def atspi_submenu_sibling(container, item):
    """Return the menu node immediately following *item*, open or empty."""
    try:
        children = atspi_children(container)
        index = atspi_node_index(item)
        if 0 <= index + 1 < len(children):
            sibling = children[index + 1]
            if atspi_role_name(sibling) == "menu":
                return sibling
    except Exception:
        pass
    return None


def atspi_child_submenu(container, item):
    sibling = atspi_submenu_sibling(container, item)
    if sibling is not None and atspi_node_child_count(sibling) > 0:
        return sibling
    return None


def atspi_wait_child_menu(container, item, timeout=0.45):
    """Wait until activating *item* inserts a sibling submenu after it.

    Chromium/Electron expose menu items only while the owning popup is open,
    and insert the popup as a sibling immediately following the item.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        submenu = atspi_child_submenu(container, item)
        if submenu is not None:
            return submenu
        time.sleep(0.015)
    return None


def atspi_open_submenu(container, item, attempts=3):
    """Open a Chromium submenu item, retrying while the parent popup settles."""
    submenu = atspi_child_submenu(container, item)
    if submenu is not None:
        return submenu
    for attempt in range(max(1, attempts)):
        if atspi_node_has_action(item):
            atspi_activate_node(item)
        submenu = atspi_wait_child_menu(container, item, 0.28)
        if submenu is not None:
            return submenu
        time.sleep(0.1 if attempt + 1 < attempts else 0.0)
    return None


def atspi_close_opened_submenu(container, item, timeout=0.32):
    """Close a submenu opened by activating *item* without using the keyboard."""
    if item is None:
        return False
    sibling = atspi_submenu_sibling(container, item)
    if sibling is None or atspi_node_child_count(sibling) == 0:
        return True
    if not atspi_node_has_action(item):
        return False
    atspi_activate_node(item)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sibling = atspi_submenu_sibling(container, item)
        if sibling is None or atspi_node_child_count(sibling) == 0:
            return True
        time.sleep(0.015)
    return False


ACCELERATOR_TOKEN = r"[A-Za-z0-9+=\[\]\\;',./`~-]+"
ACCELERATOR_MOD = r"(?:Ctrl|Shift|Alt|Super|Meta|Cmd|Command|Option|Win|Primary|Ctrl|⌘|⌥|⇧|⌃)"
ACCELERATOR_CHORD = r"(?:" + ACCELERATOR_MOD + r"\+)+" + ACCELERATOR_TOKEN
ACCELERATOR_SUFFIX_RE = re.compile(
    r"^(.*?)\s+(" + ACCELERATOR_CHORD + r"(?:\s+" + ACCELERATOR_CHORD + r")*|F\d{1,2}|" + ACCELERATOR_CHORD + r")$"
)
ACCELERATOR_TEXT_RE = re.compile(
    r"^(?:" + ACCELERATOR_CHORD + r"(?:\s+" + ACCELERATOR_CHORD + r")*|F\d{1,2})$"
)


def split_label_accelerator(name):
    text = safe_name(name).strip()
    if not text:
        return "", ""
    if "\t" in text:
        label, accel = text.rsplit("\t", 1)
        return label.strip(), accel.strip()
    match = ACCELERATOR_SUFFIX_RE.match(text)
    if match:
        label = match.group(1).strip()
        accel = match.group(2).strip()
        if label:
            return label, accel
    return text, ""


def looks_like_accelerator(text):
    return bool(ACCELERATOR_TEXT_RE.match(safe_name(text).strip()))


def atspi_split_name(accessible):
    raw = atspi_name(accessible)
    label, accel = split_label_accelerator(raw)
    return label, accel or atspi_accelerator(accessible)


def atspi_entry_label(accessible):
    role = atspi_role_name(accessible)
    if atspi_item_role(role):
        label, _ = atspi_split_name(accessible)
        return label
    return atspi_name(accessible)


def atspi_chromium_item_parts(accessible):
    """Extract label/accelerator from a Chromium/Electron menu item.

    Chromium exposes a menu item's name as "Label Ctrl+Shift+P" and also
    provides child nodes: a section/static with the label and a static with
    the accelerator. Prefer the structured children when present.
    """
    name = atspi_name(accessible)
    label = ""
    accel = ""
    children = atspi_children(accessible)
    for index, child in enumerate(children):
        role = atspi_role_name(child)
        child_name = atspi_name(child)
        if not child_name:
            continue
        if not label and role in ("section", "panel", "label"):
            label = child_name.split("\t")[0].strip()
            continue
        if not label and index == 0 and role == "static":
            label = child_name.split("\t")[0].strip()
            continue
        if not accel and role in ("static", "label") and looks_like_accelerator(child_name):
            accel = child_name
    if not label:
        label, parsed_accel = split_label_accelerator(name)
        if not accel:
            accel = parsed_accel
    elif not accel and name.startswith(label):
        tail = name[len(label):].strip()
        if tail and looks_like_accelerator(tail):
            accel = tail
    return label.strip(), accel.strip()


def atspi_path_entry(pid, dynamic, steps, mode=None):
    entry = {
        "provider": "atspi",
        "pid": int(pid or 0),
        "dynamic": bool(dynamic),
        "steps": list(steps),
    }
    if mode:
        entry["mode"] = mode
    return [entry]


def atspi_step_children(parent):
    """List children as flattened by atspi_menu_entries (transparent wrappers)."""
    rows = []
    for child in atspi_children(parent):
        role = atspi_role_name(child)
        if role == "popup menu" or (role == "menu" and not atspi_name(child)):
            rows.extend(atspi_step_children(child))
        else:
            rows.append(child)
    return rows


def atspi_find_child_step(parent, step, dynamic=False):
    wanted_label = safe_name(step.get("label", ""))
    wanted_role = step.get("role", "menu item")
    wanted_occurrence = int(step.get("occurrence", 0) or 0)
    occurrence = 0
    candidates = atspi_children(parent) if dynamic else atspi_step_children(parent)
    for child in candidates:
        role = atspi_role_name(child)
        if not atspi_role_matches(role, wanted_role):
            continue
        if dynamic and atspi_item_role(role):
            label, _ = atspi_chromium_item_parts(child)
        else:
            label = atspi_entry_label(child)
        if label != wanted_label:
            continue
        if occurrence == wanted_occurrence:
            return child
        occurrence += 1
    return None


def atspi_node_index(accessible):
    try:
        return int(accessible.get_index_in_parent())
    except Exception:
        pass
    try:
        parent = accessible.get_parent()
        target_path = str(getattr(accessible, "path", "") or "")
        target_name = atspi_name(accessible)
        target_role = atspi_role_name(accessible)
        for index, child in enumerate(atspi_children(parent)):
            if target_path and str(getattr(child, "path", "") or "") == target_path:
                return index
            if atspi_name(child) == target_name and atspi_role_name(child) == target_role:
                return index
    except Exception:
        pass
    return -1


def atspi_has_popup(accessible):
    if atspi_states_contain(accessible, "HAS_POPUP"):
        return True
    attrs = atspi_attributes(accessible)
    haspopup = (attrs.get("haspopup") or "").strip().lower()
    return haspopup in ("menu", "true", "1")


def atspi_activate_node(node):
    """Invoke the primary action of an accessible menu node."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            count = node.get_n_actions()
            names = []
            for index in range(count):
                try:
                    names.append(str(node.get_action_name(index) or "").lower())
                except Exception:
                    names.append("")
        for preferred in ("click", "press", "activate", "select", "toggle", "open"):
            for index, name in enumerate(names):
                if name == preferred:
                    try:
                        node.do_action(index)
                        return True
                    except Exception:
                        pass
        if names:
            try:
                node.do_action(0)
                return True
            except Exception:
                pass
    except Exception:
        pass
    try:
        action = node.get_action_iface()
        if action is not None and action.get_n_actions() > 0:
            action.do_action(0)
            return True
    except Exception:
        pass
    try:
        node.query_action().do_action(0)
        return True
    except Exception:
        return False


def atspi_wait_child_menu(container, item, timeout=0.45):
    """Wait until activating *item* inserts a sibling submenu after it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            children = atspi_children(container)
            index = atspi_node_index(item)
            if 0 <= index + 1 < len(children):
                sibling = children[index + 1]
                if atspi_role_name(sibling) == "menu" and atspi_node_child_count(sibling) > 0:
                    return sibling
        except Exception:
            pass
        time.sleep(0.015)
    return None


def atspi_activate_static(app, steps):
    """Activate using static AT-SPI path (non-dynamic menu tree)."""
    with atspi_interaction_lock:
        return _atspi_activate_static_locked(app, steps)


def atspi_ensure_menu_children(node, timeout=0.45):
    """Open a lazily populated menu node and wait for its accessible children."""
    if node is None:
        return False
    if atspi_children(node):
        return True
    if not atspi_node_has_action(node):
        return False
    if not atspi_activate_node(node):
        try:
            node.do_action(0)
        except Exception:
            return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if atspi_children(node):
            return True
        time.sleep(0.015)
    return bool(atspi_children(node))


def _atspi_activate_static_locked(app, steps):
    if not steps:
        return False
    menu_bar = atspi_find_menu_bar(app)
    if menu_bar is None:
        return False
    node = menu_bar
    opened_nodes = []
    for step in steps:
        child = atspi_find_child_step(node, step, dynamic=False)
        if child is None and atspi_role_name(node) == "menu":
            if atspi_ensure_menu_children(node):
                opened_nodes.append(node)
                child = atspi_find_child_step(node, step, dynamic=False)
        if child is None:
            for opened in reversed(opened_nodes):
                try:
                    if atspi_node_has_action(opened):
                        atspi_activate_node(opened)
                except Exception:
                    pass
                time.sleep(0.015)
            return False
        node = child
    return atspi_activate_node(node)


def atspi_activate_dynamic(app, steps):
    """Activate using dynamic Chromium/Electron lazy menu tree."""
    with atspi_interaction_lock:
        return _atspi_activate_dynamic_locked(app, steps)


def _atspi_activate_dynamic_locked(app, steps):
    if not steps:
        return False
    menu_bar = atspi_find_menu_bar(app)
    logical = atspi_chromium_logical_menu(menu_bar)
    if not atspi_chromium_top_items(logical):
        menu_bar, logical = atspi_prime_chromium(app)
        if not atspi_chromium_top_items(logical):
            return False
    top = atspi_find_child_step(logical, steps[0], dynamic=True)
    if top is None:
        menu_bar, logical = atspi_prime_chromium(app)
        top = atspi_find_child_step(logical, steps[0], dynamic=True)
    if top is None:
        return False

    popup = atspi_open_submenu(logical, top, attempts=3)
    if popup is None:
        return False
    time.sleep(0.12)

    container = popup
    remaining = steps[1:]
    if not remaining:
        return False
    for index, step in enumerate(remaining):
        item = atspi_find_child_step(container, step, dynamic=True)
        if item is None:
            return False
        if index == len(remaining) - 1:
            return atspi_activate_node(item)
        submenu = atspi_open_submenu(container, item, attempts=3)
        if submenu is None:
            return False
        container = submenu
        time.sleep(0.08)
    return False


def atspi_find_menu_bar(app):
    if app is None:
        return None

    fallback_parent = None
    stack = [(app, 0)]
    deadline = time.monotonic() + 1.5
    visited = 0
    while stack and visited < 4000:
        if time.monotonic() > deadline:
            break
        visited += 1
        node, depth = stack.pop()
        role = atspi_role_name(node).lower()
        if role in ("menu bar", "menubar"):
            return node
        if (
            fallback_parent is None
            and role == "menu"
            and atspi_name(node).lower() in ("file", "edit", "view", "window", "help")
        ):
            try:
                fallback_parent = node.get_parent()
            except Exception:
                fallback_parent = None
        if depth >= 30:
            continue
        # Web/document content can contain thousands of nodes and never holds
        # the application's menu bar; skip those subtrees while searching.
        if role in ("document web", "document frame"):
            continue
        for child in reversed(atspi_children(node)):
            child_role = atspi_role_name(child).lower()
            if child_role in ("document web", "document frame"):
                continue
            stack.append((child, depth + 1))
    return fallback_parent


def atspi_is_chromium_menu_bar(menu_bar):
    """Detect Chromium/Electron lazy menu bar (single "More" item wrapper)."""
    if menu_bar is None:
        return False
    children = atspi_children(menu_bar)
    if len(children) != 1:
        return False
    child = children[0]
    if not atspi_item_role(atspi_role_name(child)):
        return False
    # Qt's single top-level menu item wraps its entries in a "popup menu".
    for grandchild in atspi_children(child):
        if atspi_role_name(grandchild) == "popup menu":
            return False
    return True


def atspi_menu_entries(parent, parent_path, depth=0, pid=0, dynamic=False):
    entries = []
    counters = {}
    for child in atspi_children(parent):
        role = atspi_role_name(child).lower()
        if role in ("separator", "separator menu item"):
            entries.append({
                "label": "",
                "separator": True,
                "enabled": False,
                "checked": False,
                "accelerator": "",
                "path": [],
                "children": [],
            })
            continue
        if role == "popup menu":
            # Qt (and some other toolkits) wrap a menu item's entries in a
            # dedicated "popup menu" container node. Splice its items in.
            if depth < 10:
                entries.extend(atspi_menu_entries(child, parent_path, depth + 1, pid, dynamic))
            continue
        if role not in ("menu", "menu item", "check menu item", "radio menu item"):
            continue
        label, parsed_accel = split_label_accelerator(atspi_name(child))
        if role == "menu" and not label:
            # Toolkit popup wrapper with no name: splice its items into the parent.
            if depth < 10:
                entries.extend(atspi_menu_entries(child, parent_path, depth + 1, pid, dynamic))
            continue
        if not label:
            continue
        role_kind = "menu" if role == "menu" else "menu item"
        key = (role_kind, label.lower())
        occurrence = counters.get(key, 0)
        counters[key] = occurrence + 1
        step = {"role": role_kind, "label": label, "occurrence": occurrence}
        steps = list(parent_path) + [step]
        children = []
        if depth < 8:
            children = atspi_menu_entries(child, steps, depth + 1, pid, dynamic)
        entries.append({
            "label": label,
            "enabled": atspi_enabled(child),
            "checked": atspi_checked(child),
            "accelerator": atspi_accelerator(child) or parsed_accel,
            "path": atspi_path_entry(pid, dynamic, steps),
            "children": children,
        })
    return entries


def atspi_activate(app, path):
    if app is None or not path:
        return False
    menu_bar = atspi_find_menu_bar(app)
    if menu_bar is None:
        return False

    node = menu_bar
    for position in path:
        children = atspi_children(node)
        if position < 0 or position >= len(children):
            return False
        node = children[position]

    try:
        count = node.get_n_actions()
        if count > 0:
            node.do_action(0)
            return True
    except Exception:
        pass
    try:
        action = node.get_action_iface()
        if action is not None and action.get_n_actions() > 0:
            action.do_action(0)
            return True
    except Exception:
        pass
    try:
        node.query_action().do_action(0)
        return True
    except Exception:
        return False


def atspi_node_has_action(node):
    try:
        if node.get_n_actions() > 0:
            return True
    except Exception:
        pass
    try:
        action = node.get_action_iface()
        if action is not None and action.get_n_actions() > 0:
            return True
    except Exception:
        pass
    return False


def atspi_node_child_count(node):
    try:
        return int(node.get_child_count())
    except Exception:
        return 0


def atspi_populate_submenus(node, depth=0):
    """Open nested menu items while their parent popup is showing.

    Toolkits such as Firefox's XUL only build a menu's accessible children
    the first time that menu opens. Opening and closing them here fills the
    tree once; afterwards the menu keeps its children until the app exits.
    Returns True when at least one submenu had to be opened.
    """
    if depth > 2:
        return False
    did_open = False
    for child in atspi_children(node):
        if atspi_role_name(child) != "menu" or not atspi_name(child):
            continue
        if atspi_node_child_count(child) > 0 or not atspi_node_has_action(child):
            continue
        opened = False
        try:
            child.do_action(0)
            opened = True
            did_open = True
            time.sleep(0.04)
            atspi_populate_submenus(child, depth + 1)
        except Exception:
            pass
        if opened:
            try:
                child.do_action(0)
                time.sleep(0.015)
            except Exception:
                pass
    return did_open


def atspi_populate_menu_bar(menu_bar):
    """Populate lazy accessible menus; returns True if menus were opened."""
    did_open = False
    for top in atspi_children(menu_bar):
        if atspi_role_name(top) != "menu" or not atspi_name(top):
            continue
        direct_children = atspi_children(top)
        needs_open = not direct_children
        if not needs_open:
            for item in direct_children:
                if (
                    atspi_role_name(item) == "menu"
                    and atspi_name(item)
                    and atspi_node_child_count(item) == 0
                    and atspi_node_has_action(item)
                ):
                    needs_open = True
                    break
        if not needs_open or not atspi_node_has_action(top):
            continue
        opened = False
        try:
            top.do_action(0)
            opened = True
            did_open = True
            time.sleep(0.07)
            atspi_populate_submenus(top, 0)
        except Exception:
            pass
        if opened:
            try:
                top.do_action(0)
                time.sleep(0.02)
            except Exception:
                pass
    return did_open


def clear_atspi_cache():
    atspi_menu_cache.clear()


def atspi_chromium_logical_menu(menu_bar):
    """Return the logical menu node that represents the top‑level menu (e.g. File, Edit)."""
    if menu_bar is None:
        return None
    for child in atspi_children(menu_bar):
        if atspi_role_name(child) == "menu":
            return child
        if atspi_item_role(atspi_role_name(child)):
            for grandchild in atspi_children(child):
                if atspi_role_name(grandchild) == "menu":
                    return grandchild
    return None


def atspi_chromium_top_items(logical_menu):
    """List of top‑level menu items (the items that appear at the top of the menu bar)."""
    if logical_menu is None:
        return []
    return [c for c in atspi_children(logical_menu) if atspi_item_role(atspi_role_name(c))]


def window_is_focused_pid(pid):
    if not pid:
        return False
    window = hypr_active_window()
    if not window:
        return False
    return int(window.get("pid", 0) or 0) == int(pid or 0)


def atspi_prime_chromium(app, timeout=0.9):
    """Reveal Chromium/Electron's lazy menu model by issuing Alt+F (File) shortcut."""
    try:
        pid = app.get_process_id()
    except Exception:
        pid = 0
    menu_bar = atspi_find_menu_bar(app)
    if atspi_is_button_menu_bar(menu_bar):
        return menu_bar, None
    logical = atspi_chromium_logical_menu(menu_bar)
    if atspi_chromium_top_items(logical):
        return menu_bar, logical
    if not window_is_focused_pid(pid):
        return menu_bar, logical
    run_wtype(["-M", "alt", "-k", "f", "-m", "alt"], expected_pid=pid)
    sent_shortcut = True
    deadline = time.monotonic() + timeout
    next_web_check = 0.0
    while time.monotonic() < deadline:
        fresh = atspi_app_by_pid(pid) if pid else None
        if fresh is not None:
            app = fresh
        menu_bar = atspi_find_menu_bar(app)
        if atspi_is_button_menu_bar(menu_bar):
            return menu_bar, None
        logical = atspi_chromium_logical_menu(menu_bar)
        if atspi_chromium_top_items(logical):
            return menu_bar, logical
        now = time.monotonic()
        if now >= next_web_check:
            web_bar = atspi_find_web_menu_bar(app, budget=1200, timeout=0.22)
            if web_bar is not None:
                return web_bar, None
            next_web_check = now + 0.05
        time.sleep(0.025)
    if sent_shortcut and window_is_focused_pid(pid):
        # VS Code's hidden custom web menubar can take two presses to dismiss
        # (one for the open submenu, one to hide the menubar itself).
        fresh = atspi_app_by_pid(pid) if pid else app
        if fresh is not None:
            app = fresh
            menu_bar = atspi_find_menu_bar(app)
        for _ in range(2):
            if menu_bar is not None and not atspi_menu_bar_in_web(menu_bar):
                break
            if not window_is_focused_pid(pid):
                break
            run_wtype(["-k", "Escape"], expected_pid=pid)
            time.sleep(0.05)
    return menu_bar, logical


def atspi_chromium_parse_menu(menu_node, prefix_steps, depth, pid, deadline):
    entries = []
    if depth > 5 or time.monotonic() > deadline:
        return entries
    snapshot = [
        child for child in atspi_children(menu_node)
        if atspi_role_name(child) != "menu"
    ]
    counters = {}
    for child in snapshot:
        role = atspi_role_name(child)
        if role in ("separator", "separator menu item"):
            entries.append({
                "label": "",
                "separator": True,
                "enabled": False,
                "checked": False,
                "accelerator": "",
                "path": [],
                "children": [],
            })
            continue
        if role in ("section", "separator") and not atspi_name(child):
            entries.append({
                "label": "",
                "separator": True,
                "enabled": False,
                "checked": False,
                "accelerator": "",
                "path": [],
                "children": [],
            })
            continue
        if not atspi_item_role(role):
            continue
        label, accel = atspi_chromium_item_parts(child)
        if not label:
            continue
        key = label.lower()
        occurrence = counters.get(key, 0)
        counters[key] = occurrence + 1
        step = {"role": "menu item", "label": label, "occurrence": occurrence}
        steps = list(prefix_steps) + [step]
        item = {
            "label": label,
            "enabled": atspi_enabled(child),
            "checked": atspi_checked(child),
            "accelerator": accel,
            "path": atspi_path_entry(pid, True, steps),
            "children": [],
        }
        if atspi_has_popup(child) and depth < 5 and time.monotonic() < deadline:
            existing = atspi_submenu_sibling(menu_node, child)
            opened_here = existing is None or atspi_node_child_count(existing) == 0
            submenu = atspi_open_submenu(menu_node, child)
            if submenu is not None:
                item["children"] = atspi_chromium_parse_menu(
                    submenu, steps, depth + 1, pid, deadline
                )
                if opened_here:
                    atspi_close_opened_submenu(menu_node, child)
        entries.append(item)
    return entries


def _chromium_scrape(app, menu_bar, pid):
    deadline = time.monotonic() + 10.0
    logical = atspi_chromium_logical_menu(menu_bar)
    top_items = atspi_chromium_top_items(logical)
    if not top_items:
        menu_bar, logical = atspi_prime_chromium(app)
        fresh = atspi_app_by_pid(pid)
        if fresh is not None:
            app = fresh
        top_items = atspi_chromium_top_items(logical)
    if not top_items:
        return [], 0

    top_specs = []
    counters = {}
    for node in top_items:
        label, _ = atspi_chromium_item_parts(node)
        if not label:
            continue
        key = label.lower()
        occurrence = counters.get(key, 0)
        counters[key] = occurrence + 1
        top_specs.append((node, label, occurrence))

    menus = []
    for node, label, occurrence in top_specs:
        if time.monotonic() > deadline:
            break
        popup = atspi_submenu_sibling(logical, node)
        if popup is not None and atspi_node_child_count(popup) == 0:
            popup = None
        if popup is None:
            popup = atspi_open_submenu(logical, node, attempts=2)
        if popup is None:
            continue
        top_step = {"role": "menu item", "label": label, "occurrence": occurrence}
        try:
            entries = atspi_chromium_parse_menu(popup, [top_step], 0, pid, deadline)
        finally:
            if atspi_submenu_sibling(logical, node) is not None:
                atspi_close_opened_submenu(logical, node)
        if entries:
            top_path = atspi_path_entry(pid, True, [top_step])
            menus.append({
                "label": label,
                "enabled": True,
                "checked": False,
                "accelerator": "",
                "path": top_path,
                "children": entries,
            })
    return menus, len(top_specs)


def atspi_chromium_popup_open(app):
    if app is None:
        return False
    try:
        menu_bar = atspi_find_menu_bar(app)
        if menu_bar is None:
            return False
        logical = atspi_chromium_logical_menu(menu_bar)
        containers = [menu_bar]
        if logical is not None:
            containers.append(logical)
        for container in containers:
            for child in atspi_children(container):
                if (
                    atspi_role_name(child) == "menu"
                    and atspi_node_child_count(child) > 0
                ):
                    return True
                if atspi_item_role(atspi_role_name(child)):
                    for grandchild in atspi_children(child):
                        if (
                            atspi_role_name(grandchild) == "menu"
                            and atspi_node_child_count(grandchild) > 0
                        ):
                            return True
    except Exception:
        pass
    return False


def atspi_close_chromium_menus(app, pid):
    """Keyboard fallback for leftover Chromium menus, only while focused."""
    for _ in range(8):
        fresh = atspi_app_by_pid(pid) if pid else app
        if fresh is None or not atspi_chromium_popup_open(fresh):
            return True
        if not window_is_focused_pid(pid):
            return False
        run_wtype(["-k", "Escape"], expected_pid=pid)
        time.sleep(0.04)
    return not atspi_chromium_popup_open(atspi_app_by_pid(pid) or app)


def atspi_chromium_menus(app, menu_bar, pid):
    """Build real menus from Chromium/Electron's lazy accessible menu tree."""
    menus = []
    top_count = 0
    try:
        for attempt in range(2):
            if attempt:
                time.sleep(0.45)
                fresh = atspi_app_by_pid(pid)
                if fresh is not None:
                    app = fresh
                fresh_bar = atspi_find_menu_bar(app)
                if fresh_bar is None:
                    fresh_bar, _logical = atspi_prime_chromium(app)
                if fresh_bar is not None:
                    menu_bar = fresh_bar
                fresh = atspi_app_by_pid(pid)
                if fresh is not None:
                    app = fresh
                    menu_bar = atspi_find_menu_bar(app) or menu_bar
            menus, top_count = _chromium_scrape(app, menu_bar, pid)
            if menus and (top_count <= 1 or len(menus) >= top_count):
                break
            if window_is_focused_pid(pid) and atspi_chromium_popup_open(app):
                run_wtype(["-k", "Escape"], expected_pid=pid)
                time.sleep(0.08)
    finally:
        atspi_close_chromium_menus(atspi_app_by_pid(pid) or app, pid)
    return menus or None


def atspi_is_button_menu_bar(menu_bar):
    """Detect Electron's newer menu bar whose top entries are push buttons."""
    if menu_bar is None:
        return False
    children = atspi_children(menu_bar)
    if not children:
        return False
    has_action = False
    for child in children:
        role = atspi_role_name(child)
        if role not in ("button", "push button", "toggle button"):
            return False
        if not atspi_name(child):
            return False
        if atspi_has_popup(child) or atspi_node_has_action(child):
            has_action = True
    return has_action


def atspi_find_button_menu_bar(app):
    menu_bar = atspi_find_menu_bar(app)
    if menu_bar is not None and atspi_is_button_menu_bar(menu_bar):
        return menu_bar
    if app is None:
        return None
    stack = [(app, 0)]
    visited = 0
    while stack and visited < 800:
        node, depth = stack.pop()
        if node is None or depth > 12:
            continue
        visited += 1
        role = atspi_role_name(node)
        if role == "menu bar" and atspi_is_button_menu_bar(node):
            return node
        if role in ("document web", "document frame"):
            continue
        for child in reversed(atspi_children(node)):
            stack.append((child, depth + 1))
    return None


def atspi_electron_popup_roots(app):
    """Return [(frame, root menu)] for Electron's separate popup surfaces."""
    roots = []
    if app is None:
        return roots
    for frame in atspi_children(app):
        if atspi_role_name(frame) != "frame":
            continue
        found = []
        stack = [(frame, 0)]
        visited = 0
        while stack and visited < 300:
            node, depth = stack.pop()
            if node is None or depth > 10:
                continue
            visited += 1
            role = atspi_role_name(node)
            if role in ("document web", "document frame"):
                continue
            if role == "menu":
                found.append((depth, node))
                continue
            if depth < 10:
                for child in reversed(atspi_children(node)):
                    stack.append((child, depth + 1))
        if found:
            found.sort(key=lambda item: item[0])
            roots.append((frame, found[0][1]))
    return roots


def atspi_electron_popup_signatures(app):
    signatures = []
    for frame, menu in atspi_electron_popup_roots(app):
        children = atspi_children(menu)
        first = atspi_name(children[0]) if children else ""
        signatures.append((
            safe_name(atspi_name(frame)),
            safe_name(atspi_name(menu)),
            atspi_node_child_count(menu),
            safe_name(first),
        ))
    return signatures


def atspi_wait_electron_popup(pid, label, before_signatures, timeout=0.5):
    norm = normalize_menu_name(label)
    before = set(before_signatures or [])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app = atspi_app_by_pid(pid) if pid else None
        roots = atspi_electron_popup_roots(app)
        if roots:
            if norm:
                for frame, menu in reversed(roots):
                    if norm in (
                        normalize_menu_name(atspi_name(menu)),
                        normalize_menu_name(atspi_name(frame)),
                    ):
                        return menu
            for frame, menu in reversed(roots):
                children = atspi_children(menu)
                first = atspi_name(children[0]) if children else ""
                sig = (
                    safe_name(atspi_name(frame)),
                    safe_name(atspi_name(menu)),
                    atspi_node_child_count(menu),
                    safe_name(first),
                )
                if sig not in before:
                    return menu
            if len(roots) > len(before_signatures or []):
                return roots[-1][1]
        time.sleep(0.02)
    return None


def atspi_find_button_child(menu_bar, label, occurrence=0):
    wanted = normalize_menu_name(label)
    seen = 0
    for child in atspi_children(menu_bar):
        if atspi_role_name(child) not in ("button", "push button", "toggle button"):
            continue
        child_label = safe_name(atspi_name(child)).replace("&", "")
        if normalize_menu_name(child_label) != wanted:
            continue
        if seen == occurrence:
            return child
        seen += 1
    return None


def atspi_find_menu_child_step(parent, step):
    wanted_label = safe_name(step.get("label", ""))
    wanted_occurrence = int(step.get("occurrence", 0) or 0)
    occurrence = 0
    for child in atspi_children(parent):
        role = atspi_role_name(child)
        if role not in ("menu item", "check menu item", "radio menu item"):
            continue
        label, _ = atspi_chromium_item_parts(child)
        if label != wanted_label:
            continue
        if occurrence == wanted_occurrence:
            return child
        occurrence += 1
    return None


def atspi_electron_parse_menu(pid, menu_node, prefix_steps, depth, deadline):
    entries = []
    if depth > 5 or time.monotonic() > deadline:
        return entries
    snapshot = atspi_children(menu_node)
    counters = {}
    for child in snapshot:
        role = atspi_role_name(child)
        if role in ("separator", "separator menu item"):
            entries.append({
                "label": "",
                "separator": True,
                "enabled": False,
                "checked": False,
                "accelerator": "",
                "path": [],
                "children": [],
            })
            continue
        if role in ("section", "separator") and not atspi_name(child):
            entries.append({
                "label": "",
                "separator": True,
                "enabled": False,
                "checked": False,
                "accelerator": "",
                "path": [],
                "children": [],
            })
            continue
        if role not in ("menu item", "check menu item", "radio menu item"):
            continue
        label, accel = atspi_chromium_item_parts(child)
        if not label:
            continue
        key = label.lower()
        occurrence = counters.get(key, 0)
        counters[key] = occurrence + 1
        step = {"role": "menu item", "label": label, "occurrence": occurrence}
        steps = list(prefix_steps) + [step]
        item = {
            "label": label,
            "enabled": atspi_enabled(child),
            "checked": atspi_checked(child),
            "accelerator": accel,
            "path": atspi_path_entry(pid, True, steps, mode="electron_button_menus"),
            "children": [],
        }
        if atspi_has_popup(child) and depth < 5 and time.monotonic() < deadline:
            fresh = atspi_app_by_pid(pid)
            before = atspi_electron_popup_signatures(fresh)
            atspi_activate_node(child)
            submenu = atspi_wait_electron_popup(pid, label, before, 0.45)
            if submenu is not None:
                item["children"] = atspi_electron_parse_menu(
                    pid, submenu, steps, depth + 1, deadline
                )
        entries.append(item)
    return entries


def atspi_electron_popup_open(pid, fallback_app=None):
    app = atspi_app_by_pid(pid) if pid else fallback_app
    if app is None:
        app = fallback_app
    return bool(atspi_electron_popup_roots(app))


def atspi_close_electron_top(pid, label, occurrence=0, timeout=0.5):
    app = atspi_app_by_pid(pid)
    if app is None:
        return True
    if not atspi_electron_popup_roots(app):
        return True
    menu_bar = atspi_find_button_menu_bar(app)
    if menu_bar is None:
        return False
    button = atspi_find_button_child(menu_bar, label, occurrence)
    if button is None or not atspi_node_has_action(button):
        return False
    atspi_activate_node(button)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        fresh = atspi_app_by_pid(pid)
        if not atspi_electron_popup_roots(fresh):
            return True
        time.sleep(0.02)
    return False


def atspi_wait_electron_closed(pid, timeout=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not atspi_electron_popup_open(pid):
            return True
        time.sleep(0.02)
    return not atspi_electron_popup_open(pid)


def atspi_emergency_close_electron(pid):
    for _ in range(8):
        if not atspi_electron_popup_open(pid):
            return True
        if not window_is_focused_pid(pid):
            return False
        run_wtype(["-k", "Escape"], expected_pid=pid)
        time.sleep(0.04)
    return not atspi_electron_popup_open(pid)


def vscode_cache_identity(window):
    tokens = [
        token for token in vscode_family_tokens(window) if token
    ]
    for name in ("codium", "cursor", "windsurf", "code", "vscode"):
        if any(name in token for token in tokens):
            return name
    return ""


def vscode_app_version(window):
    pid = int(window.get("pid", 0) or 0)
    if pid <= 0:
        return ""
    try:
        exe = os.path.realpath(f"/proc/{pid}/exe")
    except Exception:
        return ""
    if not exe:
        return ""
    roots = [
        os.path.join(os.path.dirname(exe), "resources", "app", "package.json"),
        os.path.join(
            os.path.dirname(os.path.dirname(exe)),
            "resources",
            "app",
            "package.json",
        ),
    ]
    if "codium" in exe:
        roots.append("/opt/vscodium-bin/resources/app/package.json")
    for path in roots:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            version = str(data.get("version") or "")
            if version:
                return version
        except Exception:
            continue
    return ""


def vscode_config_stamp(window):
    settings = vscode_settings_paths(window)
    settings_path = settings[0] if settings else ""
    settings_mtime = 0.0
    if settings_path:
        try:
            settings_mtime = os.path.getmtime(settings_path)
        except Exception:
            settings_mtime = 0.0
    extensions_mtime = 0.0
    tokens = vscode_family_tokens(window)
    home = os.path.expanduser("~")
    candidates = []
    if any("codium" in token for token in tokens):
        candidates.extend([
            os.path.join(home, ".vscode-oss", "extensions", "extensions.json"),
        ])
    elif any("code" in token or "vscode" in token for token in tokens):
        candidates.extend([
            os.path.join(home, ".vscode", "extensions", "extensions.json"),
        ])
    for path in candidates:
        try:
            extensions_mtime = max(extensions_mtime, os.path.getmtime(path))
        except Exception:
            continue
    return {
        "settings_mtime": settings_mtime,
        "extensions_mtime": extensions_mtime,
    }


def load_web_menu_cache(window):
    identity = vscode_cache_identity(window)
    if not identity:
        return None
    with WEB_MENU_CACHE_LOCK:
        data = read_private_json(WEB_MENU_CACHE_PATH)
    if not isinstance(data, dict):
        return None
    record = data.get(identity)
    if not isinstance(record, dict):
        return None
    menus = record.get("menus")
    if not isinstance(menus, list) or not menus:
        return None
    version = vscode_app_version(window)
    saved_version = str(record.get("version") or "")
    if version and saved_version and version != saved_version:
        return None
    stamp = vscode_config_stamp(window)
    for key in ("extensions_mtime",):
        saved = record.get(key)
        if saved is not None and stamp.get(key) is not None:
            try:
                if abs(float(saved) - float(stamp[key])) > 1e-6:
                    return None
            except Exception:
                return None
    try:
        return copy.deepcopy(menus)
    except Exception:
        return None


def store_web_menu_cache(window, menus):
    identity = vscode_cache_identity(window)
    if not identity or not isinstance(menus, list) or not menus:
        return
    record = {
        "version": vscode_app_version(window),
        "saved": time.time(),
        "menus": copy.deepcopy(menus),
    }
    record.update(vscode_config_stamp(window))
    with WEB_MENU_CACHE_LOCK:
        data = read_private_json(WEB_MENU_CACHE_PATH)
        if not isinstance(data, dict):
            data = {}
        data[identity] = record
        write_private_json(WEB_MENU_CACHE_PATH, data)


def rewrite_menu_path_pid(menus, pid):
    """Point cached AT-SPI menu paths at the current window's process."""
    if not pid or not isinstance(menus, list):
        return menus

    def walk(items):
        for item in items:
            if not isinstance(item, dict):
                continue
            for entry in item.get("path") or []:
                if (
                    isinstance(entry, dict)
                    and entry.get("provider") == "atspi"
                ):
                    entry["pid"] = int(pid)
            walk(item.get("children"))

    walk(menus)
    return menus


def dynamic_menu_cache_identity(window):
    if not window:
        return ""
    tokens = vscode_family_tokens(window)
    name = ""
    for token in sorted(tokens):
        cleaned = re.sub(r"[^a-z0-9]+", "-", token.lower()).strip("-")
        if cleaned:
            name = cleaned
            break
    if not name:
        name = re.sub(
            r"[^a-z0-9]+", "-", safe_name(app_name(window)).lower()
        ).strip("-")
    pid = int(window.get("pid", 0) or 0)
    exe = ""
    if pid > 0:
        try:
            exe = os.path.realpath(f"/proc/{pid}/exe")
        except Exception:
            exe = ""
    basename = os.path.basename(exe).lower()
    if not name and not basename:
        return ""
    return f"{name}|{basename}"


def dynamic_menu_fingerprint(window):
    pid = int(window.get("pid", 0) or 0)
    exe = ""
    mtime = 0.0
    size = 0
    if pid > 0:
        try:
            exe = os.path.realpath(f"/proc/{pid}/exe")
        except Exception:
            exe = ""
    if exe:
        try:
            info = os.stat(exe)
            mtime = round(info.st_mtime, 3)
            size = int(info.st_size)
        except Exception:
            pass
    version = ""
    if exe:
        roots = [
            os.path.join(
                os.path.dirname(exe), "resources", "app", "package.json"
            ),
            os.path.join(
                os.path.dirname(os.path.dirname(exe)),
                "resources",
                "app",
                "package.json",
            ),
        ]
        for path in roots:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                version = str(data.get("version") or "")
                if version:
                    break
            except Exception:
                continue
    if not version and exe:
        ini_path = os.path.join(os.path.dirname(exe), "application.ini")
        try:
            parser = configparser.ConfigParser(interpolation=None)
            parser.read(ini_path, encoding="utf-8")
            version = str(parser.get("App", "Version", fallback="") or "")
        except Exception:
            version = ""
    return {
        "version": version,
        "exe_mtime": mtime,
        "exe_size": size,
    }


def load_dynamic_menu_cache(window):
    identity = dynamic_menu_cache_identity(window)
    if not identity:
        return None
    with WEB_MENU_CACHE_LOCK:
        data = read_private_json(DYNAMIC_MENU_CACHE_PATH)
    if not isinstance(data, dict):
        return None
    record = data.get(identity)
    if not isinstance(record, dict):
        return None
    menus = record.get("menus")
    if not isinstance(menus, list) or not menus:
        return None
    stamp = dynamic_menu_fingerprint(window)
    saved_version = str(record.get("version") or "")
    version = str(stamp.get("version") or "")
    if saved_version or version:
        if saved_version != version:
            return None
    else:
        saved_mtime = record.get("exe_mtime")
        saved_size = record.get("exe_size")
        if saved_mtime is not None:
            try:
                if abs(float(saved_mtime) - float(stamp.get("exe_mtime", 0.0))) > 1e-3:
                    return None
            except Exception:
                return None
        if saved_size is not None:
            try:
                if int(saved_size) != int(stamp.get("exe_size", 0)):
                    return None
            except Exception:
                return None
    try:
        return copy.deepcopy(menus)
    except Exception:
        return None


def store_dynamic_menu_cache(window, menus):
    identity = dynamic_menu_cache_identity(window)
    if not identity or not isinstance(menus, list) or not menus:
        return
    record = {
        "saved": time.time(),
        "menus": copy.deepcopy(menus),
    }
    record.update(dynamic_menu_fingerprint(window))
    with WEB_MENU_CACHE_LOCK:
        data = read_private_json(DYNAMIC_MENU_CACHE_PATH)
        if not isinstance(data, dict):
            data = {}
        data[identity] = record
        write_private_json(DYNAMIC_MENU_CACHE_PATH, data)


def atspi_button_menus(app, menu_bar, pid):
    """Build menus for Electron's button-based native menu bar."""
    deadline = time.monotonic() + 8.0
    top_specs = []
    counters = {}
    for button in atspi_children(menu_bar):
        if atspi_role_name(button) not in ("button", "push button", "toggle button"):
            continue
        label = safe_name(atspi_name(button)).replace("&", "")
        if not label:
            continue
        key = label.lower()
        occurrence = counters.get(key, 0)
        counters[key] = occurrence + 1
        top_specs.append((label, occurrence))
    if not top_specs:
        return None

    menus = []
    handled = set()
    current_top = None

    def add_top_menu(label, occurrence, entries):
        if not entries:
            return
        top_step = {"role": "menu item", "label": label, "occurrence": occurrence}
        menus.append({
            "label": label,
            "enabled": True,
            "checked": False,
            "accelerator": "",
            "path": atspi_path_entry(
                pid, True, [top_step], mode="electron_button_menus"
            ),
            "children": entries,
        })

    try:
        existing = atspi_electron_popup_roots(app)
        if existing:
            root_menu = existing[0][1]
            root_label = (
                safe_name(atspi_name(root_menu)).replace("&", "")
                or safe_name(atspi_name(existing[0][0])).replace("&", "")
            )
            open_index = None
            if root_label:
                norm = normalize_menu_name(root_label)
                for idx, (label, _occurrence) in enumerate(top_specs):
                    if normalize_menu_name(label) == norm:
                        open_index = idx
                        break
            if open_index is None:
                for idx, (label, _occurrence) in enumerate(top_specs):
                    if normalize_menu_name(label) == "file":
                        open_index = idx
                        break
            if open_index is None:
                open_index = 0
            label, occurrence = top_specs[open_index]
            current_top = (label, occurrence)
            top_step = {"role": "menu item", "label": label, "occurrence": occurrence}
            entries = atspi_electron_parse_menu(
                pid, root_menu, [top_step], 0, deadline
            )
            add_top_menu(label, occurrence, entries)
            handled.add(open_index)
            if not atspi_close_electron_top(pid, label, occurrence):
                atspi_emergency_close_electron(pid)
            current_top = None

        for idx, (label, occurrence) in enumerate(top_specs):
            if idx in handled or time.monotonic() > deadline:
                continue
            app_now = atspi_app_by_pid(pid) or app
            menu_bar_now = atspi_find_button_menu_bar(app_now)
            if menu_bar_now is None:
                break
            button = atspi_find_button_child(menu_bar_now, label, occurrence)
            if button is None or not atspi_node_has_action(button):
                continue
            before = atspi_electron_popup_signatures(app_now)
            current_top = (label, occurrence)
            if not atspi_activate_node(button):
                current_top = None
                continue
            root_menu = atspi_wait_electron_popup(pid, label, before, 0.5)
            if root_menu is not None:
                top_step = {
                    "role": "menu item",
                    "label": label,
                    "occurrence": occurrence,
                }
                entries = atspi_electron_parse_menu(
                    pid, root_menu, [top_step], 0, deadline
                )
                add_top_menu(label, occurrence, entries)
                if not atspi_close_electron_top(pid, label, occurrence):
                    atspi_emergency_close_electron(pid)
            current_top = None
    finally:
        if atspi_electron_popup_open(pid, app):
            if current_top is not None:
                atspi_close_electron_top(pid, current_top[0], current_top[1])
            if atspi_electron_popup_open(pid, app):
                atspi_emergency_close_electron(pid)
    return menus or None


def atspi_activate_button_menus(app, steps):
    with atspi_interaction_lock:
        return _atspi_activate_button_menus_locked(app, steps)


def _atspi_activate_button_menus_locked(app, steps):
    if not steps:
        return False
    pid = app.get_process_id()
    menu_bar = atspi_find_button_menu_bar(app)
    if menu_bar is None:
        return False
    top_label = safe_name(steps[0].get("label", "")).replace("&", "")
    top_occurrence = int(steps[0].get("occurrence", 0) or 0)
    button = atspi_find_button_child(menu_bar, top_label, top_occurrence)
    if button is None or not atspi_node_has_action(button):
        return False
    before = atspi_electron_popup_signatures(app)
    if not atspi_activate_node(button):
        return False
    root_menu = atspi_wait_electron_popup(pid, top_label, before, 0.5)
    if root_menu is None:
        return False
    try:
        remaining = [step for step in steps[1:] if isinstance(step, dict)]
        if not remaining:
            return False
        container = root_menu
        for index, step in enumerate(remaining):
            item = atspi_find_menu_child_step(container, step)
            if item is None:
                return False
            if index == len(remaining) - 1:
                ok = atspi_activate_node(item)
                atspi_wait_electron_closed(pid, 0.2)
                return bool(ok)
            before = atspi_electron_popup_signatures(atspi_app_by_pid(pid))
            if not atspi_activate_node(item):
                return False
            submenu = atspi_wait_electron_popup(
                pid, step.get("label", ""), before, 0.5
            )
            if submenu is None:
                return False
            container = submenu
        return False
    finally:
        if atspi_electron_popup_open(pid):
            if not atspi_close_electron_top(pid, top_label, top_occurrence):
                atspi_emergency_close_electron(pid)


def atspi_web_menu_bar_valid(menu_bar):
    if menu_bar is None:
        return False
    children = atspi_children(menu_bar)
    if not children:
        return False
    items = []
    for child in children:
        role = atspi_role_name(child)
        if not atspi_item_role(role):
            return False
        if atspi_name(child):
            items.append(child)
    return bool(items)


def atspi_find_web_menu_bar(app, budget=1200, timeout=0.25):
    """Locate a web-rendered application menu bar (VS Code custom menubar)."""
    if app is None:
        return None
    deadline = time.monotonic() + timeout
    visited = 0
    stack = [(app, 0, False)]
    while stack and visited < budget and time.monotonic() < deadline:
        node, depth, in_web = stack.pop()
        if node is None or depth > 40:
            continue
        visited += 1
        role = atspi_role_name(node)
        if role in ("document web", "document frame"):
            in_web = True
        if in_web and role == "menu bar" and atspi_web_menu_bar_valid(node):
            return node
        if depth >= 40:
            continue
        for child in reversed(atspi_children(node)):
            stack.append((child, depth + 1, in_web))
    return None


def atspi_menu_bar_in_web(menu_bar):
    if menu_bar is None:
        return False
    node = menu_bar
    for _ in range(40):
        try:
            parent = node.get_parent()
        except Exception:
            return False
        if parent is None:
            return False
        role = atspi_role_name(parent)
        if role in ("document web", "document frame"):
            return True
        node = parent
    return False


def atspi_web_find_child_menu(container, item):
    try:
        for child in atspi_children(item):
            if (
                atspi_role_name(child) == "menu"
                and atspi_node_child_count(child) > 0
            ):
                return child
    except Exception:
        pass
    return atspi_child_submenu(container, item)


def atspi_web_wait_child_menu(container, item, timeout=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        submenu = atspi_web_find_child_menu(container, item)
        if submenu is not None:
            return submenu
        time.sleep(0.01)
    return None


def atspi_web_open_submenu(container, item, attempts=2):
    submenu = atspi_web_find_child_menu(container, item)
    if submenu is not None:
        return submenu
    for attempt in range(max(1, attempts)):
        if atspi_node_has_action(item):
            atspi_activate_node(item)
        submenu = atspi_web_wait_child_menu(container, item, 0.16)
        if submenu is not None:
            return submenu
        if attempt + 1 < attempts:
            time.sleep(0.04)
    return None


def atspi_web_menu_structure(menu_bar, open_wrapper=True):
    """Return (container, top_items, wrapper_item) for a web menubar."""
    if menu_bar is None:
        return None, [], None
    children = atspi_children(menu_bar)
    if (
        len(children) == 1
        and normalize_menu_name(atspi_name(children[0])) == "application menu"
    ):
        wrapper = children[0]
        popup = atspi_web_find_child_menu(menu_bar, wrapper)
        if popup is None and open_wrapper:
            popup = atspi_web_open_submenu(menu_bar, wrapper, attempts=2)
        if popup is None:
            return None, [], wrapper
        top_items = [
            child for child in atspi_children(popup)
            if atspi_item_role(atspi_role_name(child)) and atspi_name(child)
        ]
        return popup, top_items, wrapper
    top_items = [
        child for child in children
        if atspi_item_role(atspi_role_name(child)) and atspi_name(child)
    ]
    return menu_bar, top_items, None


def atspi_web_item_label(item):
    label, _ = atspi_chromium_item_parts(item)
    if label:
        return label
    return atspi_name(item)


def atspi_web_parse_menu(pid, menu_node, prefix_steps, depth, deadline):
    entries = []
    if depth > 5 or time.monotonic() > deadline:
        return entries
    snapshot = atspi_children(menu_node)
    counters = {}
    for child in snapshot:
        if time.monotonic() > deadline:
            break
        role = atspi_role_name(child)
        if role in ("separator", "separator menu item"):
            entries.append({
                "label": "",
                "separator": True,
                "enabled": False,
                "checked": False,
                "accelerator": "",
                "path": [],
                "children": [],
            })
            continue
        if role in ("section", "separator") and not atspi_name(child):
            entries.append({
                "label": "",
                "separator": True,
                "enabled": False,
                "checked": False,
                "accelerator": "",
                "path": [],
                "children": [],
            })
            continue
        if role not in ("menu item", "check menu item", "radio menu item"):
            continue
        label, accel = atspi_chromium_item_parts(child)
        if not label:
            continue
        key = label.lower()
        occurrence = counters.get(key, 0)
        counters[key] = occurrence + 1
        step = {"role": "menu item", "label": label, "occurrence": occurrence}
        steps = list(prefix_steps) + [step]
        item = {
            "label": label,
            "enabled": atspi_enabled(child),
            "checked": atspi_checked(child),
            "accelerator": accel,
            "path": atspi_path_entry(
                pid, True, steps, mode="web_dom_menubar"
            ),
            "children": [],
        }
        if (
            atspi_has_popup(child)
            and depth < 5
            and time.monotonic() < deadline
        ):
            submenu = atspi_web_open_submenu(menu_node, child, attempts=2)
            if submenu is not None:
                item["children"] = atspi_web_parse_menu(
                    pid, submenu, steps, depth + 1, deadline
                )
        entries.append(item)
    return entries


def atspi_find_top_item(menu_bar, label, occurrence=0):
    wanted = safe_name(label)
    wanted_occ = int(occurrence or 0)
    seen = 0
    for child in atspi_children(menu_bar):
        if not atspi_item_role(atspi_role_name(child)):
            continue
        child_label = safe_name(atspi_web_item_label(child)).replace("&", "")
        if child_label != wanted:
            continue
        if seen == wanted_occ:
            return child
        seen += 1
    return None


def atspi_close_web_menubar(pid, last_top=None, wrapper=None, app=None):
    """Dismiss VS Code's custom web menu bar without leaving it visible."""
    def bar_present():
        fresh = atspi_app_by_pid(pid) if pid else app
        if fresh is None:
            return None, None
        menu_bar = atspi_find_web_menu_bar(fresh, budget=600, timeout=0.12)
        return fresh, menu_bar

    fresh, menu_bar = bar_present()
    if menu_bar is None:
        return True
    try:
        if wrapper is not None:
            children = atspi_children(menu_bar)
            if len(children) == 1:
                atspi_activate_node(children[0])
        elif last_top is not None:
            label, occurrence = last_top
            item = atspi_find_top_item(menu_bar, label, occurrence)
            if item is not None and atspi_node_has_action(item):
                atspi_activate_node(item)
    except Exception:
        pass
    deadline = time.monotonic() + 0.35
    while time.monotonic() < deadline:
        _fresh, menu_bar = bar_present()
        if menu_bar is None:
            return True
        time.sleep(0.025)
    # Keyboard fallback is only used while this exact window is focused and
    # only when the web menubar is still visibly exposed.
    for _ in range(3):
        fresh, menu_bar = bar_present()
        if menu_bar is None:
            return True
        if not window_is_focused_pid(pid):
            return False
        run_wtype(["-k", "Escape"], expected_pid=pid)
        time.sleep(0.05)
    _fresh, menu_bar = bar_present()
    return menu_bar is None


def atspi_web_menus(app, menu_bar, pid):
    deadline = time.monotonic() + 8.0
    menus = []
    last_top = None
    wrapper = None
    try:
        root_container, top_items, wrapper = atspi_web_menu_structure(
            menu_bar, open_wrapper=True
        )
        if root_container is None:
            return None
        counters = {}
        for item in top_items:
            if time.monotonic() > deadline:
                break
            label = safe_name(atspi_web_item_label(item)).replace("&", "")
            if not label:
                continue
            key = label.lower()
            occurrence = counters.get(key, 0)
            counters[key] = occurrence + 1
            popup = atspi_web_find_child_menu(root_container, item)
            if popup is None:
                popup = atspi_web_open_submenu(
                    root_container, item, attempts=2
                )
            if popup is None:
                continue
            last_top = (label, occurrence)
            top_step = {
                "role": "menu item",
                "label": label,
                "occurrence": occurrence,
            }
            entries = atspi_web_parse_menu(
                pid, popup, [top_step], 0, deadline
            )
            if not entries:
                continue
            menus.append({
                "label": label,
                "enabled": True,
                "checked": False,
                "accelerator": "",
                "path": atspi_path_entry(
                    pid, True, [top_step], mode="web_dom_menubar"
                ),
                "children": entries,
            })
    finally:
        atspi_close_web_menubar(
            pid, last_top=last_top, wrapper=wrapper, app=app
        )
    return menus or None


def atspi_activate_web_menus(app, steps):
    with atspi_interaction_lock:
        return _atspi_activate_web_menus_locked(app, steps)


def _atspi_activate_web_menus_locked(app, steps):
    if not steps:
        return False
    pid = app.get_process_id()
    menu_bar = atspi_find_web_menu_bar(app, budget=900, timeout=0.2)
    if menu_bar is None:
        menu_bar, _logical = atspi_prime_chromium(app)
        fresh = atspi_app_by_pid(pid)
        if fresh is not None:
            app = fresh
        menu_bar = (
            menu_bar if atspi_menu_bar_in_web(menu_bar) else None
        ) or atspi_find_web_menu_bar(app, budget=900, timeout=0.2)
    if menu_bar is None:
        return False
    top_label = safe_name(steps[0].get("label", "")).replace("&", "")
    top_occurrence = int(steps[0].get("occurrence", 0) or 0)
    last_top = (top_label, top_occurrence)
    wrapper = None
    try:
        root_container, top_items, wrapper = atspi_web_menu_structure(
            menu_bar, open_wrapper=True
        )
        if root_container is None:
            return False
        top_item = None
        seen = 0
        for item in top_items:
            label = safe_name(atspi_web_item_label(item)).replace("&", "")
            if label != top_label:
                continue
            if seen == top_occurrence:
                top_item = item
                break
            seen += 1
        if top_item is None:
            return False
        remaining = [step for step in steps[1:] if isinstance(step, dict)]
        if not remaining:
            return False
        container = atspi_web_open_submenu(
            root_container, top_item, attempts=3
        )
        if container is None:
            return False
        for index, step in enumerate(remaining):
            item = atspi_find_child_step(container, step, dynamic=True)
            if item is None:
                return False
            if index == len(remaining) - 1:
                ok = atspi_activate_node(item)
                # VS Code's web menubar uses the AT-SPI "select" action to
                # focus a leaf item; Return activates the focused command.
                time.sleep(0.05)
                if ok and window_is_focused_pid(pid):
                    run_wtype(["-k", "Return"], expected_pid=pid)
                    ok = True
                deadline = time.monotonic() + 0.4
                while time.monotonic() < deadline:
                    fresh = atspi_app_by_pid(pid)
                    if fresh is None or atspi_find_web_menu_bar(
                        fresh, budget=600, timeout=0.1
                    ) is None:
                        break
                    time.sleep(0.03)
                # Let the selected command's UI settle before the finally
                # block checks whether any menu bar teardown is still needed.
                time.sleep(0.12)
                return bool(ok)
            submenu = atspi_web_open_submenu(
                container, item, attempts=3
            )
            if submenu is None:
                return False
            container = submenu
        return False
    finally:
        atspi_close_web_menubar(
            pid, last_top=last_top, wrapper=wrapper, app=app
        )


def child_process_ids(pid):
    try:
        with open(f"/proc/{pid}/task/{pid}/children", "r", encoding="utf-8") as handle:
            return [int(item) for item in handle.read().split() if item.isdigit()]
    except Exception:
        return []


def process_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return handle.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except Exception:
        return ""


def is_chromium_electron_process(pid):
    """Detect Electron/Chromium without relying on app names."""
    if not pid:
        return False
    if "--type=" in process_cmdline(pid):
        return True
    for child in child_process_ids(pid):
        if "--type=" in process_cmdline(child):
            return True
        for grandchild in child_process_ids(child):
            if "--type=" in process_cmdline(grandchild):
                return True
    return False


def atspi_menus(window, allow_prime=True):
    with atspi_interaction_lock:
        return _atspi_menus_locked(window, allow_prime=allow_prime)


def _atspi_menus_locked(window, allow_prime=True):
    Atspi, app = atspi_app(window)
    if Atspi is None or app is None:
        return None
    pid = int(window.get("pid", 0) or 0)
    cache_key = window_cache_key(window) or (pid, "")
    now = time.monotonic()
    cached = atspi_menu_cache.get(cache_key)
    if cached:
        dynamic = bool(cached[2])
        # Dynamic Chromium/Electron menus may require opening a native menu to
        # populate. Keep them for the lifetime of the window so switching
        # workspaces never re-primes or flashes that menu again.
        if dynamic or now - cached[0] < ATSPI_STATIC_TTL:
            return (app, cached[1])

    menu_bar = atspi_find_menu_bar(app)
    prime_attempted = False
    if menu_bar is None:
        if is_chromium_electron_process(pid):
            cached = load_web_menu_cache(window)
            if cached is None:
                cached = load_dynamic_menu_cache(window)
            if cached:
                rewrite_menu_path_pid(cached, pid)
                chromium_prime_failures.pop(cache_key, None)
                atspi_menu_cache[cache_key] = (now, cached, True)
                return (app, cached)
            if allow_prime:
                last_failed = chromium_prime_failures.get(cache_key, 0.0)
                if now - last_failed >= 20.0:
                    prime_attempted = True
                    menu_bar, _logical = atspi_prime_chromium(app)
                    fresh = atspi_app_by_pid(pid)
                    if fresh is not None:
                        app = fresh
                    menu_bar = menu_bar or atspi_find_menu_bar(app)
        if menu_bar is None:
            if prime_attempted:
                chromium_prime_failures[cache_key] = time.monotonic()
            return None

    web_bar = atspi_menu_bar_in_web(menu_bar)
    button_bar = atspi_is_button_menu_bar(menu_bar)
    dynamic = atspi_is_chromium_menu_bar(menu_bar) or button_bar or web_bar
    static_lazy = False
    if dynamic:
        cached = (
            load_web_menu_cache(window)
            if web_bar
            else load_dynamic_menu_cache(window)
        )
        if cached:
            rewrite_menu_path_pid(cached, pid)
            chromium_prime_failures.pop(cache_key, None)
            atspi_menu_cache[cache_key] = (time.monotonic(), cached, True)
            return (app, cached)
        if web_bar:
            menus = atspi_web_menus(app, menu_bar, pid)
        elif button_bar:
            menus = atspi_button_menus(app, menu_bar, pid)
        else:
            menus = atspi_chromium_menus(app, menu_bar, pid)
    else:
        cached = load_dynamic_menu_cache(window)
        if cached:
            rewrite_menu_path_pid(cached, pid)
            chromium_prime_failures.pop(cache_key, None)
            atspi_menu_cache[cache_key] = (time.monotonic(), cached, True)
            return (app, cached)
        static_lazy = bool(atspi_populate_menu_bar(menu_bar))
        menus = [
            entry for entry in atspi_menu_entries(menu_bar, [], 0, pid, dynamic)
            if entry.get("children")
        ]
    if not menus:
        if prime_attempted:
            chromium_prime_failures[cache_key] = time.monotonic()
        return None
    chromium_prime_failures.pop(cache_key, None)
    if web_bar:
        store_web_menu_cache(window, menus)
    elif dynamic or static_lazy:
        store_dynamic_menu_cache(window, menus)
    atspi_menu_cache[cache_key] = (time.monotonic(), menus, dynamic)
    return (app, menus)


def get_session_bus():
    try:
        import gi
        gi.require_version("GLib", "2.0")
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return bus, GLib
    except Exception:
        return None, None


A11Y_EVENT = "object:state-changed:focused"


def a11y_bus_address(bus, Gio):
    address = os.environ.get("AT_SPI_BUS_ADDRESS")
    if address:
        return address
    try:
        reply = bus.call_sync(
            "org.a11y.Bus",
            "/org/a11y/bus",
            "org.a11y.Bus",
            "GetAddress",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        return reply.unpack()[0]
    except Exception:
        return None


def enable_atspi(force=False):
    """Register an AT-SPI event listener so apps expose their menu trees.

    at-spi2-core >= 2.62 only turns on app accessibility bridges (Qt,
    Electron, GTK4) while a client is registered for accessibility events.
    This is the same mechanism a screen reader uses. Safe to call repeatedly.
    """
    global a11y_connection
    try:
        import gi
        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        bus, _ = get_session_bus()
        if bus is None:
            return False
        if a11y_connection is not None and a11y_connection.is_closed():
            a11y_connection = None
        if a11y_connection is None:
            address = a11y_bus_address(bus, Gio)
            if not address:
                return False
            a11y_connection = Gio.DBusConnection.new_for_address_sync(
                address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None,
                None,
            )
        a11y_connection.call_sync(
            "org.a11y.atspi.Registry",
            "/org/a11y/atspi/registry",
            "org.a11y.atspi.Registry",
            "RegisterEvent",
            GLib.Variant("(sass)", (A11Y_EVENT, [], a11y_connection.get_unique_name())),
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        return True
    except Exception:
        a11y_connection = None
        return False


def force_a11y_enabled():
    """Best-effort org.a11y.Status.IsEnabled = true on the session bus."""
    try:
        import gi
        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        bus, _ = get_session_bus()
        if bus is None:
            return False
        bus.call_sync(
            "org.a11y.Bus",
            "/org/a11y/bus",
            "org.freedesktop.DBus.Properties",
            "Set",
            GLib.Variant("(ssv)", ("org.a11y.Status", "IsEnabled", GLib.Variant("b", True))),
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        return True
    except Exception:
        return False


def dbus_owner_pid(bus, name):
    try:
        import gi
        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        owner = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetNameOwner",
            GLib.Variant("(s)", (name,)),
            GLib.VariantType("(s)",),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        ).unpack()[0]
        pid = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            GLib.Variant("(s)", (owner,)),
            GLib.VariantType("(u)",),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        ).unpack()[0]
        return owner, int(pid)
    except Exception:
        return None, 0


def session_bus_names_for_pid(pid):
    """Return [(well_known_name, owner_connection, pid)] for *pid*.

    Uses `busctl --user list` when available because it returns the whole
    name-to-pid table in a single call (a few ms) instead of two D-Bus
    round-trips per name (~1.5 s for a busy session bus). Returns None when
    busctl is unavailable so callers can fall back to scanning ListNames.
    """
    if int(pid or 0) <= 0:
        return []
    try:
        output = subprocess.check_output(
            ["busctl", "--user", "list", "--no-legend", "--json=short"],
            text=True,
            timeout=1.5,
            stderr=subprocess.DEVNULL,
        )
        rows = json.loads(output)
    except Exception:
        return None
    by_connection = {}
    for row in rows or []:
        try:
            if int(row.get("pid") or 0) != int(pid):
                continue
        except Exception:
            continue
        name = str(row.get("name") or "")
        if not name:
            continue
        connection = str(row.get("connection") or name)
        # Keep one entry per connection, preferring the well-known name over
        # the unique :1.x name so activation paths stay readable.
        existing = by_connection.get(connection)
        if existing is None or (existing[0].startswith(":") and not name.startswith(":")):
            by_connection[connection] = (name, connection, int(pid))
    return sorted(
        by_connection.values(),
        key=lambda item: (item[0].startswith(":"), item[0]),
    )


def dbus_introspect_paths(bus, name, owner, deadline=None):
    import gi
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib

    candidates = {
        "/": True,
        "/MenuBar": True,
        "/Menus": True,
        "/com/canonical/menu/0": True,
        "/com/canonical/menu/1": True,
        "/org/ayatana/menu/1": True,
    }

    found = set()
    if deadline is None:
        deadline = time.monotonic() + 0.22
    queue = [(path, 0) for path in candidates]
    seen = set()
    while queue and len(seen) < 18 and time.monotonic() < deadline:
        path, depth = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        remaining_ms = max(20, min(50, int((deadline - time.monotonic()) * 1000)))
        try:
            xml = bus.call_sync(
                owner,
                path,
                "org.freedesktop.DBus.Introspectable",
                "Introspect",
                None,
                GLib.VariantType("(s)",),
                Gio.DBusCallFlags.NONE,
                remaining_ms,
                None,
            ).unpack()[0]
            root = ElementTree.fromstring(xml)
            if any(
                node.get("name") == "com.canonical.dbusmenu"
                for node in root.findall("./interface")
            ):
                found.add(path)
                continue
            if depth >= 2:
                continue
            for node in root.findall("./node"):
                child_name = node.get("name")
                if child_name and "/" not in child_name:
                    child_path = (path.rstrip("/") + "/" + child_name) or "/"
                    queue.append((child_path, depth + 1))
        except Exception:
            continue
    return found


def dbus_layout_menus(bus, owner, path):
    import gi
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib

    try:
        result = bus.call_sync(
            owner,
            path,
            "com.canonical.dbusmenu",
            "GetLayout",
            GLib.Variant("(iias)", (0, 8, [])),
            GLib.VariantType("(u(ia{sv}av))"),
            Gio.DBusCallFlags.NONE,
            250,
            None,
        )
    except Exception:
        return None

    try:
        unpacked = result.unpack()
        item = unpacked[1]
    except Exception:
        return None

    def parse_item(value, depth=0):
        if depth > 8:
            return None
        try:
            item_id, properties, raw_children = value.unpack()
            properties = dict(properties)
        except Exception:
            try:
                item_id, properties, raw_children = value
            except Exception:
                return None

        label = safe_name(
            properties.get("label")
            or properties.get("title")
            or properties.get("Name")
            or ""
        )
        enabled = properties.get("enabled", True) is not False
        toggle_state = int(properties.get("toggle-state", 0) or 0)
        children = []
        for child in raw_children or []:
            try:
                child_id, child_properties, child_children = child.unpack()
            except Exception:
                continue
            parsed = parse_item(child, depth + 1)
            if parsed:
                children.append(parsed)
        return {
            "label": label,
            "enabled": enabled,
            "checked": toggle_state == 1,
            "accelerator": "",
            "path": [{"provider": "dbusmenu", "owner": owner, "path": path, "id": int(item_id)}],
            "children": children,
        }

    return parse_item(item)


def dbusmenu_menus(window):
    pid = int(window.get("pid", 0) or 0)
    if pid <= 0:
        return None
    cache_key = window_cache_key(window)
    now = time.monotonic()
    cached = dbusmenu_cache.get(cache_key)
    if cached is not None and now - cached[0] < DBUSMENU_TTL:
        return cached[1]

    def finish(menus):
        dbusmenu_cache[cache_key] = (time.monotonic(), menus)
        return menus

    bus, GLib = get_session_bus()
    if bus is None:
        return finish(None)

    import gi
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib

    overall_deadline = time.monotonic() + 0.15
    entries = session_bus_names_for_pid(pid)
    if entries is not None:
        for name, owner, _owner_pid in entries:
            if time.monotonic() >= overall_deadline:
                break
            paths = dbus_introspect_paths(bus, name, owner, overall_deadline)
            for menu_path in sorted(paths):
                root = dbus_layout_menus(bus, owner, menu_path)
                if root:
                    menus = root.get("children", [])
                    if menus:
                        return finish(menus)
        return finish(None)

    try:
        names = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "ListNames",
            None,
            GLib.VariantType("(as)",),
            Gio.DBusCallFlags.NONE,
            500,
            None,
        ).unpack()[0]
    except Exception:
        return finish(None)

    for name in names:
        if name.startswith(":") or time.monotonic() >= overall_deadline:
            continue
        owner, owner_pid = dbus_owner_pid(bus, name)
        if owner is None or owner_pid != pid:
            continue
        paths = dbus_introspect_paths(bus, name, owner, overall_deadline)
        for menu_path in sorted(paths):
            root = dbus_layout_menus(bus, owner, menu_path)
            if root:
                menus = root.get("children", [])
                if menus:
                    return finish(menus)
    return finish(None)


# ----------------------------------------------------------------------
# Generic GTK Actions provider (org.gtk.Actions on the session bus)
# ----------------------------------------------------------------------

def dbus_interface_paths(bus, owner, interface_name, root_path="/", max_depth=6, deadline=None):
    """Walk the D-Bus object tree and collect paths exposing *interface_name*."""
    import gi
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib

    found = []
    seen = set()
    stack = [(root_path, 0)]
    if deadline is None:
        deadline = time.monotonic() + 0.22
    while stack and len(seen) < 40 and time.monotonic() < deadline:
        path, depth = stack.pop()
        if path in seen:
            continue
        seen.add(path)
        remaining_ms = max(20, min(50, int((deadline - time.monotonic()) * 1000)))
        try:
            xml = bus.call_sync(
                owner,
                path,
                "org.freedesktop.DBus.Introspectable",
                "Introspect",
                None,
                GLib.VariantType("(s)",),
                Gio.DBusCallFlags.NONE,
                remaining_ms,
                None,
            ).unpack()[0]
            root = ElementTree.fromstring(xml)
        except Exception:
            continue
        if any(node.get("name") == interface_name for node in root.findall("./interface")):
            found.append(path)
        if depth >= max_depth:
            continue
        for node in root.findall("./node"):
            child_name = node.get("name")
            if not child_name or "/" in child_name:
                continue
            child_path = (path.rstrip("/") + "/" + child_name) or "/"
            stack.append((child_path, depth + 1))
    return found


def gtk_action_label(action_name):
    """Create a human-readable label from a GtkApplication action name."""
    base = str(action_name or "").split(".")[-1]
    words = [word for word in re.split(r"[-_]+", base) if word]
    if not words:
        return ""
    label = " ".join(word[:1].upper() + word[1:] for word in words)
    label = label.replace("Gtk ", "GTK ").replace("Dbus ", "D-Bus ")
    return safe_name(label)


def gtk_action_group(action_name):
    """Classify a Gtk action name into a standard menu group."""
    low = str(action_name or "").lower().split(".")[-1]
    if any(token in low for token in ("about", "version")):
        return "app"
    if any(token in low for token in ("preferences", "settings", "open-config", "configure")):
        return "app"
    if low in ("quit", "exit") or low.startswith(("quit-", "exit-")):
        return "app"
    if any(token in low for token in ("help", "documentation", "shortcuts", "welcome")):
        return "Help"
    if any(token in low for token in ("copy", "paste", "cut", "undo", "redo", "select", "find", "search", "replace", "delete", "clear", "reset")):
        return "Edit"
    if any(token in low for token in ("toggle", "zoom", "font", "fullscreen", "full-screen", "reload", "inspector", "palette", "appearance", "theme", "quick-terminal", "ring-bell")):
        return "View"
    if any(token in low for token in ("new", "open", "close", "save", "print")):
        return "File"
    if any(token in low for token in ("split", "tab", "window", "surface", "prompt", "present", "focus", "move", "minimize", "maximize")):
        return "Window"
    return "View"


def gtk_actions_collect(window):
    """Collect enabled, no-argument org.gtk.Actions from the focused app."""
    bus, GLib = get_session_bus()
    if bus is None:
        return None
    import gi
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib

    pid = int(window.get("pid", 0) or 0)
    if pid <= 0:
        return None
    fast_entries = session_bus_names_for_pid(pid)
    if fast_entries is not None:
        candidates_for_pid = [(name, owner) for name, owner, _p in fast_entries]
    else:
        try:
            names = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "ListNames",
                None,
                GLib.VariantType("(as)",),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            ).unpack()[0]
        except Exception:
            return None
        ordered = [name for name in names if not name.startswith(":")]
        ordered += [name for name in names if name.startswith(":")]
        candidates_for_pid = []
        for name in ordered:
            try:
                owner, owner_pid = dbus_owner_pid(bus, name)
            except Exception:
                continue
            if owner is not None and owner_pid == pid:
                candidates_for_pid.append((name, owner))

    overall_deadline = time.monotonic() + 0.22
    for name, owner in candidates_for_pid:
        if time.monotonic() >= overall_deadline:
            break
        paths = dbus_interface_paths(
            bus, owner, "org.gtk.Actions", deadline=overall_deadline
        )
        actions = []
        seen = set()
        # Prefer window/object paths with more actions first; app root later.
        for path in sorted(paths, key=lambda item: (-item.count("/"), item)):
            try:
                remaining_ms = max(
                    20, min(150, int((overall_deadline - time.monotonic()) * 1000))
                )
                listed = bus.call_sync(
                    name,
                    path,
                    "org.gtk.Actions",
                    "DescribeAll",
                    None,
                    GLib.VariantType("(a{s(bgav)})"),
                    Gio.DBusCallFlags.NONE,
                    remaining_ms,
                    None,
                ).unpack()[0]
            except Exception:
                continue
            if not isinstance(listed, dict):
                continue
            for action_name in sorted(listed):
                action_name = str(action_name)
                if action_name in seen:
                    continue
                info = listed[action_name]
                try:
                    enabled = bool(info[0])
                    parameter_type = info[1]
                    param_text = str(parameter_type or "")
                except Exception:
                    continue
                # Actions requiring an argument cannot be invoked from a
                # generic menu item; skip them unless they take no parameters.
                if param_text not in ("", "()", "None"):
                    continue
                seen.add(action_name)
                actions.append({
                    "name": action_name,
                    "enabled": enabled,
                    "bus": name,
                    "object_path": path,
                })
        if actions:
            return actions
    return None


def build_gtk_action_menus(window, actions):
    app_title = app_name(window) or "Application"
    if not actions:
        return None
    groups = {
        "app": [],
        "File": [],
        "Edit": [],
        "View": [],
        "Window": [],
        "Help": [],
    }
    for action in actions:
        name = action.get("name", "")
        group = gtk_action_group(name)
        label = gtk_action_label(name)
        if not label:
            continue
        if group == "app" and label == "About":
            label = "About " + app_title
        entry = {
            "label": label,
            "enabled": bool(action.get("enabled", True)),
            "checked": False,
            "accelerator": "",
            "path": [{
                "provider": "gtkaction",
                "bus": action.get("bus", ""),
                "path": action.get("object_path", "/"),
                "action": name,
            }],
            "children": [],
        }
        groups.setdefault(group, []).append(entry)
    if not any(groups.values()):
        return None
    app_children = groups.pop("app", [])
    if not app_children:
        # Ensure the application menu always exists with at least Quit/Close fallback.
        app_children = []
    menus = []
    if app_children:
        menus.append({
            "label": app_title,
            "enabled": True,
            "checked": False,
            "accelerator": "",
            "path": [],
            "children": app_children,
        })
    for label in ("File", "Edit", "View", "Window", "Help"):
        children = groups.get(label) or []
        if not children:
            continue
        menus.append({
            "label": label,
            "enabled": True,
            "checked": False,
            "accelerator": "",
            "path": [],
            "children": children,
        })
    return menus


def gtk_actions_menus(window):
    pid = int(window.get("pid", 0) or 0)
    address = safe_name(window.get("address") if window else "")
    key = (pid, address)
    now = time.monotonic()
    cached = desktop_actions_cache.get(key)
    if cached and now - cached[0] < GTK_ACTIONS_TTL:
        return cached[1]
    actions = gtk_actions_collect(window)
    menus = build_gtk_action_menus(window, actions) if actions else None
    desktop_actions_cache[key] = (now, menus)
    return menus


def normalize_menu_name(label):
    text = safe_name(label).strip()
    return text.lower().replace("&", "").replace("_", " ").strip()


def menu_sort_key(menu, source_index):
    name = normalize_menu_name(menu.get("label", ""))
    # Standard macOS order for the common menus; app-specific menus keep
    # their own source order between View and Window.
    if name in ("file", "edit", "view"):
        return ({"file": 10, "edit": 20, "view": 30}[name], source_index)
    if name == "window":
        return (90, source_index)
    if name == "help":
        return (100, source_index)
    return (40 + source_index, source_index)


def order_menus(menus):
    if not isinstance(menus, list):
        return []
    indexed = list(enumerate(menus))
    indexed.sort(key=lambda row: menu_sort_key(row[1], row[0]))
    return [menu for _, menu in indexed]


ACCELERATOR_HINTS = {
    "new tab": "Ctrl+T",
    "new window": "Ctrl+N",
    "new private window": "Ctrl+Shift+P",
    "new container tab": "Ctrl+Shift+P",
    "open file": "Ctrl+O",
    "open location": "Ctrl+L",
    "save page as": "Ctrl+S",
    "save": "Ctrl+S",
    "save as": "Ctrl+Shift+S",
    "print": "Ctrl+P",
    "close tab": "Ctrl+W",
    "close window": "Ctrl+Shift+W",
    "undo": "Ctrl+Z",
    "redo": "Ctrl+Shift+Z",
    "cut": "Ctrl+X",
    "copy": "Ctrl+C",
    "paste": "Ctrl+V",
    "select all": "Ctrl+A",
    "find": "Ctrl+F",
    "find again": "F3",
    "replace": "Ctrl+H",
    "reload": "Ctrl+R",
    "zoom in": "Ctrl+=",
    "zoom out": "Ctrl+-",
    "reset zoom": "Ctrl+0",
    "full screen": "F11",
    "fullscreen": "F11",
    "back": "Alt+Left",
    "forward": "Alt+Right",
    "bookmark this page": "Ctrl+D",
    "bookmarks": "Ctrl+B",
    "history": "Ctrl+H",
    "downloads": "Ctrl+J",
    "preferences": "Ctrl+,",
    "settings": "Ctrl+,",
    "command palette": "Ctrl+Shift+P",
    "toggle terminal": "Ctrl+`",
    "toggle sidebar": "Ctrl+B",
}


def accelerator_hint(label, is_terminal=False):
    key = normalize_menu_name(label)
    key = re.sub(r"(?:\.\.\.|…)+$", "", key).strip()
    if is_terminal:
        terminal_map = {
            "copy": "Ctrl+Shift+C",
            "paste": "Ctrl+Shift+V",
            "select all": "Ctrl+Shift+A",
            "find": "Ctrl+Shift+F",
            "new window": "Ctrl+Shift+N",
            "new tab": "Ctrl+Shift+T",
            "close tab": "Ctrl+Shift+W",
        }
        if key in terminal_map:
            return terminal_map[key]
    return ACCELERATOR_HINTS.get(key, "")


def apply_accelerator_hints(entries, is_terminal=False):
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("separator"):
            continue
        if not entry.get("accelerator"):
            entry["accelerator"] = accelerator_hint(entry.get("label", ""), is_terminal)
        if entry.get("children"):
            apply_accelerator_hints(entry.get("children"), is_terminal)
    return entries


def window_class_names(window):
    return {
        safe_name(window.get(key) if window else "").strip().lower()
        for key in ("class", "initialClass")
        if window and safe_name(window.get(key))
    }


def canonical_menus(window):
    # The registrar cannot map Wayland surfaces by XID; this provider remains
    # a guarded probe for sessions that bridge XWayland or supply window IDs.
    return None


TERMINAL_CLASSES = {
    "ghostty",
    "com.mitchellh.ghostty",
    "kitty",
    "alacritty",
    "foot",
    "org.wezfurlong.wezterm",
    "wezterm",
    "org.gnome.console",
    "kgx",
    "org.gnome.terminal",
    "gnome-terminal",
    "konsole",
    "xfce4-terminal",
    "terminator",
    "tilix",
    "com.raggesilver.blackbox",
}


def is_terminal_window(window):
    classes = window_class_names(window)
    if classes & TERMINAL_CLASSES:
        return True
    entry = desktop_entry_for(window) or {}
    if entry.get("stem") in TERMINAL_CLASSES or entry.get("wm_class") in TERMINAL_CLASSES:
        return True
    return False


def fallback_path(action):
    return [{"provider": "fallback", "action": action}]


def hypr_action(lua):
    return {"kind": "hypr", "lua": lua}


def exec_action(argv):
    return {"kind": "exec", "argv": list(argv)}


def fallback_item(label, action, accelerator="", enabled=True, checked=False):
    return {
        "label": safe_name(label),
        "enabled": bool(enabled),
        "checked": bool(checked),
        "accelerator": safe_name(accelerator),
        "path": fallback_path(action) if action else [],
        "children": [],
    }


def fallback_separator():
    return {
        "label": "",
        "separator": True,
        "enabled": False,
        "checked": False,
        "accelerator": "",
        "path": [],
        "children": [],
    }


def fallback_menus(window):
    """Standardized Apple-style menu bar for apps that expose no menu themselves.

    Order: App Name (application actions), File, Edit, View, Window, Help.
    """
    app_title = app_name(window) or "Application"
    entry = desktop_entry_for(window) or {}
    app_exec = entry.get("exec") or []
    address = safe_name(window.get("address") if window else "")
    window_arg = 'window = "address:%s"' % address if address else ""
    class_names = {
        safe_name(window.get(key) if window else "").lower()
        for key in ("class", "initialClass")
        if window
    }
    is_terminal = bool(class_names & TERMINAL_CLASSES)
    mods = "CTRL SHIFT" if is_terminal else "CTRL"
    mods_label = "Ctrl+Shift" if is_terminal else "Ctrl"
    close_action = hypr_action(
        'hl.dsp.window.close({ %s })' % window_arg
    )
    quit_action = hypr_action(
        'hl.dsp.window.kill({ %s })' % window_arg
    )

    def shortcut_action(key):
        return hypr_action(
            'hl.dsp.send_shortcut({ mods = "%s", key = "%s" })' % (mods, key)
        )

    app_items = []
    seen_labels = set()
    if app_exec:
        app_items.append(fallback_item(
            "New Window",
            exec_action(app_exec),
        ))
        seen_labels.add("new window")
    for action in entry.get("actions", []):
        if not action.get("exec"):
            continue
        label = action.get("name") or "Action"
        if label.lower() in seen_labels:
            continue
        seen_labels.add(label.lower())
        app_items.append(fallback_item(label, exec_action(action["exec"])))
    if app_items:
        app_items.append(fallback_separator())
    app_items.append(fallback_item("Close Window", close_action))
    app_items.append(fallback_item("Quit " + app_title, quit_action))

    file_items = []
    if app_exec:
        file_items.append(fallback_item("New Window", exec_action(app_exec)))
        file_items.append(fallback_separator())
    file_items.append(fallback_item("Close Window", close_action))
    file_items.append(fallback_item("Quit Application", quit_action))

    edit_items = [
        fallback_item("Cut", shortcut_action("x"), mods_label + "+X"),
        fallback_item("Copy", shortcut_action("c"), mods_label + "+C"),
        fallback_item("Paste", shortcut_action("v"), mods_label + "+V"),
        fallback_separator(),
        fallback_item("Select All", shortcut_action("a"), mods_label + "+A"),
    ]

    view_items = [
        fallback_item(
            "Toggle Floating",
            hypr_action('hl.dsp.window.float({ action = "toggle" })'),
        ),
        fallback_item(
            "Toggle Fullscreen",
            hypr_action(
                'hl.dsp.window.fullscreen({ mode = "fullscreen", action = "toggle" })'
            ),
        ),
    ]

    window_items = [
        fallback_item(
            "Next Workspace",
            hypr_action('hl.dsp.focus({ workspace = "e+1" })'),
        ),
        fallback_item(
            "Previous Workspace",
            hypr_action('hl.dsp.focus({ workspace = "e-1" })'),
        ),
        fallback_separator(),
        fallback_item(
            "Move Left",
            hypr_action('hl.dsp.window.move({ direction = "l" })'),
        ),
        fallback_item(
            "Move Right",
            hypr_action('hl.dsp.window.move({ direction = "r" })'),
        ),
        fallback_item(
            "Move Up",
            hypr_action('hl.dsp.window.move({ direction = "u" })'),
        ),
        fallback_item(
            "Move Down",
            hypr_action('hl.dsp.window.move({ direction = "d" })'),
        ),
    ]

    help_items = [
        fallback_item(
            "Keyboard Shortcuts",
            exec_action(["omarchy-menu-keybindings"]),
        ),
        fallback_item(
            "Omarchy Manual",
            exec_action(["omarchy-launch-manual"]),
        ),
        fallback_separator(),
        fallback_item(
            "About Omarchy",
            exec_action(["omarchy-launch-about"]),
        ),
    ]

    def menu(label, items):
        return {
            "label": label,
            "enabled": True,
            "checked": False,
            "accelerator": "",
            "path": [],
            "children": items,
        }

    return [
        menu(app_title, app_items),
        menu("File", file_items),
        menu("Edit", edit_items),
        menu("View", view_items),
        menu("Window", window_items),
        menu("Help", help_items),
    ]


# ------------------------------------------------------- native app menu

def find_menu_entry(menus, predicate):
    def search(items):
        for item in items or []:
            if not isinstance(item, dict) or item.get("separator"):
                continue
            if predicate(item):
                return item
            found = search(item.get("children"))
            if found is not None:
                return found
        return None

    for menu in menus or []:
        found = search(menu.get("children"))
        if found is not None:
            return found
    return None


def prepend_app_menu(window, app_title, menus, provider):
    if not app_title:
        return menus
    if menus and normalize_menu_name(menus[0].get("label", "")) == normalize_menu_name(app_title):
        return menus

    def normalized(item):
        return normalize_menu_name(item.get("label", ""))

    about = find_menu_entry(menus, lambda item: normalized(item).startswith("about "))
    settings = find_menu_entry(
        menus,
        lambda item: normalized(item) in {"settings", "preferences"}
        or normalized(item).startswith("settings...")
        or normalized(item).startswith("preferences..."),
    )
    close_window = find_menu_entry(menus, lambda item: normalized(item) == "close window")
    quit_item = find_menu_entry(
        menus,
        lambda item: normalized(item) in {"quit", "exit", "quit application"}
        or normalized(item).startswith("quit "),
    )

    address = safe_name(window.get("address") if window else "")
    window_arg = 'window = "address:%s"' % address if address else ""
    if close_window is None:
        close_window = fallback_item(
            "Close Window",
            hypr_action("hl.dsp.window.close({ %s })" % window_arg),
        )
    if quit_item is None:
        quit_item = fallback_item(
            "Quit " + app_title,
            hypr_action("hl.dsp.window.kill({ %s })" % window_arg),
        )

    items = []
    if about is not None:
        items.append(about)
    if settings is not None:
        if items:
            items.append(fallback_separator())
        items.append(settings)
    if items:
        items.append(fallback_separator())
    items.append(close_window)
    items.append(quit_item)

    app_menu = {
        "label": app_title,
        "enabled": True,
        "checked": False,
        "accelerator": "",
        "path": [],
        "children": items,
    }
    return [app_menu] + list(menus)


def atspi_menubar_visible_height(app):
    """Return the native AT-SPI menu bar height, or None if unavailable."""
    if app is None:
        return None
    menu_bar = atspi_find_menu_bar(app)
    if menu_bar is None:
        return None
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        extents = menu_bar.get_component_iface().get_extents(Atspi.CoordType.SCREEN)
        return int(extents.height)
    except Exception:
        return None


def find_menubar_toggle_item(menus):
    """Find a checked "Show Menubar" / "Show Menu Bar" action, if exposed."""
    wanted = {"show menubar", "show menu bar", "showmenubar"}
    def search(items):
        for item in items or []:
            if not isinstance(item, dict) or item.get("separator"):
                continue
            label = normalize_menu_name(item.get("label", ""))
            if label in wanted:
                return item
            found = search(item.get("children"))
            if found is not None:
                return found
        return None
    for menu in menus or []:
        found = search(menu.get("children"))
        if found is not None:
            return found
    return None


def maybe_autohide_native_menubar(window, app, menus):
    """Hide an app's own menu bar through its checked "Show Menubar" action.

    KDE/KXmlGui apps such as Kdenlive expose a checkable "Show Menubar" item.
    Qt keeps the accessible menu tree alive while the native menu bar is
    hidden, so we can invoke that action once and still show the real menus in
    the global bar. Apps whose menu bar is already visually collapsed (Emacs /
    Xournal++ via the GTK3 CSS rule) are skipped so their accessible menus are
    not toggled away.
    """
    if not manage_native_menu_bars_enabled():
        return False
    pid = int(window.get("pid", 0) or 0)
    key = (pid, safe_name(window.get("address") if window else ""))
    if key in native_menubar_autohide_done:
        return False
    item = find_menubar_toggle_item(menus)
    if item is None or not item.get("checked") or item.get("enabled") is False:
        return False
    path = item.get("path") or []
    target = path[0] if path and isinstance(path[0], dict) else None
    if not target or target.get("provider") != "atspi" or target.get("dynamic"):
        return False
    height = atspi_menubar_visible_height(app)
    if height is not None and height <= 2:
        return False
    native_menubar_autohide_done.add(key)
    if atspi_activate_static(app, target.get("steps") or []):
        item["checked"] = False
        return True
    return False


def discover_menus(window, allow_prime=True):
    app_title = app_name(window)
    # Hide the focused app's native menu bar whenever the global menu is on.
    hide_native = global_menu_enabled and should_hide_native_menubar(window)
    apply_native_menubar_hide(window, hide_native)

    result = dbusmenu_menus(window)
    if result:
        menus = prepend_app_menu(window, app_title, order_menus(result), "dbusmenu")
        return {
            "type": "menu",
            "appName": app_title,
            "provider": "dbusmenu",
            "pid": int(window.get("pid", 0) or 0),
            "menus": menus,
        }

    result = atspi_menus(window, allow_prime=allow_prime)
    if result:
        app, menus = result
        maybe_autohide_native_menubar(window, app, menus)
        apply_accelerator_hints(menus, is_terminal_window(window))
        menus = prepend_app_menu(window, app_title, order_menus(menus), "atspi")
        return {
            "type": "menu",
            "appName": app_title,
            "provider": "atspi",
            "pid": int(window.get("pid", 0) or 0),
            "menus": menus,
        }

    result = gtk_actions_menus(window)
    if result:
        apply_accelerator_hints(result, is_terminal_window(window))
        return {
            "type": "menu",
            "appName": app_title,
            "provider": "gtkaction",
            "pid": int(window.get("pid", 0) or 0),
            "menus": result,
        }

    result = canonical_menus(window)
    if result:
        return result

    return {
        "type": "menu",
        "appName": app_title,
        "provider": "fallback",
        "pid": int(window.get("pid", 0) or 0),
        "menus": fallback_menus(window),
    }


def send_menu(connection, menu):
    payload = json.dumps(menu, ensure_ascii=True, separators=(",", ":")) + "\n"
    try:
        connection.sendall(payload.encode("utf-8"))
    except Exception:
        pass


def broadcast(menu):
    global current_menu
    if menu is current_menu or menu == current_menu:
        return
    current_menu = menu
    dead = []
    for connection in list(clients):
        try:
            send_menu(connection, menu)
        except Exception:
            dead.append(connection)
    for connection in dead:
        clients.discard(connection)


def empty_menu():
    return {
        "type": "menu",
        "appName": "",
        "provider": "none",
        "pid": 0,
        "menus": [],
    }


def build_menu_for_window(window, force=False, allow_prime=True):
    if not window:
        return empty_menu()
    key = window_cache_key(window)
    if not force and key is not None:
        cached = window_menu_cache.get(key)
        if cached is not None:
            return cached[1]
    menu = discover_menus(window, allow_prime=allow_prime)
    if key is not None:
        window_menu_cache[key] = (time.monotonic(), menu)
        if len(window_menu_cache) > 64:
            cutoff = time.monotonic() - WINDOW_MENU_STALE_TTL
            for cache_key, entry in list(window_menu_cache.items()):
                if entry[0] < cutoff:
                    window_menu_cache.pop(cache_key, None)
    return menu


def same_window(first, second):
    if not first and not second:
        return True
    if not first or not second:
        return False
    return (
        safe_name(first.get("address")) == safe_name(second.get("address"))
        and int(first.get("pid", 0) or 0) == int(second.get("pid", 0) or 0)
    )


def invalidate_caches_for_pid(pid, provider=None):
    pid = int(pid or 0)
    if pid <= 0:
        return
    for key in list(window_menu_cache):
        if key and key[0] == pid:
            window_menu_cache.pop(key, None)
    if provider in (None, "dbusmenu"):
        for key in list(dbusmenu_cache):
            if key and key[0] == pid:
                dbusmenu_cache.pop(key, None)
    if provider in (None, "gtkaction"):
        for key in list(desktop_actions_cache):
            if key and key[0] == pid:
                desktop_actions_cache.pop(key, None)
    if provider in (None, "atspi"):
        for key, value in list(atspi_menu_cache.items()):
            if key and key[0] == pid and not value[2]:
                atspi_menu_cache.pop(key, None)


def revalidate_window_menu(window, key):
    try:
        # Background refreshes must never inject shortcuts to reveal hidden
        # Chromium/Electron menu bars (that can pop a native menu into view).
        menu = discover_menus(window, allow_prime=False)
        current = hypr_active_window()
        if current and same_window(window, current):
            window_menu_cache[key] = (time.monotonic(), menu)
            broadcast(menu)
    except Exception:
        pass
    finally:
        with window_revalidate_lock:
            window_revalidate_inflight.discard(key)


def schedule_window_revalidate(window, key):
    if window is None or key is None:
        return
    with window_revalidate_lock:
        if key in window_revalidate_inflight:
            return
        window_revalidate_inflight.add(key)
    threading.Thread(
        target=revalidate_window_menu,
        args=(window, key),
        daemon=True,
    ).start()


def refresh_worker():
    while True:
        refresh_pending.wait()
        refresh_pending.clear()
        # Coalesce bursts of Hyprland events before doing any expensive probe.
        time.sleep(0.03)
        refresh_pending.clear()
        while True:
            window = hypr_active_window()
            if not window:
                if current_menu != empty_menu():
                    broadcast(empty_menu())
                break
            key = window_cache_key(window)
            cached = window_menu_cache.get(key) if key is not None else None
            if cached is not None:
                broadcast(cached[1])
                if time.monotonic() - cached[0] >= WINDOW_MENU_REVALIDATE_AFTER:
                    schedule_window_revalidate(window, key)
                if refresh_pending.is_set():
                    refresh_pending.clear()
                    time.sleep(0.02)
                    continue
                break
            menu = build_menu_for_window(window, force=True)
            current = hypr_active_window()
            if same_window(window, current):
                broadcast(menu)
                if refresh_pending.is_set():
                    refresh_pending.clear()
                    time.sleep(0.02)
                    continue
                break
            # The focused window changed while menus were being inspected.
            # Drop this stale result and inspect the new active window.
            time.sleep(0.03)


def schedule_refresh():
    global refresh_worker_started
    refresh_pending.set()
    if not refresh_worker_started:
        refresh_worker_started = True
        threading.Thread(target=refresh_worker, daemon=True).start()


def refresh_from_hyprland():
    window = hypr_active_window()
    menu = build_menu_for_window(window)
    current = hypr_active_window()
    if same_window(window, current):
        broadcast(menu)
    else:
        schedule_refresh()


def dbusmenu_activate(path):
   if not isinstance(path, list) or not path:
       return False
   target = None
   for entry in path:
       if isinstance(entry, dict) and entry.get("provider") == "dbusmenu":
           target = entry
           break
   if target is None:
       return False

   bus, GLib = get_session_bus()
   if bus is None:
       return False
   try:
       import gi
       gi.require_version("Gio", "2.0")
       gi.require_version("GLib", "2.0")
       from gi.repository import Gio, GLib

       bus.call_sync(
           target["owner"],
           target["path"],
           "com.canonical.dbusmenu",
           "Event",
           GLib.Variant(
               "(isvu)",
               (
                   int(target["id"]),
                   "clicked",
                   GLib.Variant("s", ""),
                   int(time.time()),
               ),
           ),
           GLib.VariantType("()"),
           Gio.DBusCallFlags.NONE,
           1000,
           None,
       )
       return True
   except Exception:
       return False


def gtkaction_activate(path):
    if not isinstance(path, list) or not path:
        return False
    target = None
    for entry in reversed(path):
        if isinstance(entry, dict) and entry.get("provider") == "gtkaction":
            target = entry
            break
    if target is None:
        return False
    bus, GLib = get_session_bus()
    if bus is None:
        return False
    try:
        import gi
        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        bus.call_sync(
            target.get("bus") or "",
            target.get("path") or "/",
            "org.gtk.Actions",
            "Activate",
            GLib.Variant("(sava{sv})", (str(target.get("action", "")), [], {})),
            None,
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return True
    except Exception:
        return False


def fallback_activate(path):
    if not isinstance(path, list) or not path:
        return False
    target = None
    for entry in reversed(path):
        if isinstance(entry, dict) and entry.get("provider") == "fallback":
            target = entry
            break
    if target is None:
        return False
    action = target.get("action")
    if not isinstance(action, dict):
        return False
    kind = action.get("kind")
    if kind == "hypr":
        expr = action.get("lua") or ""
        if not expr:
            return False
        try:
            subprocess.run(
                ["hyprctl", "dispatch", expr],
                timeout=2,
                capture_output=True,
                check=False,
            )
            return True
        except Exception:
            return False
    if kind == "exec":
        argv = action.get("argv")
        if not isinstance(argv, list) or not argv:
            return False
        if not all(isinstance(item, str) and item for item in argv):
            return False
        try:
            subprocess.Popen(
                argv,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            return False
    return False


def run_wtype(args, expected_pid=None):
    if not allow_keyboard_fallback_enabled():
        return False
    if expected_pid is not None and not window_is_focused_pid(expected_pid):
        return False
    try:
        subprocess.run(
            ["wtype"] + args,
            timeout=4,
            capture_output=True,
            check=False,
        )
        return True
    except Exception:
        return False


def send_wtype_combos(combos):
    if not isinstance(combos, list) or not combos:
        return False
    ok = True
    for index, combo in enumerate(combos):
        if index:
            time.sleep(0.14)
        if not isinstance(combo, dict):
            ok = False
            continue
        mods = [str(mod) for mod in combo.get("mods", []) if mod]
        key = safe_name(combo.get("key", ""))
        if not key:
            ok = False
            continue
        args = []
        for mod in mods:
            args += ["-M", mod]
        args += ["-k", key]
        for mod in reversed(mods):
            args += ["-m", mod]
        if not run_wtype(args):
            ok = False
    return ok


def remove_stale_socket(path):
    """Unlink an existing socket only when it is our own Unix socket."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return True
    except Exception:
        return False
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        return False
    try:
        os.unlink(path)
        return True
    except Exception:
        return False


def peer_uid(connection):
    try:
        creds = connection.getsockopt(
            socket.SOL_SOCKET,
            getattr(socket, "SO_PEERCRED", 17),
            struct.calcsize("3i"),
        )
        _pid, uid, _gid = struct.unpack("3i", creds)
        return uid
    except Exception:
        return None


def ensure_runtime_directory():
    if os.path.islink(RUNTIME_DIR):
        return False
    try:
        os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
        info = os.lstat(RUNTIME_DIR)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        if (stat.S_IMODE(info.st_mode) & 0o077) != 0:
            os.chmod(RUNTIME_DIR, 0o700)
        return True
    except Exception:
        return False


def socket_thread():
    if not ensure_runtime_directory():
        return
    if not remove_stale_socket(SOCKET_PATH):
        return
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(SOCKET_PATH)
    os.chmod(SOCKET_PATH, 0o600)
    server.listen(8)

    while True:
        connection, _ = server.accept()
        uid = peer_uid(connection)
        if uid is not None and uid != os.getuid():
            try:
                connection.close()
            except Exception:
                pass
            continue
        clients.add(connection)
        if current_menu is not None:
            send_menu(connection, current_menu)

        thread = threading.Thread(
            target=handle_client,
            args=(connection,),
            daemon=True,
        )
        thread.start()


def handle_client(connection):
    buffer = b""
    while True:
        try:
            data = connection.recv(4096)
        except Exception:
            break
        if not data:
            break
        buffer += data
        if len(buffer) > MAX_CLIENT_BUFFER:
            break
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if len(line) > MAX_CLIENT_BUFFER:
                break
            try:
                request = json.loads(line.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(request, dict):
                continue

            command = request.get("command")
            if command == "activate":
                clicked_window = hypr_active_window()
                activated_pids = set()
                if clicked_window:
                    pid = int(clicked_window.get("pid", 0) or 0)
                    if pid:
                        activated_pids.add(pid)
                path = request.get("path")
                provider = None
                if isinstance(path, list) and path:
                    for entry in reversed(path):
                        if isinstance(entry, dict) and entry.get("provider"):
                            provider = entry.get("provider")
                            break
                if provider == "fallback":
                    fallback_activate(path)
                elif provider == "dbusmenu":
                    dbusmenu_activate(path)
                elif provider == "gtkaction":
                    gtkaction_activate(path)
                elif provider == "atspi" and isinstance(path, list) and path:
                    target = path[0]
                    if isinstance(target, dict):
                        steps = target.get("steps") or []
                        dynamic = bool(target.get("dynamic"))
                        mode = target.get("mode")
                        pid = int(target.get("pid", 0) or 0)
                        if pid:
                            activated_pids.add(pid)
                        app = atspi_app_by_pid(pid) if pid else None
                        if app is None:
                            window = hypr_active_window()
                            if window and (
                                not pid
                                or int(window.get("pid", 0) or 0) == pid
                            ):
                                _, app = atspi_app(window)
                        if app is not None and steps:
                            if mode == "electron_button_menus":
                                atspi_activate_button_menus(app, steps)
                            elif mode == "web_dom_menubar":
                                atspi_activate_web_menus(app, steps)
                            elif dynamic:
                                atspi_activate_dynamic(app, steps)
                            else:
                                atspi_activate_static(app, steps)
                elif isinstance(path, list) and path and all(
                    isinstance(entry, int) for entry in path
                ):
                    window = hypr_active_window()
                    if window:
                        _, app = atspi_app(window)
                        if app is not None:
                            atspi_activate_static(app, path)
                time.sleep(0.06)
                for pid in activated_pids:
                    invalidate_caches_for_pid(pid, provider)
                schedule_refresh()
            elif command == "ping":
                send_menu(connection, current_menu or {
                    "type": "menu",
                    "appName": "",
                    "provider": "none",
                    "pid": 0,
                    "menus": [],
                })

    clients.discard(connection)
    try:
        connection.close()
    except Exception:
        pass


def hypr_event_thread():
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    event_path = None
    if runtime and signature:
        event_path = os.path.join(runtime, "hypr", signature, ".socket2.sock")
    elif runtime:
        hypr_dir = os.path.join(runtime, "hypr")
        try:
            candidates = []
            for name in os.listdir(hypr_dir):
                candidate = os.path.join(hypr_dir, name, ".socket2.sock")
                if os.path.exists(candidate):
                    candidates.append(candidate)
            if candidates:
                event_path = max(candidates, key=os.path.getmtime)
        except Exception:
            event_path = None
    if not event_path:
        return

    while True:
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(event_path)
            stream = sock.makefile("rb", buffering=0)
            while True:
                line = stream.readline()
                if not line:
                    break
                event = line.decode("utf-8", "replace").strip()
                if event.startswith((
                    "activewindow>>",
                    "activewindowv2>>",
                    "openwindow>>",
                    "closewindow>>",
                    "movewindow>>",
                    "workspace>>",
                    "workspacev2>>",
                    "focusedmon>>",
                )):
                    schedule_refresh()
            sock.close()
        except Exception:
            time.sleep(1)


def open_lock_file():
    state_dir = os.path.dirname(LOCK_PATH)
    os.makedirs(state_dir, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(LOCK_PATH, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            os.close(fd)
            return None
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a+")
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        return None


def main():
    global lock_file, global_menu_enabled
    lock_file = open_lock_file()
    if lock_file is None:
        return
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return

    enable_atspi()
    force_a11y_enabled()
    global_menu_enabled = True
    apply_startup_integration()

    threading.Thread(target=socket_thread, daemon=True).start()
    threading.Thread(target=hypr_event_thread, daemon=True).start()
    schedule_refresh()

    last_a11y_check = time.monotonic()
    try:
        while True:
            time.sleep(1)
            now = time.monotonic()
            if now - last_a11y_check >= 5:
                last_a11y_check = now
                if not enable_atspi(force=True):
                    force_a11y_enabled()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
