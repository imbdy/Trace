"""Tests: safe auto-fix writes only verified diffs, with backups."""

import tempfile
import unittest
from pathlib import Path

from trace_backend.code_fixer import (
    apply_report_fix, apply_unified_diff, cleanup_backups, list_backups,
)
from trace_backend.config import TraceConfig
from trace_backend.investigation_engine import InvestigationEngine
from trace_backend.schemas import InvestigationRequest


GOOD_DIFF = (
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -3,2 +3,3 @@\n"
    " def boom(x):\n"
    "-    return x.strip()\n"
    "+    if x is None:\n"
    "+        return None\n"
    "+    return x.strip()\n"
)


def _project() -> tuple[tempfile.TemporaryDirectory, Path]:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "pyproject.toml").write_text("[project]\nname='x'\n")
    (root / "app.py").write_text(
        "import os\n\ndef boom(x):\n    return x.strip()\n\n\nboom(None)\n",
        encoding="utf-8")
    return tmp, root


class TestApplyDiff(unittest.TestCase):
    def test_verified_diff_applies_with_backup(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        res = apply_unified_diff(root, GOOD_DIFF)
        self.assertTrue(res.applied)
        self.assertEqual(res.applied_files, ["app.py"])
        self.assertTrue((root / "app.py.trace-bak").is_file())
        self.assertIn("if x is None", (root / "app.py").read_text())

    def test_dry_run_changes_nothing(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        before = (root / "app.py").read_text()
        res = apply_unified_diff(root, GOOD_DIFF, dry_run=True)
        self.assertFalse(res.applied)
        self.assertEqual((root / "app.py").read_text(), before)

    def test_late_stale_file_does_not_partially_apply_a_patch(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        before = (root / "app.py").read_bytes()
        (root / "other.py").write_text("changed since diagnosis\n")
        diff = GOOD_DIFF + GOOD_DIFF.replace("app.py", "other.py")
        for dry in (True, False):
            result = apply_unified_diff(root, diff, dry_run=dry)
            self.assertFalse(result.ok)
            self.assertFalse(result.applied)
            self.assertIn("other.py", result.skipped)
            self.assertEqual((root / "app.py").read_bytes(), before)
            self.assertFalse((root / "app.py.trace-bak").exists())

    def test_runtime_failure_on_second_file_rolls_back_first(self):
        from unittest import mock
        from trace_backend import code_fixer as fixer_mod

        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        (root / "other.py").write_text("value = 1\n", encoding="utf-8")
        first_before = (root / "app.py").read_bytes()
        second_before = (root / "other.py").read_bytes()
        diff = (GOOD_DIFF
                + "--- a/other.py\n+++ b/other.py\n@@ -1,1 +1,1 @@\n"
                  "-value = 1\n+value = 2\n")
        real = fixer_mod._atomic_write_bytes
        calls: list[Path] = []

        def flaky(path, data):
            calls.append(path)
            if len(calls) == 4:  # second file's target write
                raise OSError("disk full")
            return real(path, data)

        with mock.patch.object(fixer_mod, "_atomic_write_bytes",
                               side_effect=flaky):
            res = apply_unified_diff(root, diff)
        self.assertFalse(res.ok)
        self.assertFalse(res.applied)
        self.assertEqual(res.applied_files, [])
        self.assertEqual(res.backup_paths, [])
        self.assertEqual((root / "app.py").read_bytes(), first_before)
        self.assertEqual((root / "other.py").read_bytes(), second_before)
        self.assertFalse((root / "app.py.trace-bak").exists())
        self.assertFalse((root / "other.py.trace-bak").exists())
        self.assertTrue(any("Rolled back" in w for w in res.warnings))

    def test_incomplete_rollback_preserves_backup_and_reports_modified_file(self):
        from unittest import mock
        from trace_backend import code_fixer as fixer_mod

        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        (root / "other.py").write_text("value = 1\n", encoding="utf-8")
        first_before = (root / "app.py").read_bytes()
        second_before = (root / "other.py").read_bytes()
        diff = (GOOD_DIFF
                + "--- a/other.py\n+++ b/other.py\n@@ -1,1 +1,1 @@\n"
                  "-value = 1\n+value = 2\n")
        real = fixer_mod._atomic_write_bytes
        calls: list[Path] = []

        def flaky(path, data):
            calls.append(path)
            if len(calls) in (4, 5):  # other.py target write, then app.py rollback
                raise OSError("disk full")
            return real(path, data)

        with mock.patch.object(fixer_mod, "_atomic_write_bytes",
                               side_effect=flaky):
            res = apply_unified_diff(root, diff)
        expected_backup = root.resolve() / "app.py.trace-bak"
        self.assertFalse(res.ok)
        self.assertFalse(res.applied)
        self.assertEqual(res.applied_files, ["app.py"])
        self.assertEqual(res.backup_paths, [str(expected_backup)])
        self.assertTrue(expected_backup.is_file(),
                        "failed rollback must preserve its recovery backup")
        self.assertEqual(expected_backup.read_bytes(), first_before)
        self.assertNotEqual((root / "app.py").read_bytes(), first_before,
                            "failed rollback leaves app.py modified")
        self.assertEqual((root / "other.py").read_bytes(), second_before)
        self.assertFalse((root / "other.py.trace-bak").exists())
        self.assertTrue(any("Rollback incomplete" in w and "app.py" in w
                            for w in res.warnings))

    def test_atomic_write_does_not_touch_unrelated_trace_tmp(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        sentinel = root / "app.py.trace-tmp"
        sentinel.write_bytes(b"unrelated file\n")
        res = apply_unified_diff(root, GOOD_DIFF)
        self.assertTrue(res.applied)
        self.assertTrue(sentinel.is_file(),
                        "unrelated predictable trace-tmp must survive")
        self.assertEqual(sentinel.read_bytes(), b"unrelated file\n")
        leftovers = sorted(p.name for p in root.iterdir()
                           if p.name.endswith(".trace-tmp"))
        self.assertEqual(leftovers, ["app.py.trace-tmp"])

    def test_atomic_write_failure_cleans_only_its_own_temp_file(self):
        from unittest import mock
        from trace_backend import code_fixer as fixer_mod

        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        sentinel = root / "app.py.trace-tmp"
        sentinel.write_bytes(b"unrelated file\n")
        target = root / "app.py"
        before = target.read_bytes()
        with mock.patch.object(fixer_mod.os, "replace",
                               side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                fixer_mod._atomic_write_bytes(target, b"new content\n")
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(sentinel.read_bytes(), b"unrelated file\n")
        leftovers = sorted(p.name for p in root.iterdir()
                           if p.name.endswith(".trace-tmp"))
        self.assertEqual(leftovers, ["app.py.trace-tmp"])

    def test_unverified_context_is_refused(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        bad = ("--- a/app.py\n+++ b/app.py\n@@ -3,1 +3,2 @@\n"
               " this line is not in the file\n+    added\n")
        before = (root / "app.py").read_text()
        res = apply_unified_diff(root, bad)
        self.assertFalse(res.applied)
        self.assertEqual((root / "app.py").read_text(), before)
        self.assertTrue(res.warnings)

    def test_path_escape_is_refused(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        evil = ("--- a/../escape.py\n+++ b/../escape.py\n@@ -1,1 +1,2 @@\n"
                " x\n+    y\n")
        res = apply_unified_diff(root, evil)
        self.assertFalse(res.applied)
        self.assertTrue(any("outside" in w for w in res.warnings))

    def test_empty_diff_warns_without_writing(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        res = apply_unified_diff(root, "   ")
        self.assertFalse(res.applied)


def _replace_line_diff(lineno: int, old: str, new: str) -> str:
    return (f"--- a/app.py\n+++ b/app.py\n"
            f"@@ -{lineno},1 +{lineno},1 @@\n-{old}\n+{new}\n")



def _replace_line_diff(lineno: int, old: str, new: str) -> str:
    return (f"--- a/app.py\n+++ b/app.py\n"
            f"@@ -{lineno},1 +{lineno},1 @@\n-{old}\n+{new}\n")


class TestBackupRotation(unittest.TestCase):
    """A second fix must never destroy the backup of the first one."""

    def test_true_original_survives_repeated_fixes(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        # LF on purpose: write_bytes guarantees exact line endings,
        # write_text may translate newlines per platform.
        (root / "app.py").write_bytes(b"L1\nL2\n")
        true_original = b"L1\nL2\n"

        res1 = apply_unified_diff(root, _replace_line_diff(2, "L2", "L2 fixed"))
        self.assertTrue(res1.applied)
        res2 = apply_unified_diff(root,
                                  _replace_line_diff(2, "L2 fixed", "L2 fixed again"))
        self.assertTrue(res2.applied)
        res3 = apply_unified_diff(root,
                                  _replace_line_diff(2, "L2 fixed again", "L2 final"))
        self.assertTrue(res3.applied)

        # .trace-bak-1 holds the true original forever, never clobbered by a
        # later fix; .trace-bak holds the state right before the last fix.
        first_bak = root / "app.py.trace-bak-1"
        self.assertTrue(first_bak.is_file(),
                        "a repeated fix must rotate the previous backup")
        self.assertEqual(first_bak.read_bytes(), true_original)
        self.assertEqual((root / "app.py.trace-bak").read_bytes(),
                         b"L1\nL2 fixed again\n")
        self.assertIn("L2 final", (root / "app.py").read_text())


class TestFormatPreservation(unittest.TestCase):
    """The fixer must not transcode encodings or flip line endings."""

    def test_crlf_and_latin1_bytes_survive(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        # "café" in cp1252 bytes (0xe9); NOT valid UTF-8.
        data = b"caf\xe9 = 1\r\nx = 2\r\nx = 3\r\n"
        (root / "app.py").write_bytes(data)
        diff = _replace_line_diff(2, "x = 2", "x = 3")
        res = apply_unified_diff(root, diff)
        self.assertTrue(res.applied)
        out = (root / "app.py").read_bytes()
        self.assertIn(b"caf\xe9", out,
                      "non-UTF-8 bytes must round-trip byte-for-byte")
        self.assertNotIn(b"\xef\xbf\xbd", out,
                         "no U+FFFD replacement chars may be written")
        self.assertIn(b"x = 3\r\n", out, "CRLF must stay CRLF")
        self.assertLessEqual(out.count(b"\n"), out.count(b"\r\n"))

    def test_utf8_bom_survives(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        (root / "app.py").write_bytes(b"\xef\xbb\xbfmarker = 1\nx = 2\n")
        diff = _replace_line_diff(2, "x = 2", "x = 3")
        res = apply_unified_diff(root, diff)
        self.assertTrue(res.applied)
        out = (root / "app.py").read_bytes()
        self.assertTrue(out.startswith(b"\xef\xbb\xbf"),
                        "the BOM must be preserved, not dropped or doubled")
        self.assertIn(b"marker = 1\nx = 3\n", out)


class TestEngineAutoFix(unittest.TestCase):
    def test_auto_fix_writes_verified_diff(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)

        class Stub:
            def chat(self, messages, **kw):
                import json
                return json.dumps({
                    "summary": "None crash", "root_cause": "x is None",
                    "confidence": "high",
                    "findings": [{"title": "boom", "file_path": "app.py",
                                  "start_line": 3, "end_line": 4,
                                  "explanation": "e", "evidence": "tb"}],
                    "recommended_fix": {"description": "guard None",
                                        "diff": GOOD_DIFF},
                })

        engine = InvestigationEngine(TraceConfig(), ollama=Stub())  # type: ignore[arg-type]
        req = InvestigationRequest(request_text="crash in app.py",
                                   project_dir=str(root),
                                   include_screenshot=False, auto_fix=True)
        from unittest import mock
        from trace_backend import investigation_engine as eng_mod
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req)
        self.assertIsNotNone(report.fix_applied)
        self.assertTrue(report.fix_applied["applied"])
        self.assertIn("if x is None", (root / "app.py").read_text())

    def test_auto_fix_skips_unverified_diff(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)

        class Stub:
            def chat(self, messages, **kw):
                import json
                return json.dumps({
                    "summary": "s", "root_cause": "r", "confidence": "high",
                    "findings": [{"title": "t", "file_path": "ghost.py",
                                  "start_line": 1, "end_line": 2}],
                    "recommended_fix": {"description": "d",
                                        "diff": "--- a/ghost.py\n+++ b/ghost.py\n"
                                                "@@ -1,1 +1,2 @@\n x\n+y\n"},
                })

        engine = InvestigationEngine(TraceConfig(), ollama=Stub())  # type: ignore[arg-type]
        req = InvestigationRequest(request_text="x", project_dir=str(root),
                                   include_screenshot=False, auto_fix=True)
        from unittest import mock
        from trace_backend import investigation_engine as eng_mod
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req)
        self.assertFalse((report.fix_applied or {}).get("applied", False))
        # Project untouched apart from the original files.
        self.assertFalse((root / "ghost.py").exists())

    def test_engine_apply_fix_dry_run(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        engine = InvestigationEngine(TraceConfig())
        before = (root / "app.py").read_text()
        out = engine.apply_fix(
            {"recommended_fix": {"description": "d", "diff": GOOD_DIFF,
                                 "diff_verified": True}},
            str(root), dry_run=True)
        self.assertTrue(out.get("ok"))
        self.assertEqual((root / "app.py").read_text(), before)

    def test_preview_does_not_trust_an_old_verification(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        engine = InvestigationEngine(TraceConfig())
        report = {"project_root": str(root),
                  "recommended_fix": {"diff": GOOD_DIFF, "diff_verified": True}}
        self.assertTrue(engine.apply_fix(report, None, dry_run=True)["ok"])
        source = root / "app.py"
        source.write_bytes(b"changed since diagnosis\n")
        preview = engine.apply_fix(report, None, dry_run=True)
        self.assertFalse(preview["ok"])
        self.assertIn("app.py", preview["reason"])
        self.assertEqual(source.read_bytes(), b"changed since diagnosis\n")
        self.assertFalse((root / "app.py.trace-bak").exists())

    def test_recalled_fix_updates_history_once(self):
        from trace_backend.server import InvestigationStore
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        config = TraceConfig(history_dir=str(root / "journal"))
        store = InvestigationStore(InvestigationEngine(config), config)
        record = {"investigation_id": "case", "status": "done", "report": {
            "project_root": str(root),
            "recommended_fix": {"diff": GOOD_DIFF, "diff_verified": True}}}
        store.history.record("case", record)
        self.assertTrue(store.apply_fix("case", True)["ok"])
        self.assertNotIn("fix_applied", store.resolve_report("case"))
        self.assertTrue(store.apply_fix("case", False)["applied"])
        reopened = InvestigationStore(InvestigationEngine(config), config)
        self.assertTrue(reopened.resolve_report("case")["fix_applied"]["applied"])
        self.assertFalse(reopened.apply_fix("case", False)["ok"])
        self.assertFalse((root / "app.py.trace-bak-1").exists())
        reopened.delete_history("case")
        reopened.history.record_fix("case", {"applied": True})
        self.assertIsNone(reopened.resolve_report("case"))

    def test_apply_fix_refused_for_explain_and_review(self):
        from types import SimpleNamespace
        from trace_backend.server import InvestigationStore

        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        config = TraceConfig(history_dir=str(root / "journal"))
        store = InvestigationStore(InvestigationEngine(config), config)
        before = (root / "app.py").read_text()
        for mode in ("explain", "review"):
            with self.subTest(mode=mode):
                job_id = f"inv-{mode}"
                store.jobs[job_id] = SimpleNamespace(
                    id=job_id, status="done",
                    request=InvestigationRequest(
                        request_text="inspect", project_dir=str(root),
                        include_screenshot=False, investigation_type=mode),
                    report={
                        "investigation_id": job_id,
                        "project_root": str(root),
                        "recommended_fix": {
                            "diff": GOOD_DIFF, "diff_verified": True},
                    })
                out = store.apply_fix(job_id, False)
                self.assertFalse(out["ok"])
                self.assertIn("debug mode", out["reason"])
                self.assertEqual((root / "app.py").read_text(), before)

    def test_apply_report_fix_helper(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        res = apply_report_fix(
            root, {"recommended_fix": {"diff": GOOD_DIFF}})
        self.assertTrue(res.applied)


class TestApplyFixHttp(unittest.TestCase):
    def _serve(self, root: Path, port: int):
        import threading
        from trace_backend.server import run_server
        import json

        class Stub:
            def chat(self, messages, **kw):
                return json.dumps({
                    "summary": "s", "root_cause": "r", "confidence": "high",
                    "findings": [{"title": "t", "file_path": "app.py",
                                  "start_line": 3, "end_line": 4}],
                    "recommended_fix": {"description": "guard",
                                        "diff": GOOD_DIFF}})

        config = TraceConfig(bind_host="127.0.0.1", bind_port=port,
                             history_dir=str(root / "journal"))
        engine = InvestigationEngine(config, ollama=Stub())  # type: ignore[arg-type]
        server = run_server(config, engine=engine, block=False)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _post(self, port: int, path: str, body: dict):
        import json
        import urllib.request
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())

    def test_apply_fix_endpoint_writes_file(self):
        import time
        import urllib.request
        import json
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        self._serve(root, 18795)
        _, started = self._post(18795, "/api/v1/investigations",
                                {"request_text": "fix it",
                                 "project_dir": str(root),
                                 "include_screenshot": False})
        inv = started["investigation_id"]
        for _ in range(150):
            with urllib.request.urlopen(
                    f"http://127.0.0.1:18795/api/v1/investigations/{inv}") as r:
                st = json.loads(r.read())
            if st["status"] in ("done", "error"):
                break
            time.sleep(0.1)
        self.assertEqual(st["status"], "done")
        code, out = self._post(18795, f"/api/v1/investigations/{inv}/apply-fix",
                               {"dry_run": False})
        self.assertEqual(code, 200)
        self.assertTrue(out.get("applied"))
        self.assertIn("if x is None", (root / "app.py").read_text())
        with urllib.request.urlopen(
                f"http://127.0.0.1:18795/api/v1/investigations/{inv}") as r:
            recalled = json.loads(r.read())
        self.assertTrue(recalled["report"]["fix_applied"]["applied"])

    def test_apply_fix_unknown_id_is_404(self):
        import urllib.error
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        self._serve(root, 18796)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._post(18796, "/api/v1/investigations/inv-nope/apply-fix", {})
        self.assertEqual(cm.exception.code, 404)


class TestDryRunFlag(unittest.TestCase):
    def _serve(self, root: Path, port: int):
        import threading
        import time
        from trace_backend.server import run_server

        class Stub:
            def chat(self, messages, **kw):
                return "{}"

        config = TraceConfig(bind_host="127.0.0.1", bind_port=port,
                             history_dir=str(root / "journal"))
        engine = InvestigationEngine(config, ollama=Stub())  # type: ignore[arg-type]
        server = run_server(config, engine=engine, block=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        time.sleep(0.3)

    def _post(self, port: int, path: str, body: dict):
        import json
        import urllib.error
        import urllib.request
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_cleanup_malformed_dry_run_never_deletes(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        backup = root / "app.py.trace-bak"
        backup.write_text("prev\n", encoding="utf-8")
        self._serve(root, 18799)
        for bad in (None, [], {}, "", "maybe"):
            with self.subTest(dry_run=bad):
                code, body = self._post(
                    18799, "/api/v1/cleanup-backups",
                    {"project_dir": str(root), "dry_run": bad})
                self.assertEqual(code, 400)
                self.assertEqual(body["error"]["code"], "bad_request")
        self.assertTrue(backup.is_file(),
                        "malformed dry_run must never remove backups")
        code, body = self._post(18799, "/api/v1/cleanup-backups",
                                {"project_dir": str(root)})
        self.assertEqual(code, 200)
        self.assertTrue(body["dry_run"])
        self.assertTrue(backup.is_file())
        code, body = self._post(18799, "/api/v1/cleanup-backups",
                                {"project_dir": str(root), "dry_run": "false"})
        self.assertEqual(code, 200)
        self.assertFalse(body["dry_run"])
        self.assertFalse(backup.exists())

    def test_apply_fix_rejects_malformed_dry_run(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        self._serve(root, 18800)
        for bad in (None, [], "maybe"):
            with self.subTest(dry_run=bad):
                code, body = self._post(
                    18800, "/api/v1/investigations/inv-nope/apply-fix",
                    {"dry_run": bad})
                self.assertEqual(code, 400)
                self.assertEqual(body["error"]["code"], "bad_request")
        code, _ = self._post(
            18800, "/api/v1/investigations/inv-nope/apply-fix",
            {"dry_run": "false"})
        self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main()



class TestBackupCleanup(unittest.TestCase):
    def _seed(self, root: Path):
        (root / "app.py").write_text("orig\n", encoding="utf-8")
        (root / "app.py.trace-bak").write_text("prev\n", encoding="utf-8")
        (root / "app.py.trace-bak-1").write_text("first\n", encoding="utf-8")
        sub = root / "pkg"
        sub.mkdir()
        (sub / "m.py.trace-bak").write_text("x\n", encoding="utf-8")
        (sub / "m.py").write_text("real\n", encoding="utf-8")
        # excluded dirs must not be scanned/removed
        exc = root / "node_modules"
        exc.mkdir()
        (exc / "x.js.trace-bak").write_text("no\n", encoding="utf-8")

    def test_list_backups_scoped_and_sorted(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        self._seed(root)
        found = list_backups(root)
        self.assertEqual(found, [
            "app.py.trace-bak", "app.py.trace-bak-1", "pkg/m.py.trace-bak",
        ])

    def test_cleanup_default_dry_run_lists_without_deleting(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        self._seed(root)
        res = cleanup_backups(root)  # dry_run defaults to True
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["removed"], [])
        self.assertTrue((root / "app.py.trace-bak").is_file())
        self.assertTrue((root / "pkg" / "m.py.trace-bak").is_file())

    def test_cleanup_explicit_removes_only_backups(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        self._seed(root)
        res = cleanup_backups(root, dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual(set(res["removed"]), {
            "app.py.trace-bak", "app.py.trace-bak-1", "pkg/m.py.trace-bak",
        })
        self.assertFalse((root / "app.py.trace-bak").exists())
        self.assertFalse((root / "app.py.trace-bak-1").exists())
        self.assertFalse((root / "pkg" / "m.py.trace-bak").exists())
        # originals untouched; excluded backup untouched
        self.assertTrue((root / "app.py").is_file())
        self.assertTrue((root / "pkg" / "m.py").is_file())
        self.assertTrue((root / "node_modules" / "x.js.trace-bak").is_file())

    def test_cleanup_no_root_is_refused(self):
        res = cleanup_backups(None, dry_run=False)
        self.assertFalse(res["ok"])
        self.assertTrue(res["warnings"])

    def test_engine_cleanup_backups_resolves_root(self):
        tmp, root = _project()
        self.addCleanup(tmp.cleanup)
        (root / "app.py.trace-bak").write_text("prev\n", encoding="utf-8")
        engine = InvestigationEngine(TraceConfig())
        listed = engine.cleanup_backups(str(root))
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["backups"], ["app.py.trace-bak"])
        self.assertTrue((root / "app.py.trace-bak").is_file())
        removed = engine.cleanup_backups(str(root), dry_run=False)
        self.assertEqual(removed["removed"], ["app.py.trace-bak"])
        self.assertFalse((root / "app.py.trace-bak").exists())
