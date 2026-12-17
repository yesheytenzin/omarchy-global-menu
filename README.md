# Omarchy Global Menu

This plugin adds a native Omarchy bar widget that follows the focused Hyprland
window and shows the focused application's real menu bar. Menus are discovered
automatically from the application itself; there are no per-app menu profiles.

![Omarchy Global Menu preview](preview.png)

## Requirements

- **Omarchy Quattro / Quickshell** with Hyprland and `hyprctl`
- **Python 3** with **PyGObject / AT-SPI** (`python-gobject`, `at-spi2-core`) for
  accessibility menu discovery
- **`wtype`** for the optional synthetic keyboard fallback used to prime or
  dismiss lazy Chromium/Electron menus (can be disabled with
  `"allowKeyboardFallback": false`)
- **systemd user session** for the backend service
- **Optional:** Qt6 build tools (`moc`, `g++`, `pkg-config`) to build the
  proxy-style plugin that hides native Qt Widgets menu bars. Without them the
  plugin still runs, but Qt Widgets menu bars are not hidden.
- **Optional integrations:** VS Code/VSCodium/Cursor/Windsurf accessibility
  settings and GTK3/GTK4 settings/CSS hide native menu bars when those config
  files exist.

The plugin runs entirely as the current user, does not download or execute
remote code, and does not require `jq`.

## Architecture

- **Window tracker:** the Python backend watches `hypr/.socket2.sock` and
  queries `hyprctl activewindow -j` on focus/window events.
- **Automatic menu providers**, tried in order:
  1. **DBusMenu** (`com.canonical.dbusmenu`) for applications that export it.
  2. **AT-SPI** for real accessible menus, including Firefox-family apps and
     lazy Chromium/Electron menus (VS Code, VSCodium, Cursor, other Electron
     apps). Chromium menus are discovered through their accessibility tree and
     populated automatically by briefly opening each top-level menu. Electron's
     newer button-based native menu bar is also supported; menus are closed
     through accessibility actions, without relying on a keyboard shortcut to
     dismiss them.
  3. **GTK Actions** (`org.gtk.Actions` on the D-Bus session bus), which builds
     menus dynamically from the actions a GTK application advertises (for
     example Ghostty's copy/paste, split, new tab/window, reload config,
     quick terminal, command palette and toggle inspector actions). Action
     names are grouped into standard App/File/Edit/View/Window/Help menus and
     invoked through `org.gtk.Actions.Activate`.
  4. **Canonical app-menu registrar** probe (X11/XWayland only).
  5. **Standard fallback menu** for apps exposing no menu at all: App Name,
     File, Edit, View, Window, Help using `.desktop` entries and Hyprland
     dispatchers.
- **Native menu bar hiding:** while the plugin service is running it hides
  the focused app's own in-window menu bar so there is only one menu bar:
  - **VS Code family** (`Code`, `Code - OSS`, `Code - Insiders`, `VSCodium`,
    `Cursor`, `Windsurf`): updates existing `User/settings.json` files
    (preserving JSONC comments/trailing commas) with
    `"window.menuBarVisibility": "hidden"` and
    `"editor.accessibilitySupport": "on"`, and existing `argv.json` files with
    `"force-renderer-accessibility": true`.
  - **Qt Widgets apps:** installs a Qt proxy-style plugin that hides every
    `QMenuBar` while keeping Qt's accessible menu tree available.
  - **GTK apps:** sets `gtk-shell-shows-menubar=1` in
    `~/.config/gtk-3.0/settings.ini` and `~/.config/gtk-4.0/settings.ini`,
    and appends a narrowly scoped `menubar` / `menubar > menuitem` rule to
    `~/.config/gtk-3.0/gtk.css` so classic GTK3 menu bars (Emacs, Xournal++,
    etc.) collapse to an invisible strip. Existing CSS is preserved.
  - Firefox-family apps already hide their menu bar by default on Linux.
  - Apps that draw their own menus inside their content area without a helper
    have no toolkit menu bar to hide.
- **Controller/UI:** the backend broadcasts the focused window's menu model
  over a per-user Unix socket. `BarWidget.qml` renders an Omarchy-styled popup
  using `BorderSurface` and `Commons.Color.popups` tokens, with
  `Style.hoverFill` row highlights, theme corner radius, right-aligned
  accelerators and checkmarks, and keyboard navigation. Submenus open on click
  (or hover) as separate Omarchy-style cards aligned with the clicked row.
  Columns are width-responsive: main menus cap at ~36% of screen width (max
  380px) and submenus at ~28% (max 320px), shrinking on smaller screens and
  eliding overly long labels with an ellipsis.

