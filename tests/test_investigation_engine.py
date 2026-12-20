"""Tests: cancellation, missing project, screenshot cleanup, inspector safety."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from trace_backend import investigation_engine as eng_mod
from trace_backend.config import TraceConfig
from trace_backend.investigation_engine import InvestigationCancelled, InvestigationEngine
from trace_backend.project_inspector import (
    ErrorInfo,
    build_model_context,
    extract_error_info,
    find_project_root,
    redact_secrets,
    resolve_within_root,
    safe_read,
)
from trace_backend.schemas import InvestigationRequest, InvestigationReport
from trace_backend.screenshot_service import ScreenshotResult, dispose
from trace_backend.validator import sanitize_report


def _cfg():
    return TraceConfig(ollama_host="http://127.0.0.1:11434",
                       ollama_model="gemma4:31b-cloud")


class FakeOllama:
    """Minimal stub matching OllamaClient.chat signature."""

    def __init__(self, response: str = "", delay: float = 0.0):
        self.response = response
        self.delay = delay
        self.calls = 0
        self.last_messages: list = []

    def chat(self, messages, **kwargs):
        from trace_backend.ollama_client import OllamaCancelledError
        self.calls += 1
        self.last_messages = messages
        cancel = kwargs.get("cancel_event")
        if self.delay:
            deadline = time.time() + self.delay
            while time.time() < deadline:
                if cancel is not None and cancel.is_set():
                    raise OllamaCancelledError("cancelled")
                time.sleep(0.02)
        if cancel is not None and cancel.is_set():
            raise OllamaCancelledError("cancelled")
        return self.response


GOOD_JSON = ('{"summary": "Null deref", "root_cause": "x is None", '
             '"confidence": "medium", "confidence_rationale": "traceback", '
             '"findings": [{"title": "boom", "file_path": "app.py", '
             '"start_line": 1, "end_line": 2, "explanation": "e", "evidence": "tb"}], '
             '"recommended_fix": {"description": "guard None"}, '
             '"alternative_hypotheses": ["other"], "needs_more_info": [], '
             '"evidence_summary": "ev"}')


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "pyproject.toml").write_text("[project]\nname='x'\n")
        (self.root / "app.py").write_text(
            "def boom(x):\n    return x.strip()\n\n\nboom(None)\n")

    def tearDown(self):
        self.tmp.cleanup()

    def _engine(self, response=GOOD_JSON, delay=0.0,
                screenshot: ScreenshotResult | None = None):
        ollama = FakeOllama(response, delay)
        engine = InvestigationEngine(_cfg(), ollama=ollama)  # type: ignore[arg-type]
        return engine, ollama

    def test_full_pipeline_verifies_paths(self):
        engine, _ = self._engine()
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False,
            terminal_output='Traceback (most recent call last):\n  File "app.py", line 4, in <module>\n    boom(None)\nAttributeError: NoneType')
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req)
        self.assertIsInstance(report, InvestigationReport)
        self.assertTrue(report.findings)
        # app.py finding verified against disk.
        app_findings = [f for f in report.findings if f.file_path == "app.py"]
        self.assertTrue(app_findings and app_findings[0].verified)
        self.assertIn("def boom", app_findings[0].code_excerpt)

    def test_explain_mode_skips_error_extraction(self):
        engine, ollama = self._engine()
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]), \
                mock.patch.object(eng_mod, "extract_error_info") as mock_extract:
            req = InvestigationRequest(
                request_text="How does app.py work?",
                project_dir=str(self.root), include_screenshot=False,
                investigation_type="explain")
            report = engine.investigate(req)
        # Error extraction must not be called in explain mode.
        mock_extract.assert_not_called()
        self.assertIsInstance(report, InvestigationReport)
        # The model was called with the explain system prompt, not the debug one.
        self.assertEqual(ollama.calls, 1)
        system_msg = ollama.last_messages[0]
        self.assertEqual(system_msg["role"], "system")
        self.assertIn("code-explanation assistant", system_msg["content"])
        self.assertNotIn("unified diff", system_msg["content"])

    def test_explain_mode_does_not_run_tests(self):
        engine, _ = self._engine()
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]), \
                mock.patch.object(eng_mod, "run_project_tests") as mock_tests:
            req = InvestigationRequest(
                request_text="Explain the code in app.py",
                project_dir=str(self.root), include_screenshot=False,
                investigation_type="explain", run_tests=True)
            report = engine.investigate(req)
        # run_tests must be ignored in explain mode.
        mock_tests.assert_not_called()
        self.assertIsInstance(report, InvestigationReport)

    def test_explain_mode_reads_files_and_reports(self):
        engine, ollama = self._engine()
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            req = InvestigationRequest(
                request_text="Explain what boom() does in app.py",
                project_dir=str(self.root), include_screenshot=False,
                investigation_type="explain")
            report = engine.investigate(req)
        self.assertIsInstance(report, InvestigationReport)
        # The model was called with the explain system prompt.
        self.assertEqual(ollama.calls, 1)
        system_msg = ollama.last_messages[0]
        self.assertEqual(system_msg["role"], "system")
        self.assertIn("code-explanation assistant", system_msg["content"])
        self.assertNotIn("unified diff", system_msg["content"])

    def test_review_mode_skips_extraction_and_uses_review_prompt(self):
        engine, ollama = self._engine()
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]), \
                mock.patch.object(eng_mod, "extract_error_info") as mock_extract:
            req = InvestigationRequest(
                request_text="Review app.py for risks",
                project_dir=str(self.root), include_screenshot=False,
                investigation_type="review")
            report = engine.investigate(req)
        mock_extract.assert_not_called()
        self.assertIsInstance(report, InvestigationReport)
        self.assertEqual(ollama.calls, 1)
        system_msg = ollama.last_messages[0]
        self.assertEqual(system_msg["role"], "system")
        self.assertIn("code-review assistant", system_msg["content"])
        self.assertIn("severity", system_msg["content"])
        # A review with no crash still produces a usable verdict.
        self.assertEqual(report.summary, "Null deref")

    def test_content_search_reads_relevant_file_not_just_names(self):
        import os
        pricing = self.root / "pricing.py"
        pricing.write_text(
            "def calculate_total(items):\n    return sum(items)\n")
        os.utime(pricing, (1_000_000_000, 1_000_000_000))
        for i in range(25):
            (self.root / f"decoy_{i:02d}.py").write_text(f"x = {i}\n")
        engine, ollama = self._engine(
            response='{"summary":"s","root_cause":"r","confidence":"low"}')
        req = InvestigationRequest(
            request_text="calculate_total fails", project_dir=str(self.root),
            include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics",
                               return_value=[]), \
                mock.patch.object(eng_mod, "search_many",
                                  wraps=eng_mod.search_many) as search:
            engine.investigate(req)
        prompt = ollama.last_messages[-1]["content"]
        self.assertIn(f"FILE: {self.root.resolve() / 'pricing.py'}", prompt)
        self.assertIn("def calculate_total", prompt)
        self.assertEqual(search.call_count, 1,
                         "content search must be reused by intelligence")

    def test_extra_context_is_included_in_analysis_prompt(self):
        engine, ollama = self._engine()
        req = InvestigationRequest(
            request_text="Why does app.py crash?",
            project_dir=str(self.root),
            include_screenshot=False,
            extra_context="Reproduced only after running with --strict mode; token=sk-secret1234567890",
        )
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            engine.investigate(req)
        prompt = ollama.last_messages[-1]["content"]
        self.assertIn("ADDITIONAL CONTEXT:", prompt)
        self.assertIn("--strict mode", prompt)
        self.assertNotIn("sk-secret1234567890", prompt)

    def test_extra_context_preserved_when_files_fill_budget(self):
        (self.root / "app.py").write_text(
            "def boom(x):\n    return x.strip()\n" + "x = 1\n" * 6000)
        engine, ollama = self._engine()
        req = InvestigationRequest(
            request_text="Why does app.py crash?",
            project_dir=str(self.root),
            include_screenshot=False,
            extra_context="Reproduced only after running with --strict mode",
        )
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            engine.investigate(req)
        prompt = ollama.last_messages[-1]["content"]
        self.assertIn("ADDITIONAL CONTEXT:", prompt)
        self.assertIn("--strict mode", prompt)
        self.assertIn("FILE:", prompt)

    def test_explain_and_review_modes_ignore_auto_fix(self):
        diff = ("--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,4 @@\n"
                " def boom(x):\n-    return x.strip()\n"
                "+    if x is None:\n+        return None\n"
                "+    return x.strip()\n")
        response = json.dumps({
            "summary": "s", "root_cause": "r", "confidence": "medium",
            "findings": [{"title": "t", "file_path": "app.py",
                          "start_line": 1, "end_line": 2}],
            "recommended_fix": {"description": "guard None", "diff": diff},
        })
        for mode in ("explain", "review"):
            with self.subTest(mode=mode):
                before = (self.root / "app.py").read_text()
                engine, _ = self._engine(response=response)
                req = InvestigationRequest(
                    request_text="Inspect app.py", project_dir=str(self.root),
                    include_screenshot=False, investigation_type=mode,
                    auto_fix=True)
                with mock.patch.object(eng_mod, "collect_diagnostics",
                                       return_value=[]):
                    report = engine.investigate(req)
                self.assertEqual((self.root / "app.py").read_text(), before)
                self.assertIsNone(report.fix_applied)
                self.assertTrue(any("Auto-fix ignored" in w
                                    for w in report.warnings))

    def test_cancellation_before_model(self):
        engine, _ = self._engine(delay=2.0)
        req = InvestigationRequest(request_text="hang?", project_dir=str(self.root),
                                   include_screenshot=False)
        cancel = threading.Event()
        errors: list = []

        def run():
            try:
                with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
                    engine.investigate(req, cancel_event=cancel)
            except InvestigationCancelled as e:
                errors.append(e)

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.2)
        cancel.set()
        t.join(timeout=10)
        self.assertTrue(errors, "expected InvestigationCancelled")

    def test_missing_files_yields_honest_report(self):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        eroot = Path(empty.name)
        # Detectable root (.git marker) but zero readable source files:
        # only a binary blob, which the allowlist skips.
        (eroot / ".git").mkdir()
        (eroot / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        engine, _ = self._engine(response='{"summary":"?","root_cause":"?","confidence":"low"}')
        req = InvestigationRequest(request_text="something broke",
                                   project_dir=str(eroot),
                                   include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req)
        self.assertEqual(report.confidence, "low")
        self.assertTrue(report.needs_more_info)

    def test_screenshot_temp_file_cleaned_up(self):
        png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
        import os
        fd_path = str(self.root / "shot.png")
        with open(fd_path, "wb") as f:
            f.write(png)
        shot = ScreenshotResult(width=10, height=10, source="test",
                                png_bytes=png, temp_path=fd_path)
        engine, _ = self._engine()
        req = InvestigationRequest(request_text="x", project_dir=str(self.root),
                                   include_screenshot=True)
        with mock.patch.object(eng_mod, "capture_screenshot", return_value=shot), \
             mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            engine.investigate(req)
        self.assertFalse(os.path.exists(fd_path), "temp screenshot must be deleted")
        self.assertIsNone(shot.temp_path)

    def test_screenshot_temp_file_disposed_when_merge_never_runs(self):
        """Cancel landing between capture and merge used to leak the temp
        screenshot file: dispose must still happen via the pending record."""
        import os
        png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
        fd_path = str(self.root / "shot2.png")
        with open(fd_path, "wb") as f:
            f.write(png)
        shot = ScreenshotResult(width=10, height=10, source="test",
                                png_bytes=png, temp_path=fd_path)
        engine, _ = self._engine()
        req = InvestigationRequest(request_text="x", project_dir=str(self.root),
                                   include_screenshot=True)
        cancel = threading.Event()

        def capture_and_cancel(*a, **kw):
            # Cancel fires while the parallel capture is still in flight, so
            # the merge never runs — exactly the old leak window.
            cancel.set()
            return shot

        with mock.patch.object(eng_mod, "capture_screenshot",
                               side_effect=capture_and_cancel), \
             mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            with self.assertRaises(InvestigationCancelled):
                engine.investigate(req, cancel_event=cancel)
        self.assertFalse(os.path.exists(fd_path),
                         "pending capture must be disposed even when the "
                         "merge never runs")

    def test_dispose_removes_file(self):
        fd_path = str(self.root / "t.png")
        Path(fd_path).write_bytes(b"data")
        r = ScreenshotResult(width=1, height=1, source="t",
                             png_bytes=b"data", temp_path=fd_path)
        dispose(r)
        self.assertFalse(Path(fd_path).exists())
        self.assertIsNone(r.temp_path)

    def test_intelligence_and_test_note_are_redacted_before_the_model(self):
        """Search-hit snippets and test-runner output are raw disk text; they
        must pass the same redaction gate as the rest of the bundle."""
        engine, ollama = self._engine()
        intel = ("SEARCH HITS:\n"
                 "hit [api_key] app.py:2: API_KEY = 'sk-abcdef1234567890'")
        test_note = ("TESTS (pytest): \n"
                     "FAILED app.py::boom - bearer ghp_0123456789abcdef0123")
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False,
            run_tests=True)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]), \
                mock.patch.object(eng_mod, "_gather_intelligence",
                                  return_value=intel), \
                mock.patch.object(eng_mod, "run_project_tests",
                                  return_value={"ran": True,
                                                "command": ["pytest"],
                                                "reason": "",
                                                "output": test_note}):
            engine.investigate(req)
        prompt = ollama.last_messages[-1]["content"]
        self.assertNotIn("sk-abcdef1234567890", prompt)
        self.assertNotIn("ghp_0123456789abcdef0123", prompt)
        self.assertIn("REDACTED", prompt)

    def test_evidence_summary_records_graph_trace(self):
        """The agent graph's visited path is visible in the evidence —
        transparency about how the verdict was produced."""
        engine, _ = self._engine()
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req)
        self.assertIn("trace-investigation", report.evidence_summary)
        # Per-branch parallel timings are part of the transparent verdict.
        self.assertIn("Timing: capture:", report.evidence_summary)


class TestGraphBehaviors(unittest.TestCase):
    """New agent-graph capabilities: bounded repair loop + parallel resilience."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "pyproject.toml").write_text("[project]\nname='x'\n")
        (self.root / "app.py").write_text(
            "def boom(x):\n    return x.strip()\n\n\nboom(None)\n")

    def _engine(self, responses: list[str]):
        ollama = _QueueOllama(responses)
        return InvestigationEngine(_cfg(), ollama=ollama), ollama

    def test_malformed_output_repairs_once_then_verifies(self):
        """Garbage JSON → one bounded repair re-ask → good verdict verified."""
        queue_engine, queue_ollama = self._engine(["not json at all", GOOD_JSON])
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = queue_engine.investigate(req)
        self.assertEqual(queue_ollama.calls, 2, "malformed verdict must be re-asked once")
        self.assertTrue(report.findings)
        verified = [f for f in report.findings if f.verified]
        self.assertTrue(verified, "repaired verdict must still pass validation")

    def test_repair_never_loops_forever(self):
        """Two malformed replies → the run degrades honestly, calls stop at 2."""
        engine, ollama = self._engine(["not json", "still not json"])
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req)
        self.assertEqual(ollama.calls, 2)
        self.assertEqual(report.confidence, "low")
        self.assertTrue(any("Malformed model output" in w
                            for w in report.warnings))

    def test_repair_unavailable_degrades_honest(self):
        """If the repair re-ask itself fails, the honest low-confidence
        report is produced — no crash, no fabrication."""
        engine, ollama = self._engine(["not json", "not json either"])
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req)
        self.assertEqual(report.confidence, "low")

    def test_semantically_malformed_json_triggers_repair(self):
        """`{"findings": "none"}` parses fine but is shape-wrong: it must be
        re-asked once instead of silently accepted as an empty verdict."""
        bad = json.dumps({"summary": "none", "root_cause": "none",
                          "confidence": "high", "findings": "none"})
        queue_engine, queue_ollama = self._engine([bad, GOOD_JSON])
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = queue_engine.investigate(req)
        self.assertEqual(queue_ollama.calls, 2, "shape-wrong verdict must be re-asked")
        self.assertTrue(report.findings)

    def test_empty_findings_list_is_not_malformed(self):
        """A legal honest `findings: []` verdict must NOT trigger a repair."""
        honest = json.dumps({"summary": "not enough evidence",
                             "root_cause": "unclear", "confidence": "low",
                             "findings": []})
        engine, ollama = self._engine([honest])
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req)
        self.assertEqual(ollama.calls, 1, "empty findings is a legal verdict")
        self.assertFalse(any("Malformed" in w for w in report.warnings))

    def test_collection_failure_is_recorded_not_fatal(self):
        """A tool that raises inside a parallel branch must degrade to a
        warning, never crash the pipeline."""
        engine, _ = self._engine([GOOD_JSON])

        def broken(*a, **kw):
            raise RuntimeError("linter subprocess exploded")

        with mock.patch.object(eng_mod, "collect_diagnostics", new=broken):
            req = InvestigationRequest(
                request_text="AttributeError in app.py",
                project_dir=str(self.root), include_screenshot=False)
            report = engine.investigate(req)
        self.assertTrue(any("Diagnostics collection failed" in w
                            for w in report.warnings))
        self.assertTrue(report.findings)


