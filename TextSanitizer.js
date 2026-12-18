.pragma library

// Neutralizes markup-shaped input before passing dynamic strings into shared
// Omarchy-owned UI sinks (such as tooltips) whose internal Text format cannot
// be forced to PlainText by the plugin.
function sanitizeMarkup(value, maxLen) {
  var limit = (typeof maxLen === "number" && maxLen > 0) ? maxLen : 180
  var s = String(value === undefined || value === null ? "" : value)
  s = s.replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, "")
  s = s.replace(/&/g, "and")
  s = s.replace(/[<>]/g, "")
  s = s.trim()
  if (s.length > limit) s = s.slice(0, limit - 1) + "…"
  return s
}
