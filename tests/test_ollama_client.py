"""Tests: Ollama client error mapping (no network; mocked urlopen)."""

import io
import json
import socket
import threading
import unittest
import urllib.error
from unittest import mock

from trace_backend.config import TraceConfig
from trace_backend.ollama_client import (
    OllamaAuthError,
    OllamaCancelledError,
    OllamaClient,
    OllamaConnectionError,
    OllamaError,
    OllamaModelNotFoundError,
    OllamaResponseTooLargeError,
    OllamaTimeoutError,
)


def _cfg():
    return TraceConfig(ollama_host="http://127.0.0.1:11434",
                       ollama_model="gemma4:31b-cloud")


class FakeResp:
    def __init__(self, payload: bytes):
        self._buf = io.BytesIO(payload)

    def read(self, *a):
        return self._buf.read(*a) if a else self._buf.read()

    def readline(self, size=-1):
        return self._buf.readline(size)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestOllamaClient(unittest.TestCase):
    def test_connection_refused_gives_actionable_error(self):
        client = OllamaClient(_cfg())
        with mock.patch("urllib.request.urlopen",
                         side_effect=ConnectionRefusedError("refused")):
            with self.assertRaises(OllamaConnectionError) as cm:
                client.check_connection()
            self.assertIn("ollama serve", cm.exception.hint)
            self.assertIn("gemma4:31b-cloud", str(cm.exception))

    def test_model_not_found_hint(self):
        client = OllamaClient(_cfg())
        err = urllib.error.HTTPError("http://x/api/chat", 404, "Not Found", {},
                                     io.BytesIO(b'{"error": "model gemma4:31b-cloud not found"}'))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(OllamaModelNotFoundError) as cm:
                client.generate("hi")
            self.assertIn("ollama pull", cm.exception.hint)

    def test_auth_error(self):
        client = OllamaClient(_cfg())
        err = urllib.error.HTTPError("http://x/api/tags", 401, "Unauthorized", {},
                                     io.BytesIO(b"unauthorized"))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(OllamaAuthError):
                client.check_connection()

    def test_timeout_error(self):
        client = OllamaClient(_cfg())
        with mock.patch("urllib.request.urlopen",
                         side_effect=socket.timeout("timed out")):
            with self.assertRaises((OllamaTimeoutError, OllamaConnectionError)):
                client.generate("hi", timeout=0.01)

    def test_malformed_json_raises(self):
        client = OllamaClient(_cfg())
        with mock.patch("urllib.request.urlopen",
                         return_value=FakeResp(b"this is not json")):
            with self.assertRaises(OllamaError):
                client.generate("hi")

    def test_nonstream_chat_parses_content(self):
        client = OllamaClient(_cfg())
        payload = json.dumps({"message": {"content": "hello"}}).encode()
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(payload)):
            self.assertEqual(client.generate("hi"), "hello")

    def test_streaming_concatenates_and_supports_cancel(self):
        client = OllamaClient(_cfg())
        ndjson = (b'{"message": {"content": "hel"}, "done": false}\n'
                  b'{"message": {"content": "lo"}, "done": true}\n')
        seen: list[str] = []
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(ndjson)):
            out = client.generate("hi", stream=True, on_token=seen.append)
        self.assertEqual(out, "hello")
        self.assertEqual(seen, ["hel", "lo"])

    def test_streaming_cancel_raises(self):
        client = OllamaClient(_cfg())
        ndjson = b'{"message": {"content": "x"}, "done": false}\n' * 50
        cancel = threading.Event()
        cancel.set()
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(ndjson)):
            with self.assertRaises(OllamaCancelledError):
                client.generate("hi", stream=True, cancel_event=cancel)

    def test_stream_disconnect_is_an_ollama_error(self):
        """A socket reset mid-stream (after connect) must surface as a
        mapped OllamaError, not a raw ConnectionResetError — callers turn the
        mapped error into an honest low-confidence report."""
        client = OllamaClient(_cfg())

        class DroppingResp(FakeResp):
            def readline(self, size=-1):
                raise ConnectionResetError("reset by peer")

        with mock.patch("urllib.request.urlopen", return_value=DroppingResp(b"")):
            with self.assertRaises(OllamaConnectionError):
                client.generate("hi", stream=True)

    def test_nonstream_read_disconnect_is_an_ollama_error(self):
        client = OllamaClient(_cfg())

        class DroppingResp(FakeResp):
            def read(self, *a):
                raise ConnectionResetError("reset by peer")

        with mock.patch("urllib.request.urlopen",
                        return_value=DroppingResp(b'{"message": {"content": ""}}')):
            with self.assertRaises(OllamaConnectionError):
                client.generate("hi")

    def test_stream_incomplete_read_is_an_ollama_error(self):
        """http.client.IncompleteRead (chunked response dropped) is not an
        OSError subclass — it must still map, not escape."""
        import http.client as _hc
        client = OllamaClient(_cfg())

        class DroppingResp(FakeResp):
            def readline(self, size=-1):
                raise _hc.IncompleteRead(b"partial")

        with mock.patch("urllib.request.urlopen", return_value=DroppingResp(b"")):
            with self.assertRaises(OllamaError):
                client.generate("hi", stream=True)

    def test_empty_nonstream_reply_raises(self):
        client = OllamaClient(_cfg())
        for payload in (b'{"message": {"content": ""}}',
                        b'{"message": {"content": "   "}}'):
            with self.subTest(payload=payload):
                with mock.patch("urllib.request.urlopen",
                                return_value=FakeResp(payload)):
                    with self.assertRaises(OllamaError) as cm:
                        client.generate("hi")
                self.assertIn("empty", str(cm.exception).lower())

    def test_incomplete_and_empty_streams_raise(self):
        client = OllamaClient(_cfg())
        cases = [
            (b'{"message": {"content": "partial"}, "done": false}\n',
             "truncated"),
            (b'{"message": {"content": ""}, "done": true}\n', "empty"),
            (b'not-json\n', "malformed"),
            (b'{"error": "boom"}\n', "boom"),
        ]
        for payload, expected in cases:
            with self.subTest(expected=expected):
                with mock.patch("urllib.request.urlopen",
                                return_value=FakeResp(payload)):
                    with self.assertRaises(OllamaError) as cm:
                        client.generate("hi", stream=True)
                self.assertIn(expected, str(cm.exception).lower())

    def test_transient_http_failure_is_retried(self):
        cfg = TraceConfig(ollama_host="http://127.0.0.1:11434",
                          ollama_model="gemma4:31b-cloud",
                          provider_max_retries=1,
                          provider_retry_backoff_s=0.0)
        client = OllamaClient(cfg)
        err = urllib.error.HTTPError(
            "http://x/api/chat", 503, "Unavailable", {},
            io.BytesIO(b"temporarily unavailable"))
        payload = b'{"message": {"content": "hello"}}'
        with mock.patch("urllib.request.urlopen",
                        side_effect=[err, FakeResp(payload)]) as m:
            self.assertEqual(client.generate("hi"), "hello")
        self.assertEqual(m.call_count, 2)

    def test_auth_error_is_not_retried(self):
        cfg = TraceConfig(ollama_host="http://127.0.0.1:11434",
                          ollama_model="gemma4:31b-cloud",
                          provider_max_retries=2,
                          provider_retry_backoff_s=0.0)
        client = OllamaClient(cfg)
        err = urllib.error.HTTPError(
            "http://x/api/chat", 401, "Unauthorized", {},
            io.BytesIO(b"bad key"))
        with mock.patch("urllib.request.urlopen", side_effect=err) as m:
            with self.assertRaises(OllamaAuthError):
                client.generate("hi")
        self.assertEqual(m.call_count, 1)


