"""Dedicated Ollama client. No screenshot/UI/file-scanning logic lives here."""

from __future__ import annotations

import copy
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .config import TraceConfig


# --- Errors -----------------------------------------------------------------

class OllamaError(Exception):
    """Base error with a user-facing message and a remediation hint."""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


class OllamaConnectionError(OllamaError):
    pass


class OllamaTimeoutError(OllamaError):
    pass


class OllamaModelNotFoundError(OllamaError):
    pass


class OllamaAuthError(OllamaError):
    pass


class OllamaCancelledError(OllamaError):
    pass


class OllamaResponseTooLargeError(OllamaError):
    pass


_RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}


# --- Client -----------------------------------------------------------------

@dataclass
class OllamaMessage:
    role: str  # system | user | assistant
    content: str
    images: list[str] | None = None  # base64 data URLs or raw base64


class OllamaClient:
    """Thin, testable wrapper over the Ollama REST API.

    Uses only the stdlib (urllib) so the backend has zero mandatory
    third-party dependencies. Streaming is supported via chunked reads
    of the ``/api/chat`` NDJSON stream.
    """

    def __init__(self, config: TraceConfig | None = None,
                 opener: object | None = None):
        self.config = config or TraceConfig.from_env()
        # ``opener`` is an injectable request function for tests:
        #   opener(url, payload, headers, timeout) -> response-like
        self._opener = opener

    def _max_response_chars(self) -> int:
        return max(200_000, int(getattr(self.config, "max_context_chars", 24_000)) * 4)

    def _ensure_response_size(self, total: int) -> None:
        if total > self._max_response_chars():
            self._response_too_large()

    @staticmethod
    def _response_too_large() -> None:
        raise OllamaResponseTooLargeError(
            "Provider response exceeded the maximum allowed size.",
            hint="Try a narrower request or a model that returns a shorter answer.",
        )

    def _response_byte_limit(self) -> int:
        # JSON can encode a single character as a 12-byte surrogate pair.
        # Allow room for framing while bounding bytes before decoding them.
        return 16 * self._max_response_chars()

    def _read_response(self, response) -> bytes:
        limit = self._response_byte_limit()
        raw = response.read(limit + 1)
        if len(raw) > limit:
            self._response_too_large()
        return raw

    def _response_lines(self, response, cancel_event, timeout: float):
        remaining = self._response_byte_limit()
        deadline = time.monotonic() + timeout
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise OllamaCancelledError("Provider request cancelled by user.")
            if time.monotonic() > deadline:
                raise OllamaTimeoutError(f"Provider streaming timed out after {timeout}s.")
            line = response.readline(remaining + 1)
            if not line:
                return
            remaining -= len(line)
            if remaining < 0:
                self._response_too_large()
            yield line

    def _retry_count(self) -> int:
        try:
            return max(0, min(5, int(getattr(
                self.config, "provider_max_retries", 2))))
        except (TypeError, ValueError):
            return 2

    def _retry_delay(self, attempt: int) -> float:
        try:
            base = float(getattr(
                self.config, "provider_retry_backoff_s", 0.2))
        except (TypeError, ValueError):
            base = 0.2
        base = max(0.0, min(10.0, base))
        return min(10.0, base * (2 ** attempt))

    @staticmethod
    def _check_cancel(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise OllamaCancelledError("Provider request cancelled by user.")

    def _sleep_before_retry(self, attempt: int,
                            cancel_event: threading.Event | None) -> None:
        deadline = time.monotonic() + self._retry_delay(attempt)
        while True:
            self._check_cancel(cancel_event)
            left = deadline - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    def _open_with_retry(self, req, timeout: float,
                         cancel_event: threading.Event | None):
        """Open a request, retrying only bounded transient transport/5xx errors."""
        attempts = self._retry_count() + 1
        for attempt in range(attempts):
            self._check_cancel(cancel_event)
            try:
                return urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as exc:
                if exc.code in _RETRYABLE_HTTP and attempt + 1 < attempts:
                    try:
                        exc.close()
                    except Exception:
                        pass
                    self._sleep_before_retry(attempt, cancel_event)
                    continue
                raise
            except (socket.timeout, TimeoutError):
                raise
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                    raise
                if attempt + 1 < attempts:
                    self._sleep_before_retry(attempt, cancel_event)
                    continue
                raise
            except (ConnectionError, http.client.HTTPException, OSError):
                if attempt + 1 < attempts:
                    self._sleep_before_retry(attempt, cancel_event)
                    continue
                raise

    # -- helpers ------------------------------------------------------------
    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.config.ollama_api_key:
            headers["Authorization"] = f"Bearer {self.config.ollama_api_key}"
        return headers

    def _url(self, path: str) -> str:
        base = self.config.api_base or self.config.ollama_host
        return f"{base.rstrip('/')}{path}"

    def _friendly_connection_error(self, exc: Exception) -> OllamaConnectionError:
        return OllamaConnectionError(
            f"Cannot reach the provider at {self._url('')}: {exc}. "
            f"Model {self.config.ollama_model!r} is unavailable.",
            hint=(
                "Start Ollama (`ollama serve`), ensure the host is reachable, "
                f"then run `ollama pull {self.config.ollama_model}`. "
                "If a remote/cloud endpoint is required, set OLLAMA_HOST and "
                "OLLAMA_API_KEY accordingly."
            ),
        )

    # -- public API ---------------------------------------------------------
    def check_connection(self, timeout: float | None = None) -> dict:
        """Return ``{"ok": True, "models": [...]}`` or raise OllamaError."""
        if self.config.provider == "openai-compatible":
            return self._check_openai_connection(timeout)
        timeout = timeout if timeout is not None else self.config.list_models_timeout_s
        url = self._url("/api/tags")
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(self._read_response(resp).decode("utf-8", "replace"))
                return {"ok": True, "models": [m.get("name") for m in data.get("models", [])]}
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise OllamaAuthError(
                    "Ollama rejected the request (401/403). Authentication or "
                    "network access may be required for this endpoint.",
                    hint="Check OLLAMA_HOST and set OLLAMA_API_KEY if your "
                         "Ollama endpoint needs a key.",
                ) from e
            raise OllamaError(f"Ollama returned HTTP {e.code}: {e.reason}") from e
        except (urllib.error.URLError, ConnectionError, socket.timeout,
                TimeoutError, OSError) as e:
            raise self._friendly_connection_error(e) from e

    def chat(self,
             messages: list[dict],
             *,
             stream: bool = False,
             on_token: object = None,
             cancel_event: threading.Event | None = None,
             timeout: float | None = None,
             options: dict | None = None) -> str:
        """Call the configured provider's chat endpoint. Returns the full
        assistant text.

        ``messages``: list of ``{"role": ..., "content": ..., "images"?: [...]}``.
        When ``stream`` is True, ``on_token`` (callable) receives deltas.
        Raises OllamaCancelledError if ``cancel_event`` is set.
        """
        timeout = timeout if timeout is not None else self.config.read_timeout_s
        if self.config.provider == "openai-compatible":
            return self._openai_chat(messages, timeout=timeout, stream=stream,
                                     on_token=on_token,
                                     cancel_event=cancel_event)
        payload = {
            "model": self.config.ollama_model,
            "messages": messages,
            "stream": stream,
        }
        if options:
            payload["options"] = options
        return self._post("/api/chat", payload, timeout=timeout,
                          stream=stream, on_token=on_token,
                          cancel_event=cancel_event)

    def _openai_base(self) -> str:
        return (self.config.api_base or self.config.ollama_host).rstrip("/")

    def _openai_headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.config.ollama_api_key:
            headers["Authorization"] = f"Bearer {self.config.ollama_api_key}"
        return headers

    def _check_openai_connection(self, timeout: float | None) -> dict:
        req = urllib.request.Request(self._openai_base() + "/models",
                                     headers=self._openai_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.config.list_models_timeout_s) as resp:
                data = json.loads(self._read_response(resp).decode("utf-8", "replace"))
                models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]
                return {"ok": True, "models": models}
        except OllamaError:
            raise
        except Exception as exc:
            raise self._friendly_connection_error(exc) from exc

    def _openai_chat(self, messages: list[dict], *, timeout: float,
                      stream: bool = False, on_token: object = None,
                      cancel_event: threading.Event | None = None) -> str:
        payload = {"model": self.config.ollama_model, "messages": messages,
                   "stream": bool(stream)}
        req = urllib.request.Request(self._openai_base() + "/chat/completions",
                                     data=json.dumps(payload).encode("utf-8"),
                                     headers=self._openai_headers(), method="POST")
        try:
            resp_cm = self._open_with_retry(req, timeout, cancel_event)
        except OllamaError:
            raise
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(500).decode("utf-8", "replace")
            except Exception:
                pass
            if exc.code in (401, 403):
                raise OllamaAuthError("The provider rejected this API key.",
                                      hint="Check the key and provider endpoint.") from exc
            raise OllamaError(
                f"Provider request failed (HTTP {exc.code}): {detail}") from exc
        except (socket.timeout, TimeoutError) as exc:
            raise OllamaTimeoutError(
                f"Provider request timed out after {timeout}s.",
                hint="The provider may be slow; retry, or raise "
                     "TRACE_READ_TIMEOUT_S.",
            ) from exc
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            raise self._friendly_connection_error(exc) from exc

        try:
            if not stream:
                raw = self._read_response(resp_cm)
                data = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(data, dict) and data.get("error"):
                    raise OllamaError(
                        f"Provider error: {str(data['error'])[:500]}")
                choices = data.get("choices", []) if isinstance(data, dict) else []
                content = None
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message", {})
                    if isinstance(msg, dict):
                        content = msg.get("content")
                if content is None or not str(content).strip():
                    raise OllamaError(
                        "Provider returned no assistant message.",
                        hint="Retry; the provider may have returned an empty "
                             "reply or still be loading the model.")
                content = str(content)
                self._ensure_response_size(len(content))
                return content
            return self._read_openai_stream(resp_cm, on_token, cancel_event,
                                            timeout)
        except OllamaError:
            raise
        except (socket.timeout, TimeoutError) as exc:
            raise OllamaTimeoutError(
                f"Provider response timed out after {timeout}s.",
                hint="The provider may be slow; retry, or raise "
                     "TRACE_READ_TIMEOUT_S.",
            ) from exc
        except (http.client.HTTPException, urllib.error.URLError,
                ConnectionError, OSError, json.JSONDecodeError) as exc:
            # A stream reset or malformed frame after connect must surface as a
            # mapped error so callers degrade honestly instead of crashing.
            raise self._friendly_connection_error(exc) from exc
        finally:
            try:
                if hasattr(resp_cm, "close"):
                    resp_cm.close()
            except Exception:
                pass

    def _read_openai_stream(self, resp, on_token, cancel_event,
                            timeout: float) -> str:
        parts: list[str] = []
        total = 0
        saw_done = False
        saw_finish = False
        for line in self._response_lines(resp, cancel_event, timeout):
            raw = (line.decode("utf-8", "replace")
                   if isinstance(line, bytes) else line).strip()
            if not raw or raw.startswith(":"):
                continue  # SSE comment / keepalive
            if not raw.startswith("data:"):
                continue
            data = raw[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                saw_done = True
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError as exc:
                raise OllamaError(
                    "Provider stream returned a malformed frame.",
                    hint="Retry the request; check the provider endpoint.") from exc
            if not isinstance(chunk, dict):
                raise OllamaError(
                    "Provider stream returned an unexpected frame.",
                    hint="Retry the request; check the provider endpoint.")
            if chunk.get("error"):
                raise OllamaError(
                    f"Provider stream error: {str(chunk['error'])[:500]}",
                    hint="Check the provider configuration and retry.")
            choices = chunk.get("choices") or []
            delta = ""
            if choices and isinstance(choices[0], dict):
                if choices[0].get("finish_reason"):
                    saw_finish = True
                msg = choices[0].get("delta") or choices[0].get("message") or {}
                if isinstance(msg, dict):
                    delta = msg.get("content") or ""
            if isinstance(delta, str) and delta:
                total += len(delta)
                self._ensure_response_size(total)
                parts.append(delta)
                if callable(on_token):
                    try:
                        on_token(delta)
                    except Exception:
                        pass
        if not (saw_done or saw_finish):
            raise OllamaError(
                "Provider stream ended before completion; the reply may be truncated.",
                hint="Retry the request; check the provider connection.")
        text = "".join(parts)
        if not text.strip():
            raise OllamaError(
                "Provider returned an empty assistant message.",
                hint="Retry; the provider may still be loading the model.")
        return text

    def generate(self, prompt: str, *, system: str | None = None,
                 images: list[str] | None = None,
                 stream: bool = False, on_token: object = None,
                 cancel_event: threading.Event | None = None,
                 timeout: float | None = None) -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        user_msg: dict = {"role": "user", "content": prompt}
        if images:
            user_msg["images"] = images
        messages.append(user_msg)
        return self.chat(messages, stream=stream, on_token=on_token,
                         cancel_event=cancel_event, timeout=timeout)

    # -- connection test ----------------------------------------------------
    def list_models(self, config: TraceConfig | None = None,
                    *, timeout: float | None = None) -> dict:
        """List provider models without mutating the live client.

        Mirrors :meth:`probe`: an unsaved candidate ``config`` is honoured for
        this call only, so the settings panel can preview models for a provider
        before saving it. Returns ``{"ok": True, "models": [...]}`` and raises
        an :class:`OllamaError` family member on failure.
        """
        tester = copy.copy(self)
        tester.config = config or self.config
        return tester.check_connection(timeout=timeout)

    def probe(self, config: TraceConfig | None = None,
              *, timeout: float | None = None) -> str:
        """One minimal ``Say OK`` round-trip for a connection test.

        ``config`` (the provider/model/host/api-base/key under test) is
        honoured for this call only: the client is copied, never mutated, so
        a probe can run against unsaved settings while a real investigation
        keeps using the live ones. Returns the model's reply; raises an
        OllamaError family member on any failure.
        """
        tester = copy.copy(self)
        tester.config = config or self.config
        return tester.chat([{"role": "user", "content": "Say OK"}],
                           timeout=timeout if timeout is not None
                           else self.config.read_timeout_s)

    # -- transport ----------------------------------------------------------
    def _post(self, path: str, payload: dict, *, timeout: float,
              stream: bool, on_token: object,
              cancel_event: threading.Event | None) -> str:
        body = json.dumps(payload).encode("utf-8")
        url = self._url(path)
        req = urllib.request.Request(url, data=body,
                                     headers=self._headers(), method="POST")
        try:
            resp_cm = self._open_with_retry(req, timeout, cancel_event)
        except OllamaError:
            raise
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read(4096).decode("utf-8", "replace")
            except Exception:
                pass
            if e.code == 404 and "model" in err_body.lower():
                raise OllamaModelNotFoundError(
                    f"Model {self.config.ollama_model!r} not found on "
                    f"{self._url('')}.",
                    hint=f"Run `ollama pull {self.config.ollama_model}` or set "
                         "TRACE_MODEL to an installed model.",
                ) from e
            if e.code in (401, 403):
                raise OllamaAuthError(
                    "Ollama requires authentication for this endpoint.",
                    hint="Set OLLAMA_API_KEY (env) or use a permitted host.",
                ) from e
            raise OllamaError(
                f"Ollama request failed (HTTP {e.code}): {err_body[:500]}") from e
        except (socket.timeout, TimeoutError) as e:
            raise OllamaTimeoutError(
                f"Ollama request timed out after {timeout}s.",
                hint="The model may be loading; retry, or raise "
                     "TRACE_READ_TIMEOUT_S.",
            ) from e
        except (urllib.error.URLError, ConnectionError, OSError) as e:
            raise self._friendly_connection_error(e) from e

        try:
            if not stream:
                return self._parse_nonstream(self._read_response(resp_cm))
            return self._read_stream(resp_cm, on_token, cancel_event, timeout)
        except OllamaError:
            raise
        except (socket.timeout, TimeoutError) as e:
            raise OllamaTimeoutError(
                f"Ollama response timed out after {timeout}s.",
                hint="The model may be slow; retry, or raise TRACE_READ_TIMEOUT_S.",
            ) from e
        except (http.client.HTTPException, urllib.error.URLError,
                ConnectionError, OSError) as e:
            # The connection died mid-response (stream reset, dropped socket):
            # surface it as an OllamaError so callers produce an honest
            # low-confidence report instead of an internal error.
            raise self._friendly_connection_error(e) from e
        finally:
            try:
                if hasattr(resp_cm, "close"):
                    resp_cm.close()
            except Exception:
                pass

    def _parse_nonstream(self, raw: bytes) -> str:
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as e:
            raise OllamaError(
                f"Ollama returned malformed JSON ({len(raw)} bytes).",
                hint="Retry the request; check the Ollama server version.",
            ) from e
        if isinstance(data, dict):
            if data.get("error"):
                raise OllamaError(
                    f"Ollama error: {str(data['error'])[:500]}")
            msg = data.get("message", {})
            if isinstance(msg, dict) and "content" in msg:
                content = str(msg.get("content") or "")
                if not content.strip():
                    raise OllamaError(
                        "Ollama returned an empty assistant response.",
                        hint="Retry; the model may still be loading or the "
                             "prompt produced no output.")
                self._ensure_response_size(len(content))
                return content
            if "response" in data:  # /api/generate shape
                content = str(data.get("response") or "")
                if not content.strip():
                    raise OllamaError(
                        "Ollama returned an empty assistant response.",
                        hint="Retry; the model may still be loading.")
                self._ensure_response_size(len(content))
                return content
        raise OllamaError(f"Unexpected Ollama response shape: {str(raw)[:300]}")

    def _read_stream(self, resp, on_token, cancel_event,
                     timeout: float) -> str:
        parts: list[str] = []
        total = 0
        saw_done = False
        for line in self._response_lines(resp, cancel_event, timeout):
            line = line.strip()
            if not line:
                continue
            try:
                chunk = json.loads(line.decode("utf-8", "replace")
                                   if isinstance(line, bytes) else line)
            except json.JSONDecodeError as exc:
                raise OllamaError(
                    "Ollama stream returned a malformed frame.",
                    hint="Retry the request; check the Ollama server.") from exc
            if not isinstance(chunk, dict):
                raise OllamaError(
                    "Ollama stream returned an unexpected frame.",
                    hint="Retry the request; check the Ollama server.")
            if chunk.get("error"):
                raise OllamaError(
                    f"Ollama stream error: {str(chunk['error'])[:500]}",
                    hint="Check the Ollama server and retry.")
            msg = chunk.get("message", {})
            delta = msg.get("content", "") if isinstance(msg, dict) else ""
            if isinstance(delta, str) and delta:
                total += len(delta)
                self._ensure_response_size(total)
                parts.append(delta)
                if callable(on_token):
                    try:
                        on_token(delta)
                    except Exception:
                        pass
            if chunk.get("done"):
                saw_done = True
                break
        if not saw_done:
            raise OllamaError(
                "Ollama stream ended before completion; the reply may be truncated.",
                hint="Retry the request; check the Ollama server connection.")
        text = "".join(parts)
        if not text.strip():
            raise OllamaError(
                "Ollama returned an empty assistant response.",
                hint="Retry; the model may still be loading.")
        return text
