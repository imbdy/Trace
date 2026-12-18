"""Tests: screenshot failure is graceful; server is loopback-only; open-file validation;
provider connection probe (POST /api/v1/config/test)."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from trace_backend.config import TraceConfig
from trace_backend.history import HistoryJournal
from trace_backend.investigation_engine import InvestigationEngine
from trace_backend.ollama_client import OllamaConnectionError
from trace_backend.schemas import InvestigationRequest
from trace_backend.screenshot_service import ScreenshotCaptureError
from trace_backend import investigation_engine as eng_mod
from trace_backend.server import PROBE_TIMEOUT_S, open_file_in_editor, run_server
from unittest import mock


class TestScreenshotGraceful(unittest.TestCase):
    def test_capture_failure_does_not_kill_pipeline(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pyproject.toml").write_text("[project]\nname='z'\n")
            (root / "a.py").write_text("x = 1\n")

            class StubOllama:
                def chat(self, messages, **kw):
                    return '{"summary": "s", "root_cause": "r", "confidence": "low"}'

            engine = InvestigationEngine(TraceConfig(), ollama=StubOllama())  # type: ignore[arg-type]
            req = InvestigationRequest(request_text="help", project_dir=str(root),
                                       include_screenshot=True)
            with mock.patch.object(eng_mod, "capture_screenshot",
                                   side_effect=ScreenshotCaptureError(
                                       "no backend", hint="pip install mss pillow")), \
                 mock.patch.object(eng_mod, "collect_diagnostics", return_value=[]):
                report = engine.investigate(req)
            self.assertEqual(report.confidence, "low")
            self.assertIn("screenshot", report.evidence_summary.lower())


class TestServer(unittest.TestCase):
    def test_loopback_binding_and_flow(self):
        config = TraceConfig(bind_host="127.0.0.1", bind_port=18777)

        class StubOllama:
            def chat(self, messages, **kw):
                return '{"summary": "s", "root_cause": "r", "confidence": "low"}'

        engine = InvestigationEngine(config, ollama=StubOllama())  # type: ignore[arg-type]
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "pyproject.toml").write_text("[project]\nname='q'\n")
            server = run_server(config, engine=engine, block=False)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                time.sleep(0.3)
                # health
                with urllib.request.urlopen("http://127.0.0.1:18777/api/v1/health") as r:
                    self.assertEqual(json.loads(r.read())["ok"], True)
                # start investigation
                payload = json.dumps({"request_text": "hi", "project_dir": td,
                                      "include_screenshot": False}).encode()
                req = urllib.request.Request(
                    "http://127.0.0.1:18777/api/v1/investigations",
                    data=payload, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req) as r:
                    inv_id = json.loads(r.read())["investigation_id"]
                # poll for completion
                for _ in range(100):
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:18777/api/v1/investigations/{inv_id}") as r:
                        status = json.loads(r.read())
                    if status["status"] in ("done", "error", "cancelled"):
                        break
                    time.sleep(0.1)
                self.assertIn(status["status"], ("done", "error", "cancelled"))
            finally:
                server.shutdown()
                server.server_close()

    def test_detailed_health_feature_flag_is_opt_in(self):
        class StubOllama:
            def chat(self, messages, **kw):
                return "{}"

        off = TraceConfig(bind_host="127.0.0.1", bind_port=18780)
        server = run_server(off, engine=InvestigationEngine(off, ollama=StubOllama()),
                            block=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            time.sleep(0.3)
            with urllib.request.urlopen(
                    "http://127.0.0.1:18780/api/v1/health") as r:
                body = json.loads(r.read())
            self.assertNotIn("provider", body)
        finally:
            server.shutdown()
            server.server_close()

        on = TraceConfig(bind_host="127.0.0.1", bind_port=18781,
                         feature_flags={"DETAILED_HEALTH": True})
        server = run_server(on, engine=InvestigationEngine(on, ollama=StubOllama()),
                            block=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            time.sleep(0.3)
            with urllib.request.urlopen(
                    "http://127.0.0.1:18781/api/v1/health") as r:
                body = json.loads(r.read())
            self.assertEqual(body["provider"], "ollama")
            self.assertTrue(body["feature_flags"]["DETAILED_HEALTH"])
        finally:
            server.shutdown()
            server.server_close()

    def test_non_loopback_bind_rejected(self):
        config = TraceConfig(bind_host="0.0.0.0", bind_port=18778)
        with self.assertRaises(ValueError):
            run_server(config, block=False)

    def test_open_missing_file(self):
        res = open_file_in_editor("/nonexistent-trace-xyz/file.py")
        self.assertFalse(res["ok"])

    def test_rejects_cross_origin_and_bad_host(self):
        import http.client
        config = TraceConfig(bind_host="127.0.0.1", bind_port=18779)

        class StubOllama:
            def chat(self, messages, **kw):
                return "{}"

        engine = InvestigationEngine(config, ollama=StubOllama())  # type: ignore[arg-type]
        server = run_server(config, engine=engine, block=False)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            time.sleep(0.3)
            # Cross-origin browser POST must be rejected.
            conn = http.client.HTTPConnection("127.0.0.1", 18779, timeout=5)
            body = json.dumps({"request_text": "x", "include_screenshot": False})
            conn.request("POST", "/api/v1/investigations", body=body, headers={
                "Host": "127.0.0.1:18779",
                "Content-Type": "application/json",
                "Content-Length": str(len(body.encode("utf-8"))),
                "Origin": "https://evil.example",
            })
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 403)
            self.assertEqual(data["error"]["code"], "forbidden")
            conn.close()

            # Non-loopback Host header must be rejected.
            conn = http.client.HTTPConnection("127.0.0.1", 18779, timeout=5)
            conn.request("GET", "/api/v1/health", headers={"Host": "evil.example:18779"})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 403)
            self.assertEqual(data["error"]["code"], "forbidden")
            conn.close()
            for origin, status in (("http://127.0.0.1:18779", 200),
                                   ("http://localhost:18779", 403),
                                   ("http://127.0.0.1:invalid", 403)):
                conn = http.client.HTTPConnection("127.0.0.1", 18779, timeout=5)
                conn.request("GET", "/api/v1/health", headers={"Origin": origin})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, status)
                conn.close()
        finally:
            server.shutdown()
            server.server_close()


class TestOpenFileEditor(unittest.TestCase):
    """Line-aware opening: known editors win, TRACE_EDITOR overrides, and the
    OS-default fallback never claims a line jump."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Windows runners can expose an 8.3 TEMP alias. The editor receives
        # the resolved long path after project confinement checks.
        self.file = Path(self.tmp.name).resolve() / "app.py"
        self.file.write_text("x = 1\n", encoding="utf-8")
        self._env_patcher = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patcher.start()
        self.addCleanup(self._env_patcher.stop)
        os.environ.pop("TRACE_EDITOR", None)
        popener = mock.MagicMock()
        self.popen = popener
        self._popen_patcher = mock.patch(
            "trace_backend.server.subprocess.Popen", popener)
        self._popen_patcher.start()
        self.addCleanup(self._popen_patcher.stop)

    def _which(self, found: dict[str, str]):
        return lambda name: found.get(name)

    def test_known_editor_gets_path_and_line(self):
        with mock.patch("trace_backend.server.shutil.which",
                        self._which({"code": r"C:\bin\code.cmd"})):
            res = open_file_in_editor(str(self.file), 7)
        self.assertTrue(res["ok"])
        self.assertEqual(res["editor"], "VS Code")
        self.assertEqual(res["line"], 7)
        self.assertIn("line 7", res["note"])
        argv = self.popen.call_args[0][0]
        self.assertIn(r"c:\bin\code.cmd", [a.lower() for a in argv])
        self.assertIn(f"{self.file}:7", argv)

    def test_editor_without_line_support_omits_the_line(self):
        with mock.patch("trace_backend.server.shutil.which",
                        self._which({"subl": r"C:\bin\subl.exe"})):
            res = open_file_in_editor(str(self.file))
        self.assertTrue(res["ok"])
        self.assertIsNone(res["line"])
        self.assertIn("Opened in Sublime Text", res["note"])
        argv = self.popen.call_args[0][0]
        self.assertNotIn("-n", argv)  # notepad++-style flags stay out

    def test_trace_editor_template_wins_and_is_not_shell_interpreted(self):
        os.environ["TRACE_EDITOR"] = 'myeditor --goto "{path}:{line}"'
        with mock.patch("trace_backend.server.shutil.which",
                        self._which({"myeditor": r"C:\bin\myeditor.exe"})):
            res = open_file_in_editor(str(self.file), 3)
        self.assertTrue(res["ok"])
        self.assertEqual(res["editor"], "TRACE_EDITOR")
        argv = self.popen.call_args[0][0]
        self.assertEqual(argv[0].lower(), r"c:\bin\myeditor.exe")
        self.assertEqual(argv[1], "--goto")
        self.assertEqual(argv[2], f"{self.file}:3")
        # no shell involved: the whole argv is passed to Popen
        self.assertNotIn("&", " ".join(argv))

    def test_trace_editor_without_path_placeholder_appends_it(self):
        os.environ["TRACE_EDITOR"] = "myeditor"
        with mock.patch("trace_backend.server.shutil.which",
                        self._which({"myeditor": r"C:\bin\myeditor.exe"})):
            res = open_file_in_editor(str(self.file), 3)
        self.assertTrue(res["ok"])
        argv = self.popen.call_args[0][0]
        self.assertEqual(argv[-1], str(self.file))

    def test_fallback_never_claims_a_line_jump(self):
        with mock.patch("trace_backend.server.shutil.which", self._which({})), \
             mock.patch("trace_backend.server.os.startfile", create=True) as start:
            res = open_file_in_editor(str(self.file), 5)
        if os.name == "nt":
            start.assert_called_once_with(str(self.file))
        self.assertTrue(res["ok"])
        self.assertNotIn("editor", res)
        self.assertIn("OS default handler", res["note"])
        self.assertIn("TRACE_EDITOR", res["note"])
        # the default handler opened the file: on Windows via startfile
        # (never Popen), elsewhere via open/xdg-open (one Popen call).
        self.assertEqual(self.popen.call_count, 0 if os.name == "nt" else 1)

    def test_negative_line_is_dropped(self):
        with mock.patch("trace_backend.server.shutil.which",
                        self._which({"code": r"C:\bin\code.cmd"})):
            res = open_file_in_editor(str(self.file), -4)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["line"])
        argv = self.popen.call_args[0][0]
        self.assertIn(str(self.file), argv[-1])  # bare --goto {path} form