class TestOpenAICompatibleStreaming(unittest.TestCase):
    def _client(self):
        return OllamaClient(TraceConfig(
            provider="openai-compatible",
            api_base="http://127.0.0.1:9999/v1",
            ollama_model="gpt-test",
            ollama_api_key="k",
        ))

    def test_streaming_concatenates_and_emits_tokens(self):
        stream = (b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
                  b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
                  b'data: [DONE]\n\n')
        seen: list[str] = []
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(stream)):
            out = self._client().chat(
                [{"role": "user", "content": "hi"}], stream=True, on_token=seen.append)
        self.assertEqual(out, "hello")
        self.assertEqual(seen, ["hel", "lo"])

    def test_nonstream_path_unchanged(self):
        payload = json.dumps(
            {"choices": [{"message": {"content": "ok"}}]}).encode()
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(payload)) as m:
            out = self._client().chat([{"role": "user", "content": "hi"}])
        self.assertEqual(out, "ok")
        sent = json.loads(m.call_args[0][0].data.decode("utf-8"))
        self.assertFalse(sent["stream"])

    def test_streaming_cancel_raises(self):
        stream = b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n' * 50
        cancel = threading.Event()
        cancel.set()
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(stream)):
            with self.assertRaises(OllamaCancelledError):
                self._client().chat([{"role": "user", "content": "hi"}],
                                    stream=True, cancel_event=cancel)

    def test_streaming_http_error_maps(self):
        err = urllib.error.HTTPError("http://x/chat/completions", 401, "Unauthorized",
                                     {}, io.BytesIO(b"bad key"))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(OllamaAuthError):
                self._client().chat([{"role": "user", "content": "hi"}], stream=True)

    def test_streaming_disconnect_maps(self):
        class Dropping(FakeResp):
            def readline(self, size=-1):
                raise ConnectionResetError("reset")
        with mock.patch("urllib.request.urlopen", return_value=Dropping(b"")):
            with self.assertRaises(OllamaConnectionError):
                self._client().chat([{"role": "user", "content": "hi"}], stream=True)

    def test_incomplete_empty_and_malformed_streams_raise(self):
        client = self._client()
        cases = [
            (b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n',
             "before completion"),
            (b'data: [DONE]\n\n', "empty"),
            (b'data: not-json\n\n', "malformed"),
            (b'data: {"error":{"message":"nope"}}\n\n', "nope"),
        ]
        for payload, expected in cases:
            with self.subTest(expected=expected):
                with mock.patch("urllib.request.urlopen",
                                return_value=FakeResp(payload)):
                    with self.assertRaises(OllamaError) as cm:
                        client.chat([{"role": "user", "content": "hi"}],
                                    stream=True)
                self.assertIn(expected, str(cm.exception).lower())

    def test_stream_with_finish_reason_without_done_marker_is_complete(self):
        stream = (b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
                  b'data: {"choices":[{"delta":{"content":"lo"},'
                  b'"finish_reason":"stop"}]}\n\n')
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(stream)):
            out = self._client().chat([{"role": "user", "content": "hi"}],
                                      stream=True)
        self.assertEqual(out, "hello")


