import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "TextSanitizer.js" as TextSanitizer

ColumnLayout {
  id: card

  property var telemetry: ({})
  property var strings: null
  property bool busy: false
  property string statusBanner: ""
  property string errorBanner: ""

  signal refreshRequested()
  signal commandRequested(var payload)
  signal closeRequested()

  readonly property var daemon: (telemetry && telemetry.daemon) ? telemetry.daemon : ({})
  readonly property var decider: (telemetry && telemetry.decider) ? telemetry.decider : ({})
  readonly property var lanes: (daemon && daemon.lanes instanceof Array) ? daemon.lanes : []
  readonly property var workspaces: (telemetry && telemetry.workspaces instanceof Array) ? telemetry.workspaces : []
  readonly property var sandboxes: (telemetry && telemetry.sandboxes instanceof Array) ? telemetry.sandboxes : []
  readonly property var recentEvents: (telemetry && telemetry.recent_events instanceof Array) ? telemetry.recent_events : []
  readonly property var availMap: (decider && decider.backends_available) ? decider.backends_available : ({})

  readonly property bool daemonOnline: !!daemon.online
  readonly property bool pluginReady: !!daemon.plugin_ready
  readonly property int protocolVersion: Number(daemon.protocol_version || 0)
  readonly property int activeCount: workspaces.length + sandboxes.length
  readonly property string currentMode: String(decider.mode || "hybrid")
  readonly property string activeBackend: String(decider.active_backend || "local-heuristic")
  readonly property string activeModel: String(decider.active_model || "heuristic-v1")
  readonly property int avgMs: Number(decider.avg_latency_ms || 0)
  readonly property int bypassPct: Number(decider.bypass_rate_pct || 0)
  readonly property int totalSteps: Number(decider.total_decisions || 0)

  readonly property color fg: Commons.Color.popups.text
  readonly property color accent: Commons.Color.accent
  readonly property color urgent: Commons.Color.urgent
  readonly property color warning: Commons.Color.warning
  readonly property color surfaceFill: Qt.rgba(fg.r, fg.g, fg.b, 0.05)
  readonly property color surfaceBorder: Qt.rgba(fg.r, fg.g, fg.b, 0.14)
  readonly property color accentFill: Qt.rgba(accent.r, accent.g, accent.b, 0.16)
  readonly property color accentBorder: Qt.rgba(accent.r, accent.g, accent.b, 0.52)

  spacing: Style.space(10)

  function tr(key) {
    return strings ? strings.t(key) : key
  }

  function trn(key, count) {
    return strings ? strings.tn(key, count) : String(count)
  }

  function fmtNum(val) {
    return Commons.I18n.formatNumber(Number(val || 0))
  }

  function fmtAction(raw) {
    var a = String(raw || "step")
    if (a === "click_candidate") return "Click"
    if (a === "type_into_candidate") return "Type"
    if (a === "press_return" || a === "press_enter") return "Return"
    if (a === "press_escape") return "Escape"
    if (a === "scroll_down") return "Scroll down"
    if (a === "scroll_up") return "Scroll up"
    if (a === "verify") return "Verify"
    if (a === "locate") return "Locate"
    if (a === "done") return "Done"
    return a
  }

  // ---- Header ----
  RowLayout {
    Layout.fillWidth: true
    spacing: Style.space(8)

    Rectangle {
      width: Style.space(28)
      height: Style.space(28)
      radius: Style.cornerRadius
      color: card.daemonOnline ? card.accentFill : Qt.rgba(card.urgent.r, card.urgent.g, card.urgent.b, 0.16)
      border.width: 1
      border.color: card.daemonOnline ? card.accentBorder : Qt.rgba(card.urgent.r, card.urgent.g, card.urgent.b, 0.5)

      PlainText {
        anchors.centerIn: parent
        text: "󰚩"
        font.pixelSize: Style.font.icon
        color: card.daemonOnline ? card.accent : card.urgent
      }
    }

    ColumnLayout {
      Layout.fillWidth: true
      spacing: Style.space(1)

      RowLayout {
        Layout.fillWidth: true
        spacing: Style.space(6)

        PlainText {
          text: card.tr("title")
          font.pixelSize: Style.font.heading
          font.bold: true
          color: card.fg
        }

        Rectangle {
          radius: Style.cornerRadius
          color: card.activeCount > 0 ? card.accentFill : card.surfaceFill
          border.width: 1
          border.color: card.activeCount > 0 ? card.accentBorder : card.surfaceBorder
          implicitWidth: badgeTxt.implicitWidth + Style.space(10)
          implicitHeight: badgeTxt.implicitHeight + Style.space(4)

          PlainText {
            id: badgeTxt
            anchors.centerIn: parent
            text: card.activeCount > 0
              ? card.trn("workload.count", card.activeCount).arg(card.fmtNum(card.activeCount))
              : (card.daemonOnline ? "v" + card.fmtNum(card.protocolVersion || 3) : "OFF")
            font.pixelSize: Style.font.caption
            font.bold: true
            color: card.activeCount > 0 ? card.accent : (card.daemonOnline ? card.fg : card.urgent)
          }
        }
      }

      PlainText {
        Layout.fillWidth: true
        text: !card.daemonOnline
          ? card.tr("subtitle.offline")
          : (!card.pluginReady
            ? card.tr("subtitle.noPlugin")
            : card.tr("subtitle.ready").arg(card.fmtNum(card.protocolVersion || 3)).arg(card.fmtNum(card.lanes.length || 2)))
        font.pixelSize: Style.font.bodySmall
        color: card.daemonOnline ? card.fg : card.urgent
        opacity: card.daemonOnline ? 0.68 : 0.95
      }
    }

    Button {
      iconText: "󰑐"
      tooltipText: TextSanitizer.sanitizeMarkup(card.tr("action.refresh"))
      bordered: true
      enabled: !card.busy
      horizontalPadding: Style.space(7)
      verticalPadding: Style.space(5)
      onClicked: card.refreshRequested()
    }
  }

  // ---- Optional transient status or error banner ----
  Rectangle {
    Layout.fillWidth: true
    visible: card.errorBanner !== "" || card.statusBanner !== ""
    radius: Style.cornerRadius
    color: card.errorBanner !== ""
      ? Qt.rgba(card.urgent.r, card.urgent.g, card.urgent.b, 0.14)
      : card.accentFill
    border.width: 1
    border.color: card.errorBanner !== ""
      ? Qt.rgba(card.urgent.r, card.urgent.g, card.urgent.b, 0.45)
      : card.accentBorder
    implicitHeight: bannerTxt.implicitHeight + Style.space(10)

    PlainText {
      id: bannerTxt
      anchors.fill: parent
      anchors.margins: Style.space(6)
      text: card.errorBanner !== "" ? card.errorBanner : card.statusBanner
      font.pixelSize: Style.font.bodySmall
      wrapMode: Text.Wrap
      elide: Text.ElideNone
      color: card.errorBanner !== "" ? card.urgent : card.fg
    }
  }

  PanelSeparator { Layout.fillWidth: true }

  // ---- Hardware Seats + Live KPI Strip ----
  ColumnLayout {
    Layout.fillWidth: true
    spacing: Style.space(6)

    PlainText {
      text: card.tr("section.lanes")
      font.pixelSize: Style.font.caption
      font.bold: true
      opacity: 0.58
    }

    RowLayout {
      Layout.fillWidth: true
      spacing: Style.space(6)

      Repeater {
        model: card.lanes.length > 0 ? card.lanes : [
          { id: 0, seat: "Cua-Agent-1", reserved: false, lease_active: false, dispatches: 0 },
          { id: 1, seat: "Cua-Agent-2", reserved: false, lease_active: false, dispatches: 0 }
        ]

        delegate: Rectangle {
          required property var modelData
          readonly property bool inUse: !!(modelData.reserved || modelData.lease_active)

          Layout.fillWidth: true
          Layout.preferredWidth: 1
          implicitHeight: Style.space(42)
          radius: Style.cornerRadius
          color: inUse ? card.accentFill : card.surfaceFill
          border.width: 1
          border.color: inUse ? card.accentBorder : card.surfaceBorder

          RowLayout {
            anchors.fill: parent
            anchors.leftMargin: Style.space(8)
            anchors.rightMargin: Style.space(8)
            spacing: Style.space(6)

            Rectangle {
              width: Style.space(7)
              height: Style.space(7)
              radius: width / 2
              color: !card.daemonOnline ? card.urgent : (inUse ? card.accent : Qt.rgba(card.fg.r, card.fg.g, card.fg.b, 0.4))
              Behavior on color { ColorAnimation { duration: Style.duration(160); easing.type: Easing.OutCubic } }
            }

            ColumnLayout {
              Layout.fillWidth: true
              spacing: 0

              PlainText {
                Layout.fillWidth: true
                text: String(modelData.seat || ("Lane " + modelData.id))
                font.pixelSize: Style.font.bodySmall
                font.bold: true
              }

              PlainText {
                Layout.fillWidth: true
                text: (inUse ? card.tr("lane.busy") : card.tr("lane.idle"))
                  + " · "
                  + card.tr("lane.dispatches").arg(card.fmtNum(modelData.dispatches || 0))
                font.pixelSize: Style.font.caption
                opacity: 0.68
              }
            }
          }
        }
      }
    }

    // 3 compact KPI stat tiles
    RowLayout {
      Layout.fillWidth: true
      spacing: Style.space(6)

      Repeater {
        model: [
          { label: card.tr("metric.avg"), value: card.tr("metric.ms").arg(card.fmtNum(card.avgMs)), hi: card.avgMs > 0 && card.avgMs <= 80 },
          { label: card.tr("metric.bypass"), value: card.tr("metric.pct").arg(card.fmtNum(card.bypassPct)), hi: card.bypassPct >= 50 },
          { label: card.tr("metric.steps"), value: card.fmtNum(card.totalSteps), hi: false }
        ]

        delegate: Rectangle {
          required property var modelData
          Layout.fillWidth: true
          Layout.preferredWidth: 1
          implicitHeight: Style.space(38)
          radius: Style.cornerRadius
          color: card.surfaceFill
          border.width: 1
          border.color: card.surfaceBorder

          ColumnLayout {
            anchors.centerIn: parent
            spacing: 0

            PlainText {
              Layout.alignment: Qt.AlignHCenter
              text: modelData.value
              font.pixelSize: Style.font.body
              font.bold: true
              color: modelData.hi ? card.accent : card.fg
            }

            PlainText {
              Layout.alignment: Qt.AlignHCenter
              text: modelData.label
              font.pixelSize: Style.font.caption
              opacity: 0.58
            }
          }
        }
      }
    }
  }

  PanelSeparator { Layout.fillWidth: true }

  // ---- Pluggable System-1 Decision Model Switcher ----
  ColumnLayout {
    Layout.fillWidth: true
    spacing: Style.space(6)

    RowLayout {
      Layout.fillWidth: true

      PlainText {
        Layout.fillWidth: true
        text: card.tr("section.decider")
        font.pixelSize: Style.font.caption
        font.bold: true
        opacity: 0.58
      }

      Button {
        text: card.tr("decider.ping")
        iconText: "󱐋"
        fontSize: Style.font.caption
        iconSize: Style.font.iconSmall
        horizontalPadding: Style.space(7)
        verticalPadding: Style.space(3)
        bordered: true
        enabled: !card.busy
        onClicked: card.commandRequested({ cmd: "ping-decider" })
      }
    }

    RowLayout {
      Layout.fillWidth: true
      spacing: Style.space(4)

      Repeater {
        model: [
          { id: "hybrid", label: card.tr("decider.hybrid"), key: "local-heuristic" },
          { id: "typesafe-jev", label: card.tr("decider.jev"), key: "typesafe-jev" },
          { id: "ollama", label: card.tr("decider.ollama"), key: "ollama" },
          { id: "openai-compat", label: card.tr("decider.openai"), key: "openai-compat" },
          { id: "local-heuristic", label: card.tr("decider.local"), key: "local-heuristic" }
        ]

        delegate: Button {
          required property var modelData
          readonly property bool isCurrent: card.currentMode === modelData.id
          readonly property bool isAvail: modelData.id === "hybrid" || modelData.id === "local-heuristic" || !!card.availMap[modelData.key]

          Layout.fillWidth: true
          Layout.preferredWidth: 1
          text: modelData.label
          fontSize: Style.font.caption
          selected: isCurrent
          accent: card.accent
          bordered: true
          enabled: !card.busy
          opacity: isCurrent ? 1.0 : (isAvail ? 0.88 : 0.45)
          horizontalPadding: Style.space(4)
          verticalPadding: Style.space(5)
          onClicked: card.commandRequested({ cmd: "set-decider", mode: modelData.id })
        }
      }
    }

    PlainText {
      Layout.fillWidth: true
      text: card.tr("decider.activeModel").arg(card.activeBackend).arg(card.activeModel)
      font.pixelSize: Style.font.caption
      opacity: 0.68
    }
  }

  PanelSeparator { Layout.fillWidth: true }

  // ---- Isolated Workspaces & Tier-2 GPU Sandboxes ----
  ColumnLayout {
    Layout.fillWidth: true
    spacing: Style.space(6)

    PlainText {
      text: card.tr("section.workloads")
      font.pixelSize: Style.font.caption
      font.bold: true
      opacity: 0.58
    }

    // Empty state
    Rectangle {
      Layout.fillWidth: true
      visible: card.activeCount === 0
      implicitHeight: Style.space(40)
      radius: Style.cornerRadius
      color: card.surfaceFill
      border.width: 1
      border.color: card.surfaceBorder

      PlainText {
        anchors.centerIn: parent
        width: parent.width - Style.space(16)
        horizontalAlignment: Text.AlignHCenter
        text: card.tr("workload.empty")
        font.pixelSize: Style.font.bodySmall
        opacity: 0.65
      }
    }

    // Tier-1 silent named workspaces
    Repeater {
      model: card.workspaces
      delegate: Rectangle {
        required property var modelData
        Layout.fillWidth: true
        implicitHeight: Style.space(46)
        radius: Style.cornerRadius
        color: card.surfaceFill
        border.width: 1
        border.color: card.surfaceBorder

        RowLayout {
          anchors.fill: parent
          anchors.leftMargin: Style.space(9)
          anchors.rightMargin: Style.space(7)
          spacing: Style.space(6)

          ColumnLayout {
            Layout.fillWidth: true
            spacing: 1

            PlainText {
              Layout.fillWidth: true
              text: String(modelData.name || "cua-agent")
              font.pixelSize: Style.font.bodySmall
              font.bold: true
            }

            PlainText {
              Layout.fillWidth: true
              text: card.tr("workload.tier1")
                + " · "
                + card.trn("workload.windows", Number(modelData.windows || 0)).arg(card.fmtNum(modelData.windows || 0))
                + ((modelData.apps && modelData.apps.length > 0) ? (" · " + modelData.apps.join(", ")) : "")
              font.pixelSize: Style.font.caption
              opacity: 0.65
            }
          }

          Button {
            iconText: "󰈈"
            tooltipText: TextSanitizer.sanitizeMarkup(card.tr("action.peek"))
            bordered: true
            enabled: !card.busy
            horizontalPadding: Style.space(6)
            verticalPadding: Style.space(4)
            onClicked: {
              card.commandRequested({ cmd: "peek-workspace", workspace: String(modelData.name || "") })
              card.closeRequested()
            }
          }

          Button {
            iconText: "󰅖"
            tooltipText: TextSanitizer.sanitizeMarkup(card.tr("action.close"))
            bordered: true
            enabled: !card.busy
            horizontalPadding: Style.space(6)
            verticalPadding: Style.space(4)
            onClicked: card.commandRequested({ cmd: "close-workspace", slot: String(modelData.slot || modelData.name || "") })
          }
        }
      }
    }

    // Tier-2 GPU nested Hyprland sandboxes
    Repeater {
      model: card.sandboxes
      delegate: Rectangle {
        required property var modelData
        Layout.fillWidth: true
        implicitHeight: Style.space(46)
        radius: Style.cornerRadius
        color: card.accentFill
        border.width: 1
        border.color: card.accentBorder

        RowLayout {
          anchors.fill: parent
          anchors.leftMargin: Style.space(9)
          anchors.rightMargin: Style.space(7)
          spacing: Style.space(6)

          ColumnLayout {
            Layout.fillWidth: true
            spacing: 1

            PlainText {
              Layout.fillWidth: true
              text: "sb:" + String(modelData.name || "sandbox")
              font.pixelSize: Style.font.bodySmall
              font.bold: true
              color: card.accent
            }

            PlainText {
              Layout.fillWidth: true
              text: card.tr("workload.tier2")
                + " · "
                + card.fmtNum(modelData.width || 1280) + "×" + card.fmtNum(modelData.height || 800)
                + (modelData.has_x11 ? " · WL+X11" : " · WL")
              font.pixelSize: Style.font.caption
              opacity: 0.72
            }
          }

          Button {
            iconText: "󰈈"
            tooltipText: TextSanitizer.sanitizeMarkup(card.tr("action.peek"))
            bordered: true
            enabled: !card.busy
            horizontalPadding: Style.space(6)
            verticalPadding: Style.space(4)
            onClicked: {
              card.commandRequested({ cmd: "peek-workspace", workspace: String(modelData.host_workspace || "") })
              card.closeRequested()
            }
          }

          Button {
            iconText: "󰅖"
            tooltipText: TextSanitizer.sanitizeMarkup(card.tr("action.destroy"))
            bordered: true
            enabled: !card.busy
            horizontalPadding: Style.space(6)
            verticalPadding: Style.space(4)
            onClicked: card.commandRequested({ cmd: "destroy-sandbox", name: String(modelData.name || "") })
          }
        }
      }
    }
  }

  // ---- Compact Recent System-1 Feed (visible once events exist) ----
  ColumnLayout {
    Layout.fillWidth: true
    visible: card.recentEvents.length > 0
    spacing: Style.space(4)

    PanelSeparator { Layout.fillWidth: true }

    PlainText {
      text: card.tr("section.activity")
      font.pixelSize: Style.font.caption
      font.bold: true
      opacity: 0.58
    }

    Repeater {
      model: card.recentEvents.slice(0, 4)
      delegate: RowLayout {
        required property var modelData
        Layout.fillWidth: true
        spacing: Style.space(6)

        Rectangle {
          width: Style.space(6)
          height: Style.space(6)
          radius: width / 2
          color: modelData.ok ? card.accent : card.urgent
        }

        PlainText {
          Layout.fillWidth: true
          text: (modelData.fast ? "󱐋 " : "")
            + card.fmtAction(modelData.action)
            + (modelData.app ? (" · " + String(modelData.app)) : "")
            + " · "
            + String(modelData.backend || "decider")
          font.pixelSize: Style.font.caption
          opacity: 0.82
        }

        PlainText {
          text: card.tr("metric.ms").arg(card.fmtNum(modelData.ms || 0))
          font.pixelSize: Style.font.caption
          font.bold: !!modelData.fast
          color: modelData.fast ? card.accent : card.fg
          opacity: modelData.fast ? 1.0 : 0.72
        }
      }
    }
  }

  PanelSeparator { Layout.fillWidth: true }

  // ---- Footer Actions ----
  RowLayout {
    Layout.fillWidth: true
    spacing: Style.space(6)

    Button {
      Layout.fillWidth: true
      Layout.preferredWidth: 1
      text: card.tr("action.reap")
      fontSize: Style.font.bodySmall
      bordered: true
      enabled: !card.busy
      onClicked: card.commandRequested({ cmd: "reap-lanes" })
    }

    Button {
      Layout.fillWidth: true
      Layout.preferredWidth: 1
      text: card.tr("action.restart")
      fontSize: Style.font.bodySmall
      bordered: true
      enabled: !card.busy
      onClicked: card.commandRequested({ cmd: "restart-daemon" })
    }

    Button {
      Layout.fillWidth: true
      Layout.preferredWidth: 1
      text: card.tr("action.stopAll")
      fontSize: Style.font.bodySmall
      foreground: card.activeCount > 0 ? card.urgent : card.fg
      accent: card.urgent
      bordered: true
      enabled: !card.busy
      onClicked: card.commandRequested({ cmd: "stop-all" })
    }
  }
}
