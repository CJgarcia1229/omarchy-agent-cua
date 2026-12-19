#!/usr/bin/env bash
# Zero-sudo installer for omarchy-agent-cua:
#   - Installs CLI & MCP binaries into ~/.local/bin
#   - Installs & enables the cua-driver user systemd service
#   - Applies low-latency native cursor timing on cua-driver
#   - Installs the Omarchy shell bar plugin (without symlinks inside the plugin folder)
#   - Installs the portable computer-use skill into ~/.agents/skills/omarchy-agent-cua
set -euo pipefail

REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PLUGIN_ID="io.github.cjgarcia1229.agent-cua"
PLUGIN_DEST="${XDG_CONFIG_HOME:-$HOME/.config}/omarchy/plugins/$PLUGIN_ID"
BIN_DIR="$HOME/.local/bin"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SKILL_DEST="$HOME/.agents/skills/omarchy-agent-cua"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/omarchy-agent-cua"
CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/omarchy-agent-cua"

echo "[1/6] Installing Omarchy shell plugin to $PLUGIN_DEST ..."
mkdir -p "$PLUGIN_DEST" "$BIN_DIR" "$SYSTEMD_DIR" "$SKILL_DEST" "$STATE_DIR" "$CFG_DIR"
chmod 700 "$CFG_DIR" "$STATE_DIR"

# Copy plugin runtime files cleanly when running from an external clone
# (skip self-copy when invoked in-place after `omarchy plugin add`)
if [[ "$(realpath "$REPO_DIR")" != "$(realpath -m "$PLUGIN_DEST")" ]]; then
  rm -rf "$PLUGIN_DEST/engine" "$PLUGIN_DEST/bin" "$PLUGIN_DEST/i18n" "$PLUGIN_DEST/scripts" "$PLUGIN_DEST/skill" "$PLUGIN_DEST/systemd" "$PLUGIN_DEST/examples" "$PLUGIN_DEST/tests"
  cp -f "$REPO_DIR/manifest.json" \
        "$REPO_DIR/BarWidget.qml" \
        "$REPO_DIR/MissionControlCard.qml" \
        "$REPO_DIR/PlainText.qml" \
        "$REPO_DIR/TextSanitizer.js" \
        "$PLUGIN_DEST/"
  cp -r "$REPO_DIR/i18n" "$PLUGIN_DEST/i18n"
  cp -r "$REPO_DIR/engine" "$PLUGIN_DEST/engine"
  cp -r "$REPO_DIR/bin" "$PLUGIN_DEST/bin"
  cp -r "$REPO_DIR/scripts" "$PLUGIN_DEST/scripts"
  cp -r "$REPO_DIR/skill" "$PLUGIN_DEST/skill"
  cp -r "$REPO_DIR/systemd" "$PLUGIN_DEST/systemd"
  # Runnable examples (omarchy-agent-cua example list|run) and the stdlib MCP client they import from tests/.
  cp -r "$REPO_DIR/examples" "$PLUGIN_DEST/examples"
  mkdir -p "$PLUGIN_DEST/tests"
  cp -f "$REPO_DIR/tests/e2e_benchmark.py" "$PLUGIN_DEST/tests/e2e_benchmark.py"
fi
find "$PLUGIN_DEST" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
chmod +x "$PLUGIN_DEST/bin/omarchy-agent-cua" "$PLUGIN_DEST/bin/omarchy-cua-mcp" "$PLUGIN_DEST/bin/plugin-helper.py" "$PLUGIN_DEST/scripts/install.sh"
chmod +x "$PLUGIN_DEST"/examples/*/run.py 2>/dev/null || true

if command -v omarchy >/dev/null 2>&1; then
  omarchy plugin validate "$PLUGIN_DEST"
fi

echo "[2/6] Installing CLI & MCP launchers into $BIN_DIR ..."
cat > "$BIN_DIR/omarchy-agent-cua" <<WRAP
#!/usr/bin/env bash
exec python3 "$PLUGIN_DEST/bin/omarchy-agent-cua" "\$@"
WRAP
cat > "$BIN_DIR/omarchy-cua-mcp" <<WRAP
#!/usr/bin/env bash
exec python3 "$PLUGIN_DEST/bin/omarchy-cua-mcp" "\$@"
WRAP
chmod +x "$BIN_DIR/omarchy-agent-cua" "$BIN_DIR/omarchy-cua-mcp"

echo "[3/6] Installing portable agent skill to $SKILL_DEST ..."
cp -f "$REPO_DIR/skill/SKILL.md" "$SKILL_DEST/SKILL.md"

echo "[4/6] Configuring cua-driver user service & low-latency timing ..."
if command -v cua-driver >/dev/null 2>&1; then
  cua-driver config set cursor.motion.timing native >/dev/null 2>&1 || true
fi
if [[ ! -f "$SYSTEMD_DIR/cua-driver.service" ]]; then
  cp -f "$REPO_DIR/systemd/cua-driver.service" "$SYSTEMD_DIR/cua-driver.service"
  systemctl --user daemon-reload || true
  systemctl --user enable --now cua-driver.service || true
else
  echo "    Keeping existing $SYSTEMD_DIR/cua-driver.service"
fi

echo "[5/6] Seeding initial telemetry snapshot ..."
"$BIN_DIR/omarchy-agent-cua" telemetry >/dev/null 2>&1 || true

echo "[6/6] Enabling Omarchy bar widget (if omarchy CLI is available) ..."
if command -v omarchy >/dev/null 2>&1; then
  omarchy plugin enable "$PLUGIN_ID" >/dev/null 2>&1 || true
  omarchy bar put "$PLUGIN_ID" --section right >/dev/null 2>&1 || true
fi

cat <<DONE

Installed $PLUGIN_ID successfully!

Next steps:
  1. Register the MCP server in your AI harness using command:
       $BIN_DIR/omarchy-cua-mcp
  2. Check system health, then watch it do a real task:
       omarchy-agent-cua doctor
       omarchy-agent-cua example list
  3. Optional: Configure a neural decision model (Hybrid works offline out of the box):
       - TypeSafe Jev:  printf '%s' "\$KEY" > "$CFG_DIR/typesafe-key" && chmod 600 "$CFG_DIR/typesafe-key"
       - Local Ollama:  omarchy-agent-cua decider set ollama --model qwen2.5:1.5b
       - OpenAI-compat: omarchy-agent-cua decider set openai-compat --base-url http://127.0.0.1:8080/v1 --model local
DONE