## Install

```bash
omarchy plugin add https://github.com/yesheytenzin/omarchy-global-menu.git --enable
```

The widget is placed in the bar's `left` section by default. Move it with:

```bash
omarchy bar move tenzin.omarchy-global-menu --section left
```

When the plugin is enabled, its `Service.qml` runs `global-menu-setup.sh --setup`
from the plugin directory. That script:

- builds the Qt proxy-style menu-bar hiding plugin when Qt6 build tools are available
- writes the Qt style environment setup (`environment.d`, shell profiles, `hyprctl setenv`)
- creates, enables, and restarts `omarchy-global-menu.service`, which runs the Python backend

For development without publishing, copy/clone the repository into the plugin
directory and enable it with Omarchy:

```bash
mkdir -p ~/.config/omarchy/plugins/tenzin.omarchy-global-menu
cp -a . ~/.config/omarchy/plugins/tenzin.omarchy-global-menu/
omarchy-shell shell rescanPlugins
omarchy plugin enable tenzin.omarchy-global-menu
```

## What this plugin modifies / cleanup

While enabled, the plugin manages the following user-level files and state.
Existing content and comments are preserved where possible, and symlinked
config files are updated through their target without replacing the symlink.

- `~/.config/systemd/user/omarchy-global-menu.service` — backend unit created
  and started by `global-menu-setup.sh --setup`
- `~/.config/environment.d/90-omarchy-global-menu.conf` — sets
  `QT_PLUGIN_PATH` and `QT_STYLE_OVERRIDE=omarchyglobalmenu`
- `~/.bash_profile`, `~/.bashrc` — a marked `# >>> omarchy-global-menu >>>`
  block exporting the Qt style environment
- `~/.profile` — removed on cleanup if it contains the marker block
- `hyprctl setenv QT_PLUGIN_PATH` / `QT_STYLE_OVERRIDE` — original values are
  saved in `~/.local/state/omarchy/global-menu/qt-env-orig.json` before
  overwriting and restored on disable/remove
- `~/.config/VSCodium/User/settings.json`,
  `~/.config/Code/User/settings.json` (and related VS Code-family paths) —
  `window.menuBarVisibility`, `editor.accessibilitySupport`; also existing
  `argv.json` files get `force-renderer-accessibility`
- `~/.config/gtk-3.0/gtk.css`, `~/.config/gtk-3.0/settings.ini`,
  `~/.config/gtk-4.0/settings.ini` — scoped GTK menu-bar hiding/accessibility
  settings
- `~/.local/state/omarchy/global-menu/` — built Qt style plugin, cleanup helper,
  saved Qt environment originals
- `~/.local/state/omarchy/global-menu-web-menus.json` and
  `~/.local/state/omarchy/global-menu-dynamic-menus.json` — cached menu models
  (mode `0600`)
- `$XDG_RUNTIME_DIR/omarchy-global-menu-<user>.sock` — backend Unix socket
  (owner-only runtime directory, mode `0600`)

Disabling the plugin stops/removes the service, removes the Qt environment
files/profile blocks, and restores `hyprctl` environment values while keeping
menu caches for faster re-enable. Removing the plugin runs the full cleanup
helper stored under `~/.local/state/omarchy/global-menu/cleanup`, deletes the
caches/state directory, and unloads the plugin. Persistent VS Code and GTK app
settings are left as documented below and can be reverted manually.

## Update

```bash
omarchy plugin update tenzin.omarchy-global-menu
```

## Remove

```bash
omarchy plugin remove tenzin.omarchy-global-menu
```

Removal disables and unloads the plugin, stops and removes the backend systemd
service, removes the Qt style environment entries and profile blocks, deletes
runtime helper files and cached menu models, and removes the plugin directory.
The cleanup helper is stored under
`~/.local/state/omarchy/global-menu/cleanup` so it can finish cleaning up after
the plugin directory has been deleted. On disable (without removal), the backend
service and Qt environment entries are removed while cached menu models remain
for a faster re-enable.

## Automatic menu detection / enabling accessibility

No per-application menu definitions are needed:

- **Firefox / Firefox-family** menus come directly from AT-SPI.
- **VS Code / VSCodium / Cursor / Electron** need renderer accessibility
  enabled. The service writes `"editor.accessibilitySupport": "on"` to
  existing editor settings and `"force-renderer-accessibility": true` to
  existing `argv.json` files on startup and when an editor window is focused.
  If an editor is already running when these settings are first added, restart
  that editor once so it starts with accessibility enabled. After that the
  real menu items, submenus, checkmarks, shortcuts and commands come from the
  app's own accessibility menu tree. VS Code/VSCodium's custom web menu bar is
  also supported: the hidden custom menu bar is briefly revealed and read
  through AT-SPI, then dismissed with accessibility actions and Escape only
  while focused. Extracted custom menus are cached in memory per window and
  persistently in `~/.local/state/omarchy/global-menu-web-menus.json` (keyed
  by app version and settings/extensions stamp), so reopening VSCodium or
  opening new windows shows the real menus immediately without visibly
  clicking through application menus again. Chromium/Electron lazy native
  menus, button-based Electron menu bars, and lazily populated AT-SPI menus
  such as Firefox's XUL menu bar are also cached persistently in
  `~/.local/state/omarchy/global-menu-dynamic-menus.json` keyed by app
  version/executable stamp, so only the first discovery of a new app version
  briefly opens its in-app menus to read them. Cached static menu entries
  populate their own accessible children on demand when an item is invoked.
- **Qt Widgets applications** (qv4l2, CMake GUI, OBS Studio, Kdenlive, ...)
  expose their real menus through AT-SPI using a dedicated `popup menu`
  container role, which the backend now flattens into nested submenus.
- **GTK applications** exposing `org.gtk.Actions` (such as Ghostty, Document
  Viewer, GNOME Disks, Lutris) get their menus automatically from those
  actions; no app-specific code is required.
- Other apps fall back to the standard generic menu bar.

## Native menu bar hiding

While the plugin is active, the focused app's own menu bar is hidden using the
best mechanism available for its toolkit:

- **VS Code family** (`Code`, `Code - OSS`, `Code - Insiders`, `VSCodium`,
  `Cursor`, `Windsurf`): writes `"window.menuBarVisibility": "hidden"` and
  `"editor.accessibilitySupport": "on"` to existing `User/settings.json`
  files, and `"force-renderer-accessibility": true` to existing `argv.json`
  files. The editor must be restarted once after the settings are first added.
- **KDE/KXmlGui apps** (e.g. Kdenlive): invokes a checked “Show Menubar” /
  “Show Menu Bar” accessibility action once per window.