class _ProbeOllama:
    """Probe-stub engine client: records the call, replies OK or raises."""

    def __init__(self, reply: str = "OK", exc: Exception | None = None):
        self.calls: list[dict] = []
        self._reply = reply
        self._exc = exc

    def probe(self, config: TraceConfig, timeout: float | None = None):
        self.calls.append({"config": config, "timeout": timeout})
        if self._exc is not None:
            raise self._exc
        return self._reply

    def chat(self, messages, **kw):  # investigations never start here
        raise AssertionError("chat must not be called by the probe")


class _StubEngine:
    def __init__(self, ollama: _ProbeOllama):
        self.ollama = ollama


class TestConfigTestEndpoint(unittest.TestCase):
    """POST /api/v1/config/test — the settings panel's "Test connection"."""

    PORT = 18796

    def setUp(self):
        self.ollama = _ProbeOllama()
        self.config = TraceConfig(ollama_host="http://127.0.0.1:11434",
                                  ollama_model="saved-model",
                                  bind_host="127.0.0.1", bind_port=self.PORT)
        self.server = run_server(self.config, engine=_StubEngine(self.ollama),
                                 block=False)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        time.sleep(0.3)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post(self, body: bytes):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.PORT}/api/v1/config/test",
            data=body, headers={"Content-Type": "application/json"})
        return urllib.request.urlopen(req)

    def test_success_reports_latency_and_persists_nothing(self):
        with self._post(json.dumps({
                "provider": "ollama", "model": "probe-model"}).encode()) as r:
            payload = json.loads(r.read())
        self.assertTrue(payload["ok"])
        self.assertIsInstance(payload["latency_ms"], int)
        self.assertGreaterEqual(payload["latency_ms"], 0)
        # Exactly one probe, against the body's model, bounded by PROBE_TIMEOUT_S.
        self.assertEqual(len(self.ollama.calls), 1)
        call = self.ollama.calls[0]
        self.assertEqual(call["config"].ollama_model, "probe-model")
        self.assertEqual(call["config"].provider, "ollama")
        self.assertEqual(call["timeout"], PROBE_TIMEOUT_S)
        # Untouched live config: nothing was saved by the test.
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.PORT}/api/v1/config") as r:
            cfg = json.loads(r.read())
        self.assertEqual(cfg["ollama_model"], "saved-model")

    def test_failure_is_an_honest_ok_false(self):
        self.ollama._exc = OllamaConnectionError(
            "Cannot reach Ollama at http://127.0.0.1:11434: refused.",
            hint="ollama serve")
        with self._post(json.dumps({
                "provider": "ollama", "model": "probe-model"}).encode()) as r:
            payload = json.loads(r.read())
        self.assertFalse(payload["ok"])
        self.assertIn("Cannot reach Ollama", payload["error"])

    def test_body_fields_fall_back_to_the_running_config(self):
        with self._post(json.dumps({}).encode()) as r:
            payload = json.loads(r.read())
        self.assertTrue(payload["ok"])
        call = self.ollama.calls[0]
        self.assertEqual(call["config"].ollama_model, "saved-model")
        self.assertEqual(call["config"].provider, "ollama")

    def test_invalid_body_is_bad_request(self):
        for body in ('{"provider": "weird", "model": "m"}',
                     '{"provider": "ollama", "model": ""}',
                     '{"provider": "openai-compatible", "model": "m", "api_base": "ftp://x"}'):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self._post(body.encode()).read()
            self.assertEqual(cm.exception.code, 400)
            detail = json.loads(cm.exception.read().decode())
            self.assertEqual(detail["error"]["code"], "bad_request")

    def test_non_object_and_invalid_utf8_bodies_are_rejected(self):
        for body in (b"[]", b'"text"', b"null", b'{"model": "\xff"}'):
            with self.subTest(body=body), self.assertRaises(urllib.error.HTTPError) as cm:
                self._post(body).read()
            self.assertEqual(cm.exception.code, 400)
        self.assertEqual(self.ollama.calls, [])


