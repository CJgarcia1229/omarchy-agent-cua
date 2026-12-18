import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "TextSanitizer.js" as TextSanitizer

Panel {
  id: root
  moduleName: "io.github.cjgarcia1229.agent-cua"
  ipcTarget: "io.github.cjgarcia1229.agent-cua"

  // Preview override for `omarchy agent look plugin --set previewMode=...`
  // Values: "" (live), "idle", "active", "offline"
  property string previewMode: ""

  readonly property string homeDir: Quickshell.env("HOME") || ""
  readonly property string stateHome: Quickshell.env("XDG_STATE_HOME") || (homeDir + "/.local/state")
  readonly property string telemetryPath: stateHome + "/omarchy-agent-cua/telemetry.json"
  readonly property string helperPath: Qt.resolvedUrl("bin/plugin-helper.py").toString().replace("file://", "")

  property var liveTelemetry: ({
    daemon: { online: true, plugin_ready: true, protocol_version: 3, lanes: [], active_sessions: 0 },
    workspaces: [],
    sandboxes: [],
    decider: {
      mode: "hybrid",
      active_backend: "local-heuristic",
      active_model: "heuristic-v1",
      avg_latency_ms: 0,
      bypass_rate_pct: 0,
      total_decisions: 0,
      backends_available: { "local-heuristic": true }
    },
    recent_events: []
  })
  property string statusBanner: ""
  property string errorBanner: ""
  property string pendingPayload: ""

  readonly property var effectiveTelemetry: {
    if (previewMode === "idle") {
      return {
        daemon: {
          online: true, plugin_ready: true, protocol_version: 3, active_sessions: 0,
          lanes: [
            { id: 0, seat: "Cua-Agent-1", reserved: false, lease_active: false, dispatches: 148 },
            { id: 1, seat: "Cua-Agent-2", reserved: false, lease_active: false, dispatches: 41 }
          ]
        },
        workspaces: [],
        sandboxes: [],
        decider: {
          mode: "hybrid", active_backend: "typesafe-jev", active_model: "jev-1.14.0",
          avg_latency_ms: 49, bypass_rate_pct: 63, total_decisions: 42,
          backends_available: { "local-heuristic": true, "typesafe-jev": true, "ollama": true, "openai-compat": false }
        },
        recent_events: []
      }
    }
    if (previewMode === "active") {
      return {
        daemon: {
          online: true, plugin_ready: true, protocol_version: 3, active_sessions: 2,
          lanes: [
            { id: 0, seat: "Cua-Agent-1", reserved: true, lease_active: true, dispatches: 214 },
            { id: 1, seat: "Cua-Agent-2", reserved: true, lease_active: false, dispatches: 89 }
          ]
        },
        workspaces: [
          { name: "cua-docs", slot: "docs", windows: 1, apps: ["gtk4-studio"] }
        ],
        sandboxes: [
          { name: "qt-export", host_workspace: "name:cua-sb-qt-export", width: 1280, height: 800, has_x11: true }
        ],
        decider: {
          mode: "hybrid", active_backend: "typesafe-jev", active_model: "jev-1.14.0",
          avg_latency_ms: 49, bypass_rate_pct: 63, total_decisions: 48,
          backends_available: { "local-heuristic": true, "typesafe-jev": true, "ollama": true, "openai-compat": false }
        },
        recent_events: [
          { action: "click_candidate", backend: "local-heuristic", app: "gtk4-studio", ms: 1, ok: true, fast: true },
          { action: "type_into_candidate", backend: "typesafe-jev", app: "qt6-app", ms: 84, ok: true, fast: false },
          { action: "verify", backend: "local-heuristic", app: "gtk4-studio", ms: 0, ok: true, fast: true }
        ]
      }
    }
    if (previewMode === "offline") {
      return {
        daemon: { online: false, plugin_ready: false, protocol_version: 0, lanes: [], active_sessions: 0 },
        workspaces: [],
        sandboxes: [],
        decider: { mode: "local-heuristic", active_backend: "local-heuristic", active_model: "heuristic-v1", avg_latency_ms: 0, bypass_rate_pct: 0, total_decisions: 0, backends_available: { "local-heuristic": true } },
        recent_events: []
      }
    }
    return liveTelemetry
  }

  readonly property var daemonObj: effectiveTelemetry.daemon || ({})
  readonly property var deciderObj: effectiveTelemetry.decider || ({})
  readonly property int activeWorkloadCount: ((effectiveTelemetry.workspaces || []).length) + ((effectiveTelemetry.sandboxes || []).length)
  readonly property bool daemonOnline: !!daemonObj.online
  readonly property bool showLatencyInBar: setting("showLatencyInBar", true) !== false
  readonly property bool busy: actionProc.running

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  // Zero-CPU idle file watcher for atomic telemetry.json updates
  Commons.WatchedFile {
    id: telemetryFile
    path: root.previewMode === "" ? root.telemetryPath : ""
    onTextChanged: root.parseTelemetryText(text)
  }

  function parseTelemetryText(raw) {
    if (!raw || raw.length > 131072) return
    try {
      var parsed = JSON.parse(raw)
      if (parsed && typeof parsed === "object" && parsed.daemon) {
        root.liveTelemetry = parsed
      }
    } catch (e) {
      // Ignore partial or invalid snapshots
    }
  }

  function refreshNow() {
    if (root.previewMode !== "" || pollProc.running) return
    pollProc.running = true
  }

  function sendCommand(payload) {
    if (root.previewMode !== "" || actionProc.running) return
    root.errorBanner = ""
    root.statusBanner = ""
    root.pendingPayload = JSON.stringify(payload)
    actionProc.running = true
  }

  // Active-only timer: completely stopped while idle & closed!
  Timer {
    id: activeTimer
    interval: 2500
    repeat: true
    running: root.previewMode === "" && (root.opened || root.activeWorkloadCount > 0)
    onTriggered: root.refreshNow()
  }

  onOpenedChanged: {
    if (opened) {
      root.statusBanner = ""
      root.errorBanner = ""
      root.refreshNow()
    }
  }

  Component.onCompleted: {
    if (root.previewMode === "") {
      if (telemetryFile.text) root.parseTelemetryText(telemetryFile.text)
      else root.refreshNow()
    }
  }

  // Explicit argv-only Process invocations (zero shell interpolation)
  Process {
    id: pollProc
    command: ["python3", root.helperPath, "status"]
    stdout: StdioCollector {
      onStreamFinished: root.parseTelemetryText(text)
    }
  }

  Process {
    id: actionProc
    command: ["python3", root.helperPath]
    stdinEnabled: true
    onStarted: {
      write(root.pendingPayload + "\n")
      root.pendingPayload = ""
    }
    stdout: StdioCollector {
      onStreamFinished: {
        try {
          var res = JSON.parse(text)
          if (res && typeof res === "object") {
            if (res.daemon) root.liveTelemetry = res
            if (res.ping) {
              if (res.ping.ok) {
                root.statusBanner = strings.t("decider.pingOk")
                  .arg(TextSanitizer.sanitizeMarkup(res.ping.backend || "", 24))
                  .arg(Commons.I18n.formatNumber(Number(res.ping.latency_ms || 0)))
              } else {
                root.errorBanner = TextSanitizer.sanitizeMarkup(res.ping.error || "Ping failed", 140)
              }
            } else if (res.message) {
              root.statusBanner = TextSanitizer.sanitizeMarkup(res.message, 120)
            } else if (!res.ok && res.error) {
              root.errorBanner = TextSanitizer.sanitizeMarkup(res.error, 140)
            }
          }
        } catch (e) {
          root.errorBanner = "Helper returned invalid JSON"
        }
      }
    }
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    active: root.activeWorkloadCount > 0 || !root.daemonOnline
    activeColor: !root.daemonOnline ? (root.bar ? root.bar.urgent : Commons.Color.urgent) : Commons.Color.accent
    text: {
      if (!root.daemonOnline) return "󰚩 !"
      if (root.activeWorkloadCount > 0) {
        var lat = Number(root.deciderObj.avg_latency_ms || 0)
        if (root.showLatencyInBar && lat > 0) {
          return "󰚩 " + Commons.I18n.formatNumber(root.activeWorkloadCount) + " · " + Commons.I18n.formatNumber(lat) + "ms"
        }
        return "󰚩 " + Commons.I18n.formatNumber(root.activeWorkloadCount)
      }
      return "󰚩"
    }
    tooltipText: {
      var mode = TextSanitizer.sanitizeMarkup(root.deciderObj.mode || "hybrid", 24)
      if (!root.daemonOnline) return TextSanitizer.sanitizeMarkup(strings.t("bar.tooltip.offline"), 180)
      if (root.activeWorkloadCount > 0) {
        return TextSanitizer.sanitizeMarkup(
          strings.t("bar.tooltip.active")
            .arg(Commons.I18n.formatNumber(root.activeWorkloadCount))
            .arg(mode)
            .arg(Commons.I18n.formatNumber(Number(root.deciderObj.avg_latency_ms || 0))),
          180
        )
      }
      return TextSanitizer.sanitizeMarkup(strings.t("bar.tooltip.idle").arg(mode), 180)
    }
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) root.refreshNow()
      else root.toggle()
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: focusScope
    contentWidth: panel.fittedContentWidth(Style.space(396))
    contentHeight: panel.fittedContentHeight(cardContent.implicitHeight, Style.space(620))

    FocusScope {
      id: focusScope
      anchors.fill: parent
      Keys.onEscapePressed: root.close()

      Flickable {
        anchors.fill: parent
        contentWidth: width
        contentHeight: cardContent.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        ScrollBar.vertical: ScrollBar {}

        MissionControlCard {
          id: cardContent
          width: parent.width
          telemetry: root.effectiveTelemetry
          strings: strings
          busy: root.busy
          statusBanner: root.statusBanner
          errorBanner: root.errorBanner
          onRefreshRequested: root.refreshNow()
          onCommandRequested: function(payload) { root.sendCommand(payload) }
          onCloseRequested: root.close()
        }
      }
    }
  }
}
