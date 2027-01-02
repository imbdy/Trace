"""Tests: config knobs, .env loading rules, and the agent-iteration budget."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from trace_backend.config import TraceConfig
from trace_backend.investigation_engine import InvestigationEngine
from trace_backend.schemas import InvestigationRequest


class TestConfigEnv(unittest.TestCase):
    def setUp(self):
        # patch.dict restores by clearing and repopulating the mapping. On
        # Windows, restoring an empty value that way can silently *delete* an
        # inherited variable for native child processes, including Git.
        patcher = mock.patch.object(os, "environ", os.environ.copy())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_max_iterations_parsed_and_redacted(self):
        with mock.patch.dict(os.environ, {"TRACE_MAX_ITERATIONS": "37"}):
            cfg = TraceConfig.from_env()
        self.assertEqual(cfg.max_iterations, 37)
        self.assertEqual(cfg.redacted()["max_iterations"], 37)

    def test_max_iterations_out_of_range_fails_validation(self):
        base = TraceConfig()
        for bad in (1, 1001, -5):
            with self.subTest(bad=bad):
                problems = TraceConfig(max_iterations=bad).validate()
                self.assertTrue(any("max_iterations" in p for p in problems))
        self.assertEqual(base.validate(), [])
        self.assertEqual(base.max_iterations, 64)

    def test_feature_flags_default_off_and_parse_opt_in(self):
        with mock.patch("trace_backend.config._candidate_env_files",
                        return_value=[]):
            with mock.patch.dict(os.environ,
                                 {"TRACE_FEATURE_DETAILED_HEALTH": "1",
                                  "TRACE_FEATURE_OTHER": "0",
                                  "TRACE_FEATURE_": "1"}, clear=False):
                cfg = TraceConfig.from_env()
        self.assertTrue(cfg.feature_enabled("detailed_health"))
        self.assertFalse(cfg.feature_enabled("OTHER"))
        self.assertFalse(cfg.feature_enabled("MISSING"))
        self.assertNotIn("", cfg.feature_flags)
        self.assertTrue(cfg.redacted()["feature_flags"]["DETAILED_HEALTH"])
        self.assertFalse(TraceConfig().feature_enabled("DETAILED_HEALTH"))

    def test_dotenv_file_is_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# comment\n"
                "TRACE_MAX_ITERATIONS = 55 \n"
                'TRACE_HISTORY="0"\n'
                "EMPTY=\n"
            )
            with mock.patch("trace_backend.config._candidate_env_files",
                            return_value=[env_file]):
                with mock.patch.dict(os.environ, {}, clear=False):
                    cfg = TraceConfig.from_env()
        self.assertEqual(cfg.max_iterations, 55)
        # Quoted value parsed, bare "0" off-flag recognised.
        self.assertFalse(cfg.history_enabled)

    def test_dotenv_never_overrides_process_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("TRACE_MAX_ITERATIONS=99\n")
            self._tok = None
            with mock.patch("trace_backend.config._candidate_env_files",
                            return_value=[env_file]):
                with mock.patch.dict(os.environ,
                                     {"TRACE_MAX_ITERATIONS": "41"}):
                    cfg = TraceConfig.from_env()
        self.assertEqual(cfg.max_iterations, 41)

    def test_boolean_env_flags_fail_closed_on_malformed_values(self):
        cases = [
            ("TRACE_ALLOW_FILE_EDITS", "allow_file_edits", True),
            ("TRACE_HISTORY", "history_enabled", True),
            ("TRACE_ALLOW_TESTS", "allow_test_execution", False),
        ]
        for key, attr, default in cases:
            with self.subTest(key=key, case="default"):
                with mock.patch("trace_backend.config._candidate_env_files",
                                return_value=[]):
                    with mock.patch.dict(os.environ, {}, clear=False):
                        os.environ.pop(key, None)
                        cfg = TraceConfig.from_env()
                self.assertIs(getattr(cfg, attr), default)
            for bad in ("", "   ", "fasle", "disable", "2"):
                with self.subTest(key=key, bad=bad):
                    with mock.patch("trace_backend.config._candidate_env_files",
                                    return_value=[]):
                        with mock.patch.dict(os.environ, {key: bad}):
                            cfg = TraceConfig.from_env()
                    self.assertFalse(getattr(cfg, attr))
            with self.subTest(key=key, good="true"):
                with mock.patch("trace_backend.config._candidate_env_files",
                                return_value=[]):
                    with mock.patch.dict(os.environ, {key: " TRUE "}):
                        cfg = TraceConfig.from_env()
                self.assertTrue(getattr(cfg, attr))

    def test_malformed_numeric_env_vars_raise_readable_errors(self):
        cases = [
            ("TRACE_BIND_PORT", "abc"),
            ("TRACE_HISTORY_MAX", "-"),
            ("TRACE_CONNECT_TIMEOUT_S", "bad"),
            ("TRACE_MAX_ITERATIONS", "two"),
        ]
        for key, value in cases:
            with self.subTest(key=key):
                with mock.patch("trace_backend.config._candidate_env_files",
                                return_value=[]):
                    with mock.patch.dict(os.environ, {key: value}, clear=False):
                        with self.assertRaises(ValueError) as ctx:
                            TraceConfig.from_env()
                self.assertIn("Invalid Trace configuration", str(ctx.exception))
                self.assertIn(key, str(ctx.exception))

    def test_port_and_timeout_ranges_validated(self):
        bad = [
            ("TRACE_BIND_PORT", "70000"),
            ("TRACE_CONNECT_TIMEOUT_S", "0"),
            ("TRACE_READ_TIMEOUT_S", "99999"),
            ("TRACE_READ_TIMEOUT_S", "nan"),
        ]
        for key, value in bad:
            with self.subTest(key=key):
                with mock.patch("trace_backend.config._candidate_env_files",
                                return_value=[]):
                    with mock.patch.dict(os.environ, {key: value}, clear=False):
                        with self.assertRaises(ValueError) as ctx:
                            TraceConfig.from_env()
                self.assertIn(key, str(ctx.exception))

    def test_backend_module_reports_invalid_configuration_without_traceback(self):
        result = subprocess.run(
            [sys.executable, "-m", "trace_backend"],
            env={**os.environ, "TRACE_BIND_PORT": "abc"},
            capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("TRACE_BIND_PORT must be an integer", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_provider_retry_env_parse_and_bounds(self):
        with mock.patch("trace_backend.config._candidate_env_files",
                        return_value=[]):
            with mock.patch.dict(os.environ,
                                 {"TRACE_PROVIDER_RETRIES": "1",
                                  "TRACE_PROVIDER_RETRY_BACKOFF_S": "0.5"}):
                cfg = TraceConfig.from_env()
        self.assertEqual(cfg.provider_max_retries, 1)
        self.assertEqual(cfg.provider_retry_backoff_s, 0.5)
        for bad in (-1, 6):
            self.assertTrue(any("provider_max_retries" in p for p in
                                TraceConfig(provider_max_retries=bad).validate()))
        for bad in (-0.1, 11.0):
            self.assertTrue(any("provider_retry_backoff_s" in p for p in
                                TraceConfig(provider_retry_backoff_s=bad).validate()))

    def test_provider_urls_validate_authority_and_path(self):
        for base in ("http://", "http://localhost:", "http://localhost:65536",
                     "http://local host", "http://@localhost", "http://localhost?",
                     "http://localhost/#", "http://localhost/api", "///"):
            with self.subTest(base=base):
                self.assertTrue(TraceConfig(api_base=base).validate())
        self.assertEqual(TraceConfig(api_base="http://[::1]:11434/").validate(), [])
        self.assertEqual(TraceConfig(provider="openai-compatible",
                                     api_base="https://provider.example/v1/").validate(), [])


class TestIterationBudget(unittest.TestCase):
    """TRACE_MAX_ITERATIONS actually drives the graph's cycle guard."""

    def setUp(self):
        import tempfile as _t
        self.tmp = _t.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "pyproject.toml").write_text("[project]\nname='x'\n")

    def test_tiny_budget_stops_the_run_honestly(self):
        ollama = _StubChat()
        engine = InvestigationEngine(TraceConfig(max_iterations=3), ollama=ollama)
        req = InvestigationRequest(request_text="debug me",
                                   project_dir=str(self.root),
                                   include_screenshot=False)
        with self.assertRaises(RuntimeError) as ctx:
            engine.investigate(req)
        self.assertIn("exceeded 3 steps", str(ctx.exception))


class _StubChat:
    def chat(self, messages, **kwargs):
        return "{}"


if __name__ == "__main__":
    unittest.main()
