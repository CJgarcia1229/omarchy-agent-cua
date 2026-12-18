import QtQuick
import qs.Commons
import qs.Commons as Commons

// Safe plain-text wrapper enforcing Text.PlainText on every plugin Text sink.
Text {
  textFormat: Text.PlainText
  font.family: Style.font.family
  font.pixelSize: Style.font.body
  color: Commons.Color.popups.text
  elide: Text.ElideRight
}
