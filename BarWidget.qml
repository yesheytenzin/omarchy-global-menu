import QtQuick
import Quickshell
import Quickshell.Hyprland
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "tenzin.omarchy-global-menu"

  readonly property string socketPath: Quickshell.env("XDG_RUNTIME_DIR") +
    "/omarchy-global-menu-" + Quickshell.env("USER") + ".sock"
  readonly property bool appNameVisible: setting("showAppName", true)
  readonly property real menuSpacingSetting: Number(setting("menuSpacing", 12))
  readonly property string sansFamily: String(setting("fontFamily", "Adwaita Sans"))
  readonly property int menuFontPx: Math.max(11, Number(Style.font.body) || 12)
  readonly property int accelFontPx: Math.max(10, Number(Style.font.bodySmall) || 11)
  readonly property int barFontPx: Math.max(12, Number(Style.font.subtitle) || 13)
  readonly property int rowHeight: Math.max(24, Math.round(Style.spacing.popupRowHeight || 28))
  readonly property int separatorHeight: Math.max(7, Math.round(Style.spacing.lg || 8))
  readonly property int popupMargin: Math.max(4, Math.round(Style.gapsOut || 5))
  readonly property int panelPadding: Math.max(2, Math.round(Style.spacing.sm || 4))
  readonly property int panelOverlap: Math.max(0, Math.round(Style.normalBorderWidth || 0))
  readonly property int rowPadLeft: Math.max(8, Math.round(Style.spacing.controlPaddingX || 10))
  readonly property int rowPadRight: Math.max(8, Math.round(Style.spacing.controlPaddingX || 10))
  readonly property int markSlot: Math.max(12, Math.round(Style.space(14)))
  readonly property int markGap: Math.max(2, Math.round(Style.spacing.xs || 3))
  readonly property int accelGap: Math.max(8, Math.round(Style.space(14)))
  readonly property int minMainPanelWidth: Style.space(170)
  readonly property int minSubPanelWidth: Style.space(140)

  property var appMenu: ({})
  readonly property string appName: {
    var name = appMenu.appName || ""
    return String(name).replace(/<[^>]*>/g, "")
  }
  readonly property var menuModel: Array.isArray(appMenu.menus) ? appMenu.menus : []
  readonly property bool firstMenuIsApp: menuModel.length > 0 &&
    String(menuModel[0].label || "").toLowerCase() === root.appName.toLowerCase()

  readonly property color foregroundColor: root.bar ? root.bar.barForeground : Commons.Color.foreground
  readonly property color popupText: Commons.Color.popups.text
  readonly property color accentColor: Commons.Color.accent
  readonly property color separatorColor: Util.alpha(Commons.Color.popups.text, 0.12)
  readonly property var popupBorderSpec: Border.surfaceSpec(
    "popups", "border", Commons.Color.popups.border, Style.normalBorderWidth)
  readonly property int panelBorderX: Math.round(
    Border.left(root.popupBorderSpec) + Border.right(root.popupBorderSpec))
  readonly property int panelBorderY: Math.round(
    Border.top(root.popupBorderSpec) + Border.bottom(root.popupBorderSpec))

  // ------------------------------------------------------------ state

  property var openMenuEntriesCache: []
  property int activeMenuIndex: -1
  property Item anchorItem: null
  property bool popupOpen: false
  property var openPath: []
  property int hoverColumn: -1
  property int hoverRow: -1
  property bool kbdActive: false
  property int kbdColumn: 0
  property int kbdRow: -1

  visible: !vertical && (root.appName !== "" || root.menuModel.length > 0)
  implicitWidth: row.implicitWidth + Style.space(8)
  implicitHeight: barSize

  FontMetrics {
    id: menuMetrics
    font.family: root.sansFamily
    font.pixelSize: root.menuFontPx
  }
  FontMetrics {
    id: accelMetrics
    font.family: root.sansFamily
    font.pixelSize: root.accelFontPx
  }

  // ------------------------------------------------------------ helpers

  function openMenuEntries() {
    if (root.activeMenuIndex < 0 || root.activeMenuIndex >= root.menuModel.length) return []
    var menu = root.menuModel[root.activeMenuIndex]
    return menu && Array.isArray(menu.children) ? menu.children : []
  }

  function panelWidthLimit(level) {
    var screenW = root.screenWidth
    var usable = Math.max(Style.space(120), Math.round(screenW - root.popupMargin * 2))
    var cap = level === 0
      ? Math.min(Style.space(380), Math.round(screenW * 0.36))
      : Math.min(Style.space(320), Math.round(screenW * 0.28))
    var floorWidth = level === 0 ? root.minMainPanelWidth : root.minSubPanelWidth
    return Math.max(Math.min(floorWidth, usable), Math.min(cap, usable))
  }

  function makeColumn(entries, level, maxOuterWidth, minOuterWidth) {
    var panelPad = root.panelPadding
    var borderX = root.panelBorderX
    var borderY = root.panelBorderY
    var innerMin = Math.max(Style.space(60), minOuterWidth - panelPad * 2 - borderX)
    var innerMax = Math.max(innerMin, maxOuterWidth - panelPad * 2 - borderX)
    var maxLabelW = 0
    var maxAccelW = 0
    var totalRowsHeight = 0
    var hasMark = false
    var rows = []
    var i

    for (i = 0; i < entries.length; i++) {
      var entry = entries[i] || {}
      if (entry.separator) {
        rows.push({
          "separator": true,
          "entry": entry,
          "colIndex": level,
          "rowIndex": i,
          "height": root.separatorHeight,
          "top": totalRowsHeight,
          "rowWidth": 0,
          "labelWidth": 0,
          "hasMark": false,
          "hasChildren": false,
          "checked": false,
          "enabled": false,
          "label": "",
          "accelerator": ""
        })
        totalRowsHeight += root.separatorHeight
        continue
      }
      var label = String(entry.label || "")
      var accel = String(entry.accelerator || "")
      var children = Array.isArray(entry.children) ? entry.children : []
      var childHasChildren = children.length > 0
      var checked = entry.checked === true
      if (checked || childHasChildren) hasMark = true
      var labelW = menuMetrics.advanceWidth(label)
      var accelW = accel !== "" ? accelMetrics.advanceWidth(accel) : 0
      if (labelW > maxLabelW) maxLabelW = labelW
      if (accelW > maxAccelW) maxAccelW = accelW
      rows.push({
        "separator": false,
        "entry": entry,
        "colIndex": level,
        "rowIndex": i,
        "height": root.rowHeight,
        "top": totalRowsHeight,
        "rowWidth": 0,
        "labelWidth": 0,
        "hasMark": false,
        "hasChildren": childHasChildren,
        "checked": checked,
        "enabled": entry.enabled !== false,
        "label": label,
        "accelerator": accel
      })
      totalRowsHeight += root.rowHeight
    }

    var desiredInner = maxLabelW +
      (maxAccelW > 0 ? root.accelGap + maxAccelW : 0) +
      root.markGap + root.markSlot + root.rowPadLeft + root.rowPadRight
    var innerWidth = Math.ceil(Math.min(innerMax, Math.max(innerMin, desiredInner)))
    var labelWidth = Math.max(Style.space(20), innerWidth - root.rowPadLeft - root.rowPadRight -
      root.markSlot - root.markGap - (maxAccelW > 0 ? root.accelGap + maxAccelW : 0))
    for (i = 0; i < rows.length; i++) {
      if (rows[i].separator) continue
      rows[i].hasMark = hasMark
      rows[i].rowWidth = innerWidth
      rows[i].labelWidth = labelWidth
    }

    var outerWidth = innerWidth + panelPad * 2 + borderX
    var viewportMax = Math.max(root.rowHeight, root.maxColumnHeight - panelPad * 2 - borderY)
    var viewportHeight = Math.min(totalRowsHeight, viewportMax)
    var outerHeight = Math.max(root.rowHeight, viewportHeight) + panelPad * 2 + borderY
    return {
      "entries": entries,
      "rows": rows,
      "width": outerWidth,
      "height": outerHeight,
      "contentHeight": totalRowsHeight,
      "innerWidth": innerWidth,
      "level": level
    }
  }

  function buildColumns() {
    var result = []
    var entries = root.openMenuEntries()
    if (!entries || entries.length === 0) return result
    var maxTotalWidth = Math.max(root.minSubPanelWidth,
      Math.round(root.screenWidth - root.popupMargin * 2))
    var usedWidth = 0
    var level = 0
    var currentEntries = entries
    while (currentEntries && currentEntries.length > 0) {
      var minOuter = level === 0 ? root.minMainPanelWidth : root.minSubPanelWidth
      var cap = root.panelWidthLimit(level)
      var available = Math.max(minOuter,
        maxTotalWidth - usedWidth + (level > 0 ? root.panelOverlap : 0))
      var maxOuter = Math.max(minOuter, Math.min(cap, available))
      var column = root.makeColumn(currentEntries, level, maxOuter, minOuter)
      result.push(column)
      usedWidth = usedWidth + column.width - (level > 0 ? root.panelOverlap : 0)
      var path = root.openPath || []
      if (level >= path.length) break
      var rowIndex = Number(path[level])
      if (!isFinite(rowIndex) || rowIndex < 0 || rowIndex >= column.entries.length) break
      var entry = column.entries[rowIndex]
      if (!entry || !Array.isArray(entry.children) || entry.children.length === 0) break
      currentEntries = entry.children
      level += 1
    }
    return result
  }

  readonly property var columns: root.buildColumns()
  readonly property var popupScreen: {
    var item = root.anchorItem
    var win = item && item.QsWindow ? item.QsWindow.window : null
    return win ? win.screen : null
  }
  readonly property real screenWidth: root.popupScreen ? root.popupScreen.width : 1920
  readonly property real screenHeight: root.popupScreen ? root.popupScreen.height : 1080
  readonly property real maxColumnHeight: {
    var inset = root.barSize + root.popupMargin * 2 + Style.space(60)
    return Math.max(Style.space(160),
      Math.round(Math.min(Style.space(820), root.screenHeight - inset)))
  }

  function panelX(index) {
    var cols = root.columns
    if (index <= 0 || !cols || index >= cols.length) return 0
    return root.panelX(index - 1) + cols[index - 1].width - root.panelOverlap
  }

  function panelY(index) {
    var cols = root.columns
    if (index <= 0 || !cols || index >= cols.length) return 0
    var previousY = root.panelY(index - 1)
    var parentColumn = cols[index - 1]
    var rowIndex = Number(root.openPath[index - 1])
    var parentRow = parentColumn && parentColumn.rows ? parentColumn.rows[rowIndex] : null
    var baseY = previousY + (parentRow ? parentRow.top : 0)
    var maxY = Math.max(0, root.maxColumnHeight - cols[index].height)
    return Math.max(0, Math.min(baseY, maxY))
  }

  readonly property real layoutWidth: {
    var cols = root.columns
    if (!cols || cols.length === 0) return 0
    var widest = 0
    for (var i = 0; i < cols.length; i++) {
      var right = root.panelX(i) + cols[i].width
      if (right > widest) widest = right
    }
    return widest
  }

  readonly property real layoutHeight: {
    var cols = root.columns
    if (!cols || cols.length === 0) return 0
    var tallest = 0
    for (var i = 0; i < cols.length; i++) {
      var bottom = root.panelY(i) + cols[i].height
      if (bottom > tallest) tallest = bottom
    }
    return tallest
  }

  function samePath(first, second) {
    if (!first || !second || first.length !== second.length) return false
    for (var i = 0; i < first.length; i++) {
      if (Number(first[i]) !== Number(second[i])) return false
    }
    return true
  }

  function firstSelectableRow(column, start, direction) {
    if (!column) return -1
    var rows = column.rows
    var i = start
    while (i >= 0 && i < rows.length) {
      if (!rows[i].separator && rows[i].enabled) return i
      i += direction
    }
    return -1
  }

  // ------------------------------------------------------------ interaction

  function openMenu(index, anchor) {
    if (index < 0 || index >= root.menuModel.length) return
    var menu = root.menuModel[index]
    var children = menu && Array.isArray(menu.children) ? menu.children : []
    if (children.length === 0) return
    var target = anchor
    if (!target && menuRepeater && typeof menuRepeater.itemAt === "function") {
      target = menuRepeater.itemAt(index)
    }
    root.activeMenuIndex = index
    root.anchorItem = target || null
    root.openPath = []
    root.hoverColumn = -1
    root.hoverRow = -1
    root.kbdActive = false
    root.kbdColumn = 0
    root.kbdRow = -1
    root.popupOpen = true
    Qt.callLater(function() {
      if (root.popupOpen) {
        keyCatcher.forceActiveFocus()
      }
    })
  }

  function close() {
    if (!root.popupOpen) return
    root.popupOpen = false
    root.hoverColumn = -1
    root.hoverRow = -1
    root.kbdActive = false
    root.kbdRow = -1
  }

  function onRowHover(columnIndex, rowIndex) {
    if (!root.popupOpen) return
    var cols = root.columns
    if (columnIndex < 0 || columnIndex >= cols.length) return
    var rows = cols[columnIndex].rows
    if (rowIndex < 0 || rowIndex >= rows.length) return
    var rowData = rows[rowIndex]
    if (!rowData || rowData.separator) return

    root.hoverColumn = columnIndex
    root.hoverRow = rowIndex
    root.kbdActive = false
    root.kbdColumn = columnIndex
    root.kbdRow = rowIndex

    if (rowData.hasChildren) {
      if (root.openPath[columnIndex] === rowIndex && root.openPath.length > columnIndex) return
      var nextPath = root.openPath.slice(0, columnIndex)
      nextPath.push(rowIndex)
      if (!root.samePath(nextPath, root.openPath)) root.openPath = nextPath
    } else if (root.openPath.length > columnIndex) {
      root.openPath = root.openPath.slice(0, columnIndex)
    }
  }

  function activateRow(rowData) {
    if (!rowData || rowData.separator || !rowData.entry) return
    if (!rowData.enabled) return
    if (rowData.hasChildren) {
      var nextPath = root.openPath.slice(0, rowData.colIndex)
      nextPath.push(rowData.rowIndex)
      if (!root.samePath(nextPath, root.openPath)) root.openPath = nextPath
      root.kbdActive = false
      return
    }
    var path = rowData.entry.path || []
    root.close()
    root.activate(path)
  }

  function moveKbd(direction) {
    var cols = root.columns
    if (!cols || cols.length === 0) return
    if (!root.kbdActive) {
      var colIndex = 0
      var rowIndex = -1
      if (root.hoverColumn >= 0 && root.hoverColumn < cols.length &&
          root.hoverRow >= 0 && root.hoverRow < cols[root.hoverColumn].rows.length) {
        colIndex = root.hoverColumn
        rowIndex = root.hoverRow
      }
      var current = cols[colIndex]
      var start = rowIndex >= 0 ? rowIndex + direction : (direction > 0 ? 0 : current.rows.length - 1)
      var found = root.firstSelectableRow(current, start, direction)
      if (found < 0 && rowIndex >= 0) found = rowIndex
      if (found < 0) return
      root.kbdActive = true
      root.kbdColumn = colIndex
      root.kbdRow = found
      root.syncSubmenuForKbd(colIndex, found)
      return
    }
    var currentCol = root.kbdColumn
    if (currentCol < 0 || currentCol >= cols.length) return
    var rows = cols[currentCol].rows
    var next = root.firstSelectableRow(cols[currentCol], root.kbdRow + direction, direction)
    if (next < 0) {
      // Wrap inside the column when already at an edge.
      next = root.firstSelectableRow(cols[currentCol], direction > 0 ? 0 : rows.length - 1, direction)
    }
    if (next < 0) return
    root.kbdRow = next
    root.syncSubmenuForKbd(currentCol, next)
  }

  function syncSubmenuForKbd(columnIndex, rowIndex) {
    var cols = root.columns
    if (columnIndex < 0 || columnIndex >= cols.length) return
    var rows = cols[columnIndex].rows
    if (rowIndex < 0 || rowIndex >= rows.length) return
    var rowData = rows[rowIndex]
    if (!rowData || rowData.separator) return
    if (rowData.hasChildren) {
      if (root.openPath[columnIndex] === rowIndex && root.openPath.length > columnIndex) return
      var nextPath = root.openPath.slice(0, columnIndex)
      nextPath.push(rowIndex)
      root.openPath = nextPath
    } else if (root.openPath.length > columnIndex) {
      root.openPath = root.openPath.slice(0, columnIndex)
    }
  }

  function openKbdSubmenu() {
    if (!root.kbdActive) return
    var cols = root.columns
    if (root.kbdColumn < 0 || root.kbdColumn >= cols.length) return
    if (root.kbdColumn < cols.length - 1) {
      root.kbdColumn += 1
      root.kbdRow = root.firstSelectableRow(cols[root.kbdColumn], 0, 1)
      return
    }
    var rows = cols[root.kbdColumn].rows
    var rowData = rows[root.kbdRow]
    if (!rowData || !rowData.hasChildren) return
    var nextPath = root.openPath.slice(0, root.kbdColumn)
    nextPath.push(root.kbdRow)
    root.openPath = nextPath
    var newCols = root.columns
    if (newCols.length > root.kbdColumn + 1) {
      root.kbdColumn += 1
      root.kbdRow = root.firstSelectableRow(newCols[root.kbdColumn], 0, 1)
    }
  }

  function closeKbdSubmenu() {
    if (!root.kbdActive) return
    if (root.kbdColumn <= 0) return
    var parentIndex = root.openPath[root.kbdColumn - 1]
    root.openPath = root.openPath.slice(0, root.kbdColumn - 1)
    root.kbdColumn -= 1
    root.kbdRow = parentIndex !== undefined ? Number(parentIndex) : root.kbdRow
  }

  function handleKey(event) {
    if (!root.popupOpen) return
    var key = event.key
    if (key === Qt.Key_Escape) {
      root.close()
      event.accepted = true
    } else if (key === Qt.Key_Down) {
      root.moveKbd(1)
      event.accepted = true
    } else if (key === Qt.Key_Up) {
      root.moveKbd(-1)
      event.accepted = true
    } else if (key === Qt.Key_Right) {
      if (!root.kbdActive) root.moveKbd(1)
      root.openKbdSubmenu()
      event.accepted = true
    } else if (key === Qt.Key_Left) {
      root.closeKbdSubmenu()
      event.accepted = true
    } else if (key === Qt.Key_Return || key === Qt.Key_Enter || key === Qt.Key_Space) {
      var cols = root.columns
      if (root.kbdActive && root.kbdColumn >= 0 && root.kbdColumn < cols.length) {
        var rows = cols[root.kbdColumn].rows
        if (root.kbdRow >= 0 && root.kbdRow < rows.length) root.activateRow(rows[root.kbdRow])
      }
      event.accepted = true
    }
  }

  function activate(path) {
    if (!socket.connected) return
    socket.write(JSON.stringify({ "command": "activate", "path": path }) + "\n")
  }

  onAppMenuChanged: {
    if (root.popupOpen) root.close()
  }

  // ------------------------------------------------------------ bar row

  Row {
    id: row
    anchors.verticalCenter: parent.verticalCenter
    anchors.left: parent.left
    anchors.leftMargin: Style.space(4)
    spacing: Math.max(0, Math.round(root.menuSpacingSetting * 0.25))

    Text {
      visible: root.appNameVisible && root.appName !== "" && !root.firstMenuIsApp
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      text: root.appName
      color: root.foregroundColor
      font.family: root.sansFamily
      font.pixelSize: root.barFontPx
      font.weight: Font.DemiBold
    }

    Repeater {
      id: menuRepeater
      model: root.menuModel

      WidgetButton {
        id: menuButton
        required property var modelData
        required property int index
        readonly property bool isOpen: root.popupOpen && root.activeMenuIndex === index
        readonly property bool isHovered: menuHover.hovered
        readonly property bool isAppMenu: index === 0 && root.firstMenuIsApp
        implicitWidth: Math.ceil(menuText.implicitWidth) + 20
        implicitHeight: root.barSize
        bar: root.bar
        text: ""
        hasVisualContent: true
        activeFocusOnTab: true

        Keys.onPressed: function(event) {
          if (event.key === Qt.Key_Return || event.key === Qt.Key_Space) {
            if (root.popupOpen && root.activeMenuIndex === index) root.close()
            else root.openMenu(index, menuButton)
            event.accepted = true
          } else if (event.key === Qt.Key_Escape) {
            root.close()
            event.accepted = true
          } else if (event.key === Qt.Key_Down) {
            if (!root.popupOpen) root.openMenu(index, menuButton)
            event.accepted = true
          }
        }

        Rectangle {
          id: buttonPill
          anchors.fill: parent
          anchors.topMargin: Math.max(2, Math.round((root.barSize - 22) / 2))
          anchors.bottomMargin: anchors.topMargin
          radius: 6
          color: menuButton.isOpen
            ? Util.alpha(root.foregroundColor, 0.16)
            : menuButton.isHovered
              ? Util.alpha(root.foregroundColor, 0.085)
              : "transparent"

          Behavior on color {
            ColorAnimation { duration: Style.duration(110) }
          }
        }

        Text {
          id: menuText
          anchors.centerIn: parent
          textFormat: Text.PlainText
          text: String(menuButton.modelData.label || "")
          color: root.foregroundColor
          font.family: root.sansFamily
          font.pixelSize: root.barFontPx
          font.weight: menuButton.isAppMenu ? Font.DemiBold : Font.Normal
        }

        HoverHandler {
          id: menuHover
          onHoveredChanged: {
            if (hovered && root.popupOpen && root.activeMenuIndex !== index) {
              root.openMenu(index, menuButton)
            }
          }
        }

        onPressed: function(button) {
          if (button !== Qt.LeftButton) return
          if (root.popupOpen && root.activeMenuIndex === index) root.close()
          else root.openMenu(index, menuButton)
        }
      }
    }
  }

  // ------------------------------------------------------------ socket

  Socket {
    id: socket
    path: root.socketPath
    connected: true
    parser: SplitParser {
      splitMarker: "\n"
      onRead: function(data) {
        if (!data) return
        try {
          var parsed = JSON.parse(data)
          if (parsed && parsed.type === "menu") root.appMenu = parsed
        } catch (error) {}
      }
    }
  }

  Timer {
    interval: 500
    repeat: true
    running: !socket.connected
    onTriggered: socket.connected = true
  }

  // ------------------------------------------------------------ popup

  PopupWindow {
    id: popup
    visible: root.popupOpen || contentRoot.opacity > 0.001
    color: "transparent"
    grabFocus: root.popupOpen

    readonly property var anchorWindow: root.anchorItem && root.anchorItem.QsWindow
      ? root.anchorItem.QsWindow.window : null

    implicitWidth: Math.ceil(root.layoutWidth + root.popupMargin * 2)
    implicitHeight: Math.ceil(root.layoutHeight + root.popupMargin * 2)

    property real reveal: root.popupOpen ? 1 : 0
    Behavior on reveal {
      NumberAnimation {
        duration: root.popupOpen ? Style.duration(140) : Style.duration(100)
        easing.type: Easing.OutCubic
      }
    }

    mask: Region { item: root.popupOpen ? contentRoot : null }

    function computeAnchorPosition() {
      var target = root.anchorItem
      if (!target) return { "x": 0, "y": 0 }
      var win = target.QsWindow ? target.QsWindow.window : null
      if (!win) return { "x": 0, "y": 0 }
      var tx = target.x
      var ty = target.y
      var th = target.height
      var tw = target.width
      var windowWidth = win.width
      var windowHeight = win.height
      var popupWidth = popup.implicitWidth
      var popupHeight = popup.implicitHeight
      var gap = 4
      var localX = 2 - root.popupMargin
      var localY = th + gap - root.popupMargin
      var position = root.bar ? root.bar.position : "top"
      if (position === "bottom") {
        localY = -popupHeight - gap + root.popupMargin
      } else if (position === "left") {
        localX = tw + gap - root.popupMargin
        localY = th / 2 - popupHeight / 2
      } else if (position === "right") {
        localX = -popupWidth - gap + root.popupMargin
        localY = th / 2 - popupHeight / 2
      }
      var point = win.contentItem.mapFromItem(target, localX, localY)
      if (position === "left" || position === "right") {
        point.y = Math.max(root.popupMargin,
          Math.min(point.y, windowHeight - popupHeight - root.popupMargin))
      } else {
        point.x = Math.max(root.popupMargin,
          Math.min(point.x, windowWidth - popupWidth - root.popupMargin))
      }
      void tx
      void ty
      return { "x": Math.round(point.x), "y": Math.round(point.y) }
    }

    readonly property var anchorPosition: computeAnchorPosition()

    anchor {
      window: popup.anchorWindow
      adjustment: PopupAdjustment.Slide
      edges: Edges.Top | Edges.Left
      gravity: Edges.Bottom | Edges.Right
      rect.width: 1
      rect.height: 1
      rect.x: popup.anchorPosition.x
      rect.y: popup.anchorPosition.y
    }

    HyprlandFocusGrab {
      active: root.popupOpen
      windows: popup.anchorWindow ? [popup, popup.anchorWindow] : [popup]
      onCleared: root.close()
    }

    Item {
      id: contentRoot
      anchors.fill: parent
      opacity: popup.reveal
      scale: 0.98 + 0.02 * popup.reveal
      transformOrigin: Item.TopLeft

      Repeater {
        model: root.columns

        BorderSurface {
          id: panel
          required property var modelData
          required property int index
          readonly property var column: modelData
          x: root.popupMargin + root.panelX(index)
          y: root.popupMargin + root.panelY(index)
          width: column.width
          height: column.height
          radius: Style.cornerRadius
          color: Commons.Color.popups.background
          borderSpec: root.popupBorderSpec
          padding: root.panelPadding

          Flickable {
            id: flickable
            x: panel.contentLeftInset
            y: panel.contentTopInset
            width: Math.max(0, panel.width - panel.contentLeftInset - panel.contentRightInset)
            height: Math.max(0, panel.height - panel.contentTopInset - panel.contentBottomInset)
            contentWidth: width
            contentHeight: rowsColumn.implicitHeight
            boundsBehavior: Flickable.StopAtBounds
            clip: true
            interactive: contentHeight > height

            Column {
              id: rowsColumn
              width: flickable.width
              spacing: 0

              Repeater {
                model: panel.column.rows

                Item {
                  id: rowSlot
                  required property var modelData
                  readonly property bool rowHovered: rowMouse.containsMouse
                  readonly property bool highlighted: !modelData.separator && modelData.enabled &&
                    (rowHovered || (root.kbdActive &&
                      root.kbdColumn === modelData.colIndex &&
                      root.kbdRow === modelData.rowIndex))
                  width: panel.column.innerWidth
                  height: modelData.height

                  Rectangle {
                    visible: !rowSlot.modelData.separator
                    x: 0
                    y: 0
                    width: rowSlot.width
                    height: root.rowHeight
                    radius: Style.cornerRadius
                    color: rowSlot.highlighted ? Style.hoverFill : "transparent"
                    antialiasing: true

                    Text {
                      anchors.verticalCenter: parent.verticalCenter
                      x: root.rowPadLeft
                      width: rowSlot.modelData.labelWidth
                      textFormat: Text.PlainText
                      text: rowSlot.modelData.label
                      elide: Text.ElideRight
                      wrapMode: Text.NoWrap
                      color: root.popupText
                      opacity: rowSlot.modelData.enabled ? 1 : 0.45
                      font.family: root.sansFamily
                      font.pixelSize: root.menuFontPx
                      font.weight: Font.Normal
                    }

                    Text {
                      visible: rowSlot.modelData.accelerator !== ""
                      anchors.verticalCenter: parent.verticalCenter
                      anchors.right: parent.right
                      anchors.rightMargin: root.rowPadRight + root.markSlot + root.markGap
                      textFormat: Text.PlainText
                      text: rowSlot.modelData.accelerator
                      color: Util.alpha(Commons.Color.muted, rowSlot.modelData.enabled ? 0.95 : 0.4)
                      font.family: root.sansFamily
                      font.pixelSize: root.accelFontPx
                    }

                    Text {
                      visible: rowSlot.modelData.hasMark &&
                        (rowSlot.modelData.checked || rowSlot.modelData.hasChildren)
                      anchors.verticalCenter: parent.verticalCenter
                      anchors.right: parent.right
                      anchors.rightMargin: root.rowPadRight
                      width: root.markSlot
                      horizontalAlignment: Text.AlignHCenter
                      textFormat: Text.PlainText
                      text: rowSlot.modelData.checked
                        ? "✓"
                        : (rowSlot.modelData.hasChildren
                          ? (Commons.I18n.rightToLeft ? "‹" : "›") : "")
                      color: rowSlot.modelData.checked ? root.accentColor : root.popupText
                      opacity: rowSlot.modelData.enabled ? 1 : 0.45
                      font.family: root.sansFamily
                      font.pixelSize: root.menuFontPx
                      font.weight: rowSlot.modelData.hasChildren && !rowSlot.modelData.checked
                        ? Font.DemiBold : Font.Normal
                    }
                  }

                  Rectangle {
                    visible: rowSlot.modelData.separator
                    x: 0
                    y: Math.round((rowSlot.height - 1) / 2)
                    width: rowSlot.width
                    height: 1
                    color: root.separatorColor
                  }

                  MouseArea {
                    id: rowMouse
                    anchors.fill: parent
                    enabled: !rowSlot.modelData.separator
                    hoverEnabled: true
                    acceptedButtons: Qt.LeftButton
                    cursorShape: rowSlot.modelData.enabled
                      ? Qt.PointingHandCursor : Qt.ArrowCursor
                    onEntered: {
                      if (!rowSlot.modelData.separator) {
                        root.onRowHover(rowSlot.modelData.colIndex, rowSlot.modelData.rowIndex)
                      }
                    }
                    onClicked: root.activateRow(rowSlot.modelData)
                  }
                }
              }
            }
          }
        }
      }
    }

    Item {
      id: keyCatcher
      anchors.fill: parent
      focus: true
      Keys.onPressed: function(event) { root.handleKey(event) }
    }
  }
}