class _ModelsOllama:
    """list_models stub: records the candidate config, replies or raises."""

    def __init__(self, models=None, exc: Exception | None = None):
        self.models = models if models is not None else ["model-a", "model-b", ""]
        self.exc = exc
        self.calls: list[dict] = []

    def list_models(self, config: TraceConfig | None = None,
                    timeout: float | None = None):
        self.calls.append({"config": config, "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        return {"ok": True, "models": self.models}

    def chat(self, messages, **kw):
        raise AssertionError("chat must not be called by model discovery")


class TestModelsEndpoint(unittest.TestCase):
    """GET/POST /api/v1/models — the settings panel's model picker."""

    PORT = 18798

    def setUp(self):
        self.ollama = _ModelsOllama()
        self.config = TraceConfig(ollama_host="http://127.0.0.1:11434",
                                  ollama_model="saved-model",
                                  bind_host="127.0.0.1", bind_port=self.PORT)
        self.server = run_server(self.config, engine=_StubEngine(self.ollama),
                                 block=False)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        time.sleep(0.3)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.PORT}{path}") as r:
            return json.loads(r.read())

    def _post(self, body: dict, path: str = "/api/v1/models") -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.PORT}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def test_get_lists_models_for_the_live_config(self):
        payload = self._get("/api/v1/models")
        self.assertTrue(payload["ok"])
        # Empty model names are dropped, never rendered as a blank option.
        self.assertEqual(payload["models"], ["model-a", "model-b"])
        self.assertEqual(payload["provider"], "ollama")
        self.assertEqual(len(self.ollama.calls), 1)
        self.assertEqual(self.ollama.calls[0]["timeout"], PROBE_TIMEOUT_S)
        self.assertEqual(self.ollama.calls[0]["config"].ollama_model,
                         "saved-model")

    def test_post_previews_an_unsaved_provider_without_persisting_it(self):
        payload = self._post({
            "provider": "openai-compatible",
            "api_base": "https://api.example.com/v1",
            "api_key": "sk-unsaved"})
        self.assertTrue(payload["ok"])
        call = self.ollama.calls[0]["config"]
        self.assertEqual(call.provider, "openai-compatible")
        self.assertEqual(call.api_base, "https://api.example.com/v1")
        self.assertEqual(call.ollama_api_key, "sk-unsaved")
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.PORT}/api/v1/config") as r:
            cfg = json.loads(r.read())
        self.assertEqual(cfg["provider"], "ollama")

    def test_failure_is_an_honest_ok_false_with_no_models(self):
        self.ollama.exc = OllamaConnectionError("refused")
        payload = self._get("/api/v1/models")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["models"], [])
        self.assertIn("refused", payload["error"])

    def test_invalid_provider_is_bad_request(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._get("/api/v1/models?provider=weird")
        self.assertEqual(cm.exception.code, 400)

    def test_provider_switch_uses_ollama_default_and_keeps_keys_at_their_endpoint(self):
        self._post({"provider": "openai-compatible", "model": "m",
                    "api_base": "https://provider.example/v1", "api_key": "saved-key"},
                   "/api/v1/config")
        self._get("/api/v1/models")
        self._post({"api_base": "https://other.example/v1"})
        self._post({"provider": "ollama"})
        live, changed, ollama = [call["config"] for call in self.ollama.calls]
        self.assertEqual(live.ollama_api_key, "saved-key")
        self.assertIsNone(changed.ollama_api_key)
        self.assertIsNone(ollama.ollama_api_key)
        self.assertIsNone(ollama.api_base)
        self.assertEqual(ollama.ollama_host, "http://127.0.0.1:11434")


class TestOpenFileEndpointConfinement(unittest.TestCase):
    PORT = 18781

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()
        (self.root / "a.py").write_text("x=1\n", encoding="utf-8")
        outside = Path(self.tmp.name) / "outside.py"
        outside.write_text("y=2\n", encoding="utf-8")
        self.outside = outside
        self.config = TraceConfig(bind_host="127.0.0.1", bind_port=self.PORT,
                                  history_dir=str(Path(self.tmp.name) / "history"))

        class StubOllama:
            def chat(self, messages, **kw):
                return "{}"

        engine = InvestigationEngine(self.config, ollama=StubOllama())  # type: ignore[arg-type]
        self.server = run_server(self.config, engine=engine, block=False)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        time.sleep(0.3)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post(self, body: dict):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.PORT}/api/v1/open-file",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        return urllib.request.urlopen(req)

    def test_confines_open_file_to_project_root(self):
        with mock.patch("trace_backend.server.shutil.which", return_value=None), \
             mock.patch("trace_backend.server.subprocess.Popen"), \
             mock.patch("trace_backend.server.os.startfile", create=True):
            with self._post({"path": "a.py",
                             "project_dir": str(self.root)}) as r:
                self.assertEqual(r.status, 200)
                payload = json.loads(r.read())
                self.assertTrue(payload.get("ok"))

        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._post({"path": str(self.outside),
                        "project_dir": str(self.root)}).read()
        self.assertEqual(cm.exception.code, 403)
        detail = json.loads(cm.exception.read().decode())
        self.assertIn("outside", detail.get("error", "").lower())

    def test_prior_report_uses_the_recorded_project_root(self):
        history = HistoryJournal(self.config.history_dir)
        history.record("inv-saved", {"report": {"project_root": str(self.root)}})
        with mock.patch("trace_backend.server.shutil.which", return_value=None), \
             mock.patch("trace_backend.server.subprocess.Popen"), \
             mock.patch("trace_backend.server.os.startfile", create=True):
            with self._post({"path": "a.py", "investigation_id": "inv-saved"}) as r:
                self.assertEqual(Path(json.loads(r.read())["path"]), self.root.resolve() / "a.py")

    def test_requires_project_context(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._post({"path": str(self.root / "a.py")}).read()
        self.assertEqual(cm.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