class _QueueOllama:
    """Stub Ollama client that returns queued responses in order."""

    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.calls = 0
        self.last_messages: list = []

    def chat(self, messages, **kwargs):
        self.calls += 1
        self.last_messages = messages
        return self.responses[min(self.calls, len(self.responses)) - 1]


class TestFollowUp(unittest.TestCase):
    """Feature 2: asking a follow-up question about a prior verdict."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "pyproject.toml").write_text("[project]\nname='x'\n")
        (self.root / "app.py").write_text(
            "def boom(x):\n    return x.strip()\n\n\nboom(None)\n")

    def _engine(self, response=GOOD_JSON, delay: float = 0.0):
        ollama = FakeOllama(response, delay)
        return InvestigationEngine(_cfg(), ollama=ollama), ollama

    def _request(self, **kw):
        base = dict(request_text="which line crashes?",
                    project_dir=str(self.root), include_screenshot=False,
                    follow_up_of="inv-parent")
        base.update(kw)
        return InvestigationRequest(**base)

    def _prior(self) -> InvestigationReport:
        rep = InvestigationEngine._parse_report("inv-parent", GOOD_JSON)
        return sanitize_report(self.root, rep)

    def test_follow_up_reuses_prior_report_and_links_parent(self):
        engine, ollama = self._engine()
        prior = self._prior()
        stages: list[str] = []
        report = engine.follow_up(self._request(), prior,
                                  lambda stage, message: stages.append(stage),
                                  None, investigation_id="inv-child")
        self.assertEqual(report.investigation_id, "inv-child")
        self.assertEqual(report.follow_up_of, "inv-parent")
        self.assertEqual(report.to_dict()["follow_up_of"], "inv-parent")
        # Findings are validated against disk, exactly like a first-pass run.
        self.assertTrue(report.findings[0].verified)
        self.assertTrue(report.findings[0].code_excerpt)
        self.assertEqual(stages[0], "receive")
        self.assertIn("model_analysis", stages)
        self.assertEqual(stages[-1], "report")
        # The prior verdict was actually sent to the model as context.
        prompt = ollama.last_messages[-1]["content"]
        self.assertIn("Null deref", prompt)
        self.assertIn("inv-parent", prompt)
        # The cited file was re-read from disk with real line numbers.
        self.assertIn("def boom(x):", prompt)
        self.assertIn("   1: def boom(x):", prompt)

    def test_follow_up_includes_fix_status_and_new_file(self):
        engine, ollama = self._engine()
        (self.root / "helper.py").write_text(
            "def helper():\n    return 42\n", encoding="utf-8")
        prior = self._prior().to_dict()
        prior["fix_applied"] = {"applied": True, "applied_files": ["app.py"],
                                "dry_run": False, "warnings": []}
        report = engine.follow_up(
            self._request(request_text="what changed in helper.py after the fix?"),
            prior, None, None, investigation_id="inv-child")
        self.assertEqual(report.follow_up_of, "inv-parent")
        prompt = ollama.last_messages[-1]["content"]
        self.assertIn("fix_applied: applied=True", prompt)
        self.assertIn("files=[app.py]", prompt)
        self.assertIn("helper.py", prompt)
        self.assertIn("def helper():", prompt)

    def test_follow_up_accepts_a_recalled_report_dict(self):
        engine, ollama = self._engine()
        prior = self._prior().to_dict()
        report = engine.follow_up(self._request(), prior, None, None,
                                  investigation_id="inv-child")
        self.assertEqual(report.follow_up_of, "inv-parent")
        self.assertIn("inv-parent", ollama.last_messages[-1]["content"])

    def test_follow_up_without_project_dir_is_honest(self):
        engine, _ = self._engine()
        report = engine.follow_up(self._request(project_dir=None), self._prior(),
                                  None, None, investigation_id="inv-child")
        self.assertEqual(report.follow_up_of, "inv-parent")
        self.assertTrue(any("Project root" in n for n in report.needs_more_info))
        # Locations could not be checked, so they are labelled, not dropped.
        self.assertFalse(report.findings[0].verified)
        self.assertIn("[UNVERIFIED", report.findings[0].evidence)

    def test_follow_up_without_a_prior_report_says_so(self):
        engine, _ = self._engine()
        report = engine.follow_up(self._request(), None, None, None,
                                  investigation_id="inv-child")
        self.assertTrue(any("No prior report" in w for w in report.warnings))

    def test_follow_up_validates_the_request(self):
        engine, ollama = self._engine()
        report = engine.follow_up(self._request(request_text="  "), self._prior(),
                                  None, None, investigation_id="inv-child")
        self.assertEqual(report.confidence, "low")
        self.assertEqual(ollama.calls, 0)
        self.assertTrue(any("request_text" in w for w in report.warnings))

    def test_follow_up_can_be_cancelled(self):
        engine, _ = self._engine(delay=0.5)
        cancel = threading.Event()
        errors: list[Exception] = []

        def run():
            try:
                engine.follow_up(self._request(), self._prior(), None, cancel,
                                 investigation_id="inv-child")
            except Exception as e:  # noqa: BLE001 - test records the failure
                errors.append(e)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        time.sleep(0.2)
        cancel.set()
        t.join(timeout=10)
        self.assertTrue(errors)
        self.assertIsInstance(errors[0], InvestigationCancelled)



class TestInspectorSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".git").mkdir()
        (self.root / "app.py").write_text("print(1)\n")
        (self.root / ".venv").mkdir()
        (self.root / ".venv" / "evil.py").write_text("print(2)\n")
        (self.root / "secret.py").write_text("API_KEY = 'sk-abcdef123456'\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_find_root_via_git(self):
        sub = self.root / "pkg"
        sub.mkdir()
        self.assertEqual(find_project_root(sub), self.root.resolve())

    def test_traversal_rejected(self):
        self.assertIsNone(resolve_within_root(self.root, "../escape.py"))

    def test_excluded_dir_rejected(self):
        content, note = safe_read(self.root, ".venv/evil.py")
        self.assertIsNone(content)
        self.assertIn("excluded", note)

    def test_secrets_redacted(self):
        out = redact_secrets("API_KEY = 'sk-abcdef1234567890' and password: hunter2")
        self.assertNotIn("sk-abcdef1234567890", out)
        self.assertIn("REDACTED", out)

    def test_modern_secret_shapes_are_redacted(self):
        secrets_ = [
            "abcdef1234567890",
            "jsonsecret12345",
            "supersecret",
            "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
            "MIIBverysecret",
        ]
        sample = (
            "Authorization: Bearer abcdef1234567890\n"
            '{"api_key": "jsonsecret12345"}\n'
            "postgres://admin:supersecret@db.internal/app\n"
            "github_pat_11ABCDEFG0123456789_abcdefghijklmnop\n"
            "-----BEGIN PRIVATE KEY-----\nMIIBverysecret\n"
            "-----END PRIVATE KEY-----\n")
        out = redact_secrets(sample)
        for secret in secrets_:
            self.assertNotIn(secret, out)
        self.assertIn("REDACTED", out)

    def test_model_context_budget_truncates_instead_of_negative_slicing(self):
        bundle = build_model_context(
            request_text="r" * 200, error=ErrorInfo(),
            files=[(Path("big.py"), "X" * 5000)],
            diagnostics=[], local_summary="", budget_chars=400)
        self.assertLessEqual(len(bundle), 400)
        self.assertIn("FILE: big.py", bundle)
        self.assertIn("truncated to fit context budget", bundle)
        self.assertNotIn("X" * 1000, bundle)

    def test_error_extraction_reads_node_and_compiler_locations(self):
        node = ("TypeError: cannot read properties of undefined\n"
                "    at handler (C:\\app\\src\\route.ts:42:7)\n"
                "    at async run (file:///C:/app/src/main.js:8:3)")
        info = extract_error_info(node)
        self.assertTrue(info.message.startswith("TypeError:"))
        locations = [(f.file, f.line) for f in info.frames]
        self.assertIn(("C:\\app\\src\\route.ts", 42), locations)
        self.assertTrue(any(p.endswith("main.js") and n == 8
                            for p, n in locations))

        tsc = ("src/app.ts(12,4): error TS2322: Type 'string' is not "
               "assignable to type 'number'.\nFound 1 error.\n")
        info = extract_error_info(tsc)
        self.assertTrue(info.message.startswith("src/app.ts(12,4): error TS2322"))
        self.assertEqual((info.frames[0].file, info.frames[0].line),
                         ("src/app.ts", 12))


class _StreamingOllama:
    """Stub that feeds ``on_token`` chunks then returns a full reply."""

    def __init__(self, response: str = GOOD_JSON, chunk_size: int = 500,
                 chunks: int = 8):
        self.response = response
        self.chunk_size = chunk_size
        self.chunks = chunks
        self.calls = 0

    def chat(self, messages, **kwargs):
        self.calls += 1
        on_token = kwargs.get("on_token")
        data = "Y" * self.chunk_size
        if callable(on_token):
            for _ in range(self.chunks):
                on_token(data)
        return self.response


class TestStreamingReasoning(unittest.TestCase):
    """The silent 'Thinking…' gap is filled with throttled reasoning ticks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "pyproject.toml").write_text("[project]\nname='x'\n")
        (self.root / "app.py").write_text("def boom(x):\n    return x.strip()\n")

    def _run(self, chunks: int):
        recorder: list[tuple[str, str]] = []

        def record(ev):
            recorder.append((ev.stage, ev.message))

        ollama = _StreamingOllama(chunks=chunks)
        engine = InvestigationEngine(_cfg(), ollama=ollama)
        req = InvestigationRequest(
            request_text="AttributeError in app.py",
            project_dir=str(self.root), include_screenshot=False)
        with mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
            report = engine.investigate(req, progress_cb=record)
        return report, recorder

    def test_reasoning_ticks_reach_progress_events(self):
        report, recorder = self._run(chunks=8)
        self.assertIsInstance(report, InvestigationReport)
        ticks = [m for stage, m in recorder if stage == "model_analysis"
                 and m.startswith("thinking ▸ …")]
        self.assertGreaterEqual(len(ticks), 2)
        self.assertTrue(all("\n" not in t for t in ticks))

    def test_reasoning_ticks_are_capped_per_call(self):
        _, recorder = self._run(chunks=100)  # 100 × 500 chars ≫ the cap
        ticks = [m for stage, m in recorder if m.startswith("thinking ▸ …")]
        self.assertEqual(len(ticks), eng_mod._STREAM_TICK_MAX)

    def test_thinker_tail_collapses_whitespace(self):
        emit: list[tuple[str, str]] = []
        cb = eng_mod._stream_thinker(lambda s, m: emit.append((s, m)))
        cb("line1\n\n  line2   ")
        self.assertEqual(emit, [])
        cb("x" * 600)
        self.assertEqual(emit[0][0], "model_analysis")
        self.assertNotIn("\n", emit[0][1])
        self.assertTrue(emit[0][1].endswith("x" * 10))

    def test_emit_failure_never_breaks_the_stream(self):
        def broken(stage, message):
            raise RuntimeError("ui blew up")

        cb = eng_mod._stream_thinker(broken)
        cb("y" * 1000)  # must not raise
        cb("y" * 1000)  # a capped, still-nonraising second pass


if __name__ == "__main__":
    unittest.main()