class TestResponseLimits(unittest.TestCase):
    def test_chat_reads_are_bounded_for_both_providers(self):
        for client in (OllamaClient(_cfg()), TestOpenAICompatibleStreaming()._client()):
            with mock.patch.object(client, "_max_response_chars", return_value=32):
                for stream in (False, True):
                    with self.subTest(provider=client.config.provider, stream=stream):
                        response = FakeResp(b" " * 1024)
                        with mock.patch("urllib.request.urlopen", return_value=response):
                            with self.assertRaises(OllamaResponseTooLargeError):
                                client.generate("hi", stream=stream)
                        self.assertEqual(response._buf.tell(), 513)

    def test_stream_limit_counts_all_wire_bytes(self):
        client = TestOpenAICompatibleStreaming()._client()
        response = FakeResp(b": ping\n\n" * 100)
        with mock.patch.object(client, "_max_response_chars", return_value=32), \
             mock.patch("urllib.request.urlopen", return_value=response):
            with self.assertRaises(OllamaResponseTooLargeError):
                client.generate("hi", stream=True)


class TestProbe(unittest.TestCase):
    """probe(): the connection-test round-trip behind POST /config/test."""

    def test_probe_targets_the_override_config_and_stays_read_only(self):
        live = OllamaClient(_cfg())
        candidate = TraceConfig(ollama_host="http://127.0.0.1:11434",
                                provider="openai-compatible",
                                api_base="http://127.0.0.1:9999/v1",
                                ollama_model="probe-model")
        seen: list = []

        def cap(req, *a, **kw):
            seen.append(req)
            return FakeResp(json.dumps(
                {"choices": [{"message": {"content": "OK"}}]}).encode())

        with mock.patch("urllib.request.urlopen", side_effect=cap):
            out = live.probe(candidate)
        self.assertEqual(out, "OK")
        # The probe hit the CANDIDATE endpoint with the candidate model.
        url, = (r.full_url for r in seen)
        self.assertTrue(url.startswith("http://127.0.0.1:9999/v1/chat/completions"))
        body = json.loads(seen[0].data.decode("utf-8"))
        self.assertEqual(body["model"], "probe-model")
        self.assertEqual(body["messages"][-1]["content"], "Say OK")
        # The live client was never mutated.
        self.assertEqual(live.config.api_base, None)
        self.assertEqual(live.config.provider, "ollama")

    def test_probe_defaults_to_the_live_config(self):
        client = OllamaClient(_cfg())
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp(b'{"message": {"content": "OK"}}')) as m:
            out = client.probe()
        self.assertEqual(out, "OK")
        self.assertIn("/api/chat", m.call_args[0][0].full_url)

    def test_probe_failure_raises_the_mapped_error(self):
        client = OllamaClient(_cfg())
        with mock.patch("urllib.request.urlopen",
                        side_effect=ConnectionRefusedError("refused")):
            with self.assertRaises(OllamaConnectionError):
                client.probe()


if __name__ == "__main__":
    unittest.main()
