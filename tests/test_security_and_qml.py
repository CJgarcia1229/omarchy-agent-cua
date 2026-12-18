"""Security boundary, QML UI safety, markup sanitization, and manifest tests."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.config import (
    ConfigSecurityError,
    DEFAULT_CONFIG,
    read_secret_file,
    sanitize_slug,
    save_config,
    validate_endpoint_url,
    validate_strict_slug,
)
from engine.telemetry import record_decision_event, read_telemetry


class TestSecurityAndQmlSafety(unittest.TestCase):
    def test_slug_and_injection_hardening(self):
        self.assertEqual(validate_strict_slug("worker-1"), "worker-1")
        for bad in ("../etc", "a b", 'foo");os.execute("id', "", "UPPER", "-lead", "a\nb"):
            with self.assertRaises(ConfigSecurityError):
                validate_strict_slug(bad)
        self.assertEqual(sanitize_slug('"; rm -rf /'), "rm-rf")

    def test_endpoint_url_ssrf_and_plaintext_guard(self):
        validate_endpoint_url("https://api.example.com/v1")
        validate_endpoint_url("http://127.0.0.1:11434")
        validate_endpoint_url("http://localhost:8080/v1")
        validate_endpoint_url("http://[::1]:8080/v1")

        # Non-loopback plaintext HTTP rejected unless explicitly allowed
        with self.assertRaises(ConfigSecurityError):
            validate_endpoint_url("http://192.168.1.50:11434")
        validate_endpoint_url("http://192.168.1.50:11434", allow_insecure_http=True)

        # Forbidden schemes and embedded credentials
        for bad in ("file:///etc/passwd", "ftp://example.com", "https://user:pass@api.example.com/v1", ""):
            with self.assertRaises(ConfigSecurityError):
                validate_endpoint_url(bad)

    def test_secret_file_rejects_symlinks_and_loose_perms(self):
        with tempfile.TemporaryDirectory() as td:
            real_key = Path(td) / "key"
            real_key.write_text("dummy-token-value\n")

            # Loose permissions (0644) MUST be rejected
            os.chmod(real_key, 0o644)
            with self.assertRaises(ConfigSecurityError):
                read_secret_file(real_key)

            # Strict 0600 accepted
            os.chmod(real_key, 0o600)
            self.assertEqual(read_secret_file(real_key), "dummy-token-value")

            # Symlink MUST be rejected even when target is 0600
            link = Path(td) / "key-link"
            link.symlink_to(real_key)
            with self.assertRaises(ConfigSecurityError):
                read_secret_file(link)

    def test_save_config_never_persists_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            dirty = json.loads(json.dumps(DEFAULT_CONFIG))
            dirty["api_key"] = "SECRET_SHOULD_STRIP"
            dirty["decider"]["typesafe"]["api_key"] = "SECRET_2"
            dirty["decider"]["openai_compat"]["token"] = "SECRET_3"
            save_config(dirty, p)
            text = p.read_text()
            self.assertNotIn("SECRET_SHOULD_STRIP", text)
            self.assertNotIn("SECRET_2", text)
            self.assertNotIn("SECRET_3", text)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_telemetry_sanitizes_and_sets_0600(self):
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "telemetry.json"
            record_decision_event(
                mode="hybrid",
                backend="typesafe-jev",
                model="jev-1.14.0",
                latency_ms=82,
                action='<img src="https://evil.invalid/x">click',
                ok=True,
                app_class="<script>alert(1)</script>",
                path=tp,
            )
            st = read_telemetry(tp)
            self.assertEqual(stat.S_IMODE(tp.stat().st_mode), 0o600)
            ev = st["recent_events"][0]
            self.assertNotIn("<", ev["action"])
            self.assertNotIn(">", ev["action"])
            self.assertNotIn("<", ev["app"])

    def test_qml_plaintext_and_no_shell_interpolation(self):
        qml_files = list(REPO_ROOT.glob("*.qml"))
        self.assertGreaterEqual(len(qml_files), 3)
        for qml in qml_files:
            src = qml.read_text(encoding="utf-8")
            # PlainText.qml itself must set textFormat: Text.PlainText
            if qml.name == "PlainText.qml":
                self.assertIn("textFormat: Text.PlainText", src)
                continue
            # Other QML files must NEVER instantiate raw `Text {` (must use PlainText)
            raw_text = re.findall(r"(?<![A-Za-z0-9_])Text\s*\{", src)
            self.assertEqual(raw_text, [], f"{qml.name} contains raw AutoText `Text {{` block; use PlainText!")
            # No shell invocation strings inside QML
            self.assertNotIn("bash -c", src, f"{qml.name} must not invoke bash -c")
            self.assertNotIn("sh -c", src, f"{qml.name} must not invoke sh -c")
            # All animation durations must use Style.duration(...)
            bare_dur = re.findall(r"\bduration\s*:\s*\d+", src)
            self.assertEqual(bare_dur, [], f"{qml.name} uses bare animation duration instead of Style.duration(...)")

    def test_js_markup_sanitizer_neutralizes_rich_text(self):
        # Validate TextSanitizer.js logic directly via node (if available) or static verification
        sanitizer_js = (REPO_ROOT / "TextSanitizer.js").read_text(encoding="utf-8")
        self.assertIn("function sanitizeMarkup", sanitizer_js)
        if shutil.which("node"):
            js_body = sanitizer_js.replace(".pragma library", "")
            test_code = (
                js_body
                + '\nconst out = sanitizeMarkup(\'<img src="https://evil.invalid/t.png"> & <b>Alert</b>\\x07\', 40);'
                + 'if (out.includes("<") || out.includes(">") || out.includes("&") || out.includes("\\x07")) process.exit(1);'
                + 'console.log(out);'
            )
            p = subprocess.run(["node", "-e", test_code], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn("<", p.stdout)

    def test_plugin_helper_allowlist_and_bounds(self):
        helper = REPO_ROOT / "bin/plugin-helper.py"
        # Unknown command rejected
        p = subprocess.run(
            ["python3", str(helper)],
            input=json.dumps({"cmd": "rm-rf"}),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(json.loads(p.stdout)["ok"])

        # Oversized payload (>64 KiB) rejected
        p2 = subprocess.run(
            ["python3", str(helper)],
            input=" " * 70_000,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(p2.returncode, 0)
        self.assertFalse(json.loads(p2.stdout)["ok"])

    def test_omarchy_plugin_validate_and_no_symlinks(self):
        # Verify zero symlinks anywhere inside repo (outside .git)
        for root, dirs, files in os.walk(REPO_ROOT):
            if ".git" in dirs:
                dirs.remove(".git")
            for name in dirs + files:
                fp = Path(root) / name
                self.assertFalse(fp.is_symlink(), f"Symlink forbidden inside Omarchy plugin repo: {fp}")

        if shutil.which("omarchy"):
            p = subprocess.run(["omarchy", "plugin", "validate", str(REPO_ROOT)], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
