"""The examples CLI: manifests, requirement checks, skip-not-crash, install script coverage."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine import examples as ex


class TestExamples(unittest.TestCase):
    def test_every_example_has_a_valid_manifest_and_runner(self) -> None:
        dirs = [d for d in (REPO_ROOT / "examples").iterdir() if d.is_dir() and (d / "run.py").is_file()]
        self.assertGreaterEqual(len(dirs), 6)
        found = ex.load_examples()
        for d in dirs:
            self.assertIn(d.name, found, f"{d.name} lacks a valid example.json")
            mf = found[d.name]
            self.assertTrue(mf.get("title") and mf.get("summary") and mf.get("apps"), d.name)
            self.assertTrue((mf.get("requires") or {}).get("commands") or (mf.get("requires") or {}).get("any_of"), d.name)

    def test_missing_app_is_a_skip_with_the_app_named(self) -> None:
        which = lambda name: None if name == "blender" else "/usr/bin/" + name  # noqa: E731
        code, msg = ex.run_example("blender-render", which=which, runner=lambda *_a, **_k: self.fail("must not run"))
        self.assertEqual(code, 0)
        self.assertEqual(msg, "skipped: blender not installed")

    def test_any_of_group_and_record_requirements(self) -> None:
        mf = {"requires": {"any_of": [["a", "b"]], "commands": ["c"], "record_commands": ["ffmpeg"]}}
        have = {"b", "c"}
        which = lambda n: "/x/" + n if n in have else None  # noqa: E731
        self.assertEqual(ex.missing_requirements(mf, which=which), [])
        self.assertEqual(ex.missing_requirements(mf, record=True, which=which), ["ffmpeg"])
        self.assertEqual(ex.missing_requirements(mf, which=lambda n: None), ["a or b", "c"])
        self.assertEqual(ex.skip_message(["a or b", "c"]), "skipped: a or b not installed (also missing: c)")

    def test_run_passes_record_and_extra_args_and_returns_the_exit_code(self) -> None:
        seen: list[list[str]] = []
        code, msg = ex.run_example("webapp-qa", record="/tmp/x.mp4", extra_args=["--keep"], which=lambda n: "/x/" + n, runner=lambda cmd: seen.append(cmd) or 3)
        self.assertEqual((code, msg), (3, "ran"))
        self.assertTrue(seen[0][1].endswith("examples/webapp-qa/run.py"))
        self.assertEqual(seen[0][2:], ["--record", "/tmp/x.mp4", "--keep"])

    def test_unknown_example_lists_the_known_ones(self) -> None:
        code, msg = ex.run_example("nope")
        self.assertEqual(code, 2)
        self.assertIn("web-lookup", msg)

    def test_list_reports_ready_or_skip_per_example(self) -> None:
        rows = ex.list_examples(which=lambda n: None)
        self.assertTrue(all(r["status"].startswith("skipped:") for r in rows))
        json.dumps(rows)

    def test_install_script_installs_examples_and_their_client(self) -> None:
        sh = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
        self.assertIn('cp -r "$REPO_DIR/examples" "$PLUGIN_DEST/examples"', sh)
        self.assertIn("e2e_benchmark.py", sh)


if __name__ == "__main__":
    unittest.main()