- **All Qt Widgets apps** (OBS Studio, qv4l2, CMake GUI, Kdenlive, …):
  `global-menu-setup.sh --setup` builds a small Qt proxy-style plugin from
  `qtstyle/main.cpp` into
  `~/.local/state/omarchy/global-menu/qtstyle/styles/libomarchyglobalmenu.so`
  when Qt6 build tools are available (outside the plugin directory, so the
  shell's plugin watcher does not reload in a loop). It wraps Omarchy's
  `qtengine` style and hides every `QMenuBar` while keeping Qt's accessible
  menu tree intact. The script wires `QT_PLUGIN_PATH` and
  `QT_STYLE_OVERRIDE=omarchyglobalmenu` into
  `~/.bash_profile`, `~/.bashrc`,
  `~/.config/environment.d/90-omarchy-global-menu.conf`, and `hyprctl setenv`.
  Existing running Qt apps must be restarted once to pick up the style plugin.
- **GTK3 apps**: appends a scoped `menubar` / `menubar > menuitem` rule to
  `~/.config/gtk-3.0/gtk.css` (Emacs, Xournal++, Print Settings menu labels)
  and sets `gtk-shell-shows-menubar=1` in GTK3/GTK4 `settings.ini`. Existing
  CSS is preserved.
- **Firefox-family apps** hide their menu bar by default on Linux.
- Apps that draw custom menus inside their client area without a helper have
  no external toolkit menu bar to hide.

Existing comments and formatting in edited settings files are preserved.
Standard plugin removal removes the Qt style environment blocks, environment.d
file, profile entries, and the plugin directory (including the built style
plugin). To revert VS Code or GTK settings manually, see below.

These are the applications' own persistent settings, so the hidden menu bar
stays hidden even if the plugin is later removed. To show the native menu bar
again, set `"window.menuBarVisibility": "visible"` in the editor's
`User/settings.json` (and optionally remove `"editor.accessibilitySupport":
"on"` / `"force-renderer-accessibility": true`), set
`gtk-shell-shows-menubar=0` in `~/.config/gtk-3.0/settings.ini` and
`~/.config/gtk-4.0/settings.ini`, remove the
`/* omarchy-global-menu: hide native GTK3 menu bars */` block from
`~/.config/gtk-3.0/gtk.css`, and restart Qt apps.

## Configuration

Per-widget settings live in the entry in `~/.config/omarchy/shell.json`:

```json
{
  "id": "tenzin.omarchy-global-menu",
  "showAppName": true,
  "menuSpacing": 12,
  "fontFamily": "Adwaita Sans",
  "manageNativeMenuBars": true,
  "allowKeyboardFallback": true
}
```

- `manageNativeMenuBars` (default `true`): when `false`, the backend will not
  write VS Code/GTK settings or CSS and will not invoke the checked “Show
  Menubar” accessibility action. The global menu still reads application menus,
  but native menu bars are left untouched. Qt style environment setup performed
  by `global-menu-setup.sh` is controlled separately by enable/disable.
- `allowKeyboardFallback` (default `true`): when `false`, the backend never
  invokes `wtype` for synthetic shortcuts (`Alt+F`, `Escape`, `Return`). Some
  lazy Chromium/Electron menus may then stay unprimed or open longer.

## Compatibility and limitations

- AT-SPI discovery depends on application accessibility support. The backend
  registers as an AT-SPI event listener and enables `org.a11y.Status` while
  running, which lets Qt/Electron/GTK apps expose their trees.
- Chromium/Electron menus are lazy: the first menu discovery briefly opens
  each top-level menu through the accessibility tree and closes it again via
  accessibility actions. The resulting menu model is cached per window, and
  window switches immediately reuse the cached model while refreshing it in
  the background. Background refreshes never re-prime hidden native menus, and
  failed priming attempts are rate-limited so a native menu cannot stay popped
  open after switching workspaces.
- Parameterized GTK actions are skipped by the generic GTK Actions provider
  because they cannot be invoked without arguments.
- Native menu hiding covers VS Code-family settings, KDE/KXmlGui “Show
  Menubar” actions, Qt Widgets apps via the proxy-style plugin (verified on
  qv4l2, CMake GUI, OBS Studio and Kdenlive with menus still exposed through
  AT-SPI), and classic GTK3 menu bars via user CSS. Qt apps already running
  before installation need a restart to load the new style plugin. Apps that
  draw custom menus inside their own client area without a supported helper
  have no external toolkit menu bar to hide.
- The backend reads `/proc/<pid>/exe`, `/proc/<pid>/cmdline`, and
  `/proc/<pid>/task/*/children` for process identification and app cache
  fingerprints. It only activates items in the currently focused application
  and restricts its Unix socket to the current user.
- The backend can use `wtype` to send `Alt+F`, `Escape`, or `Return` only while
  the target window is focused. Set `"allowKeyboardFallback": false` in the
  widget settings to disable synthetic keyboard input entirely.
- Canonical `com.canonical.AppMenu.Registrar` is X11/XID-oriented and is not
  assumed to work on Wayland.

## Verified applications

The backend was exercised headlessly inside Weston (plus Firefox, Ghostty and
VSCodium live on Hyprland) against the installed desktop applications:

| Provider | Applications |
| --- | --- |
| AT-SPI (real menus) | Firefox, VSCodium (custom web menubar + lazy Electron menus), Emacs, Xournal++, Print Settings, qv4l2, CMake GUI, OBS Studio, Kdenlive |
| GTK Actions | Ghostty, Document Viewer (Papers), GNOME Disks, Lutris |
| Standard fallback | Files (Folio), Media Viewer, LocalSend, Moonlight, Fcitx configuration, Remote Omarchy, Herdr, disktree, OpenVPN GUI, lstopo, Bruno, Bitwarden, T3 Code, Zed, Godot, Blender, RubyMine, JetBrains Toolbox |

Menu activation was verified live for AT-SPI static paths (qv4l2 `File -> Quit`),
GTK Actions (Papers `Quit`), the generic fallback (`Toggle Floating`), and
nested lazy Chromium submenu paths in unit tests. `qvidcap` failed to create a
window in the headless test environment (OpenGL initialization error); `uuctl`
requires `dmenu`; `fcitx5-configtool` opens an error dialog because the Qt
configuration package is not installed.

## Testing

```bash
python -m unittest discover -s tests -v
```
