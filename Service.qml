import QtQuick
import Quickshell
import Quickshell.Io

Item {
  id: root

  readonly property string home: Quickshell.env("HOME")
  readonly property string pluginId: "tenzin.omarchy-global-menu"
  readonly property string script: home + "/.config/omarchy/plugins/" + root.pluginId + "/global-menu-setup.sh"
  readonly property string cleanupHelper: (Quickshell.env("XDG_STATE_HOME") || home + "/.local/state") + "/omarchy/global-menu/cleanup"

  Process {
    id: setupProc
    command: ["timeout", "60", "bash", root.script, "--setup"]
  }

  Component.onCompleted: setupProc.running = true

  // The helper lives outside the plugin directory so removal can still clean
  // up the service, environment files, profile blocks, and caches after
  // omarchy plugin remove deletes the plugin folder.
  Component.onDestruction: Quickshell.execDetached([
    "bash", "-c",
    'p="$1"; [[ ! -L "$p" && -f "$p" && -x "$p" ]] && exec "$p" --cleanup-after-unload',
    "bash", root.cleanupHelper
  ])
}
