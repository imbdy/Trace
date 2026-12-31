"""Loopback-only HTTP backend for the Trace frontend.

Endpoints (see docs/API_CONTRACT.md):
  GET  /api/v1/health
  GET  /api/v1/config                      (redacted)
  POST /api/v1/config/test                 probe the model connection
  POST /api/v1/investigations               start → {investigation_id}
  GET  /api/v1/investigations               history list, newest-first
  GET  /api/v1/investigations/{id}          status / result (journal fallback)
  GET  /api/v1/investigations/{id}/events   SSE progress stream
  POST /api/v1/investigations/{id}/cancel   cancel a running investigation
  POST /api/v1/investigations/{id}/follow-up  ask a follow-up question
  POST /api/v1/investigations/{id}/apply-fix  apply the verified fix diff
  DELETE /api/v1/investigations/{id}        delete one finished investigation
  DELETE /api/v1/investigations             clear stored history
  GET  /api/v1/models                       list models for the live provider
  POST /api/v1/models                       list models for a candidate config
  POST /api/v1/open-file                    {path, investigation_id | project_dir, line?}

Binds to 127.0.0.1 only. Never expose to the network.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import dataclasses
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .chat import ChatModelError, chat_reply
from .config import TraceConfig, TraceConfigError
from .history import HistoryJournal, default_history_dir
from .investigation_engine import InvestigationCancelled, InvestigationEngine
from .schemas import (
    STAGES,
    InvestigationRequest,
    InvestigationStatus,
    ProgressEvent,
    error_envelope,
    new_investigation_id,
)


# Subscriber fairness / memory caps. A subscriber queue holds at most 200
# events (~a few KB each); slower consumers drop progress ticks, but a
# TERMINAL event is always delivered (see _offer) so nobody waits forever.
TERMINAL_STATUSES = ("done", "error", "cancelled")
_SUBSCRIBER_QUEUE_MAX = 200
# Connection-test probe: one "Say OK" round-trip must never hang the settings
# panel. A provider slower than this fails the test honestly.
PROBE_TIMEOUT_S = 20.0
# Finished investigations kept in memory; older ones live in the history
# journal (when enabled) and are recallable from there.
_MAX_FINISHED_JOBS = 100
_MAX_REQUEST_BYTES = 1024 * 1024


def _strict_bool(value) -> bool | None:
    """Parse a boolean-like JSON value, or None when it is not boolean-like."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    return None


def _dry_run_flag(data: dict, *, default: bool) -> bool | None:
    """Resolve the ``dry_run`` request flag without truthiness coercion.

    ``bool("false")`` is True and ``bool(None)`` is False, so plain truthiness
    can silently invert a preview into a destructive operation (or back).
    Missing field keeps the documented default; malformed values return None so
    the route can reject them instead of guessing.
    """
    if "dry_run" not in data:
        return default
    return _strict_bool(data.get("dry_run"))


class _Job:
    def __init__(self, inv_id: str, request: InvestigationRequest,
                 prior_report: dict | None = None):
        self.id = inv_id
        self.request = request
        # A follow-up job answers a question about an earlier investigation;
        # the engine reuses that report as context instead of re-collecting
        # evidence from scratch.
        self.prior_report = prior_report
        self.status = "running"
        self.stage = "receive"
        self.progress = 0.0
        self.events: list[ProgressEvent] = []
        self.subscribers: list[queue.Queue] = []
        self.report: dict | None = None
        self.error: dict | None = None
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None

    @property
    def is_follow_up(self) -> bool:
        return bool(self.request.follow_up_of) and self.prior_report is not None


class InvestigationStore:
    def __init__(self, engine: InvestigationEngine,
                 config: TraceConfig | None = None):
        self.engine = engine
        self.jobs: dict[str, _Job] = {}
        self.edit_lock = threading.Lock()
        self.lock = threading.Lock()
        # History is a convenience, never a dependency: when it is disabled or
        # unavailable, every method below still behaves (recall → 404).
        self.history: HistoryJournal | None = None
        if config is not None and config.history_enabled:
            try:
                self.history = HistoryJournal(
                    config.history_dir or default_history_dir(),
                    max_entries=config.history_max_entries)
            except Exception:
                self.history = None

    def start(self, request: InvestigationRequest,
              prior_report: dict | None = None) -> _Job:
        inv_id = new_investigation_id()
        job = _Job(inv_id, request, prior_report)
        with self.lock:
            self.jobs[inv_id] = job
            self._evict_finished_locked()
        t = threading.Thread(target=self._run, args=(job,), daemon=True,
                             name=f"trace-{inv_id}")
        job.thread = t
        t.start()
        return job

    def _evict_finished_locked(self) -> None:
        """Cap memory: keep at most _MAX_FINISHED_JOBS finished jobs.

        Requires ``self.lock`` held. Running jobs and jobs with live SSE
        subscribers are never evicted; older evictees are already recorded in
        the history journal (when enabled) and remain recallable from there.
        """
        surplus = len(self.jobs) - _MAX_FINISHED_JOBS
        if surplus <= 0:
            return
        evictable = [jid for jid, job in self.jobs.items()
                     if job.status in TERMINAL_STATUSES and not job.subscribers]
        for jid in evictable[:surplus]:
            self.jobs.pop(jid, None)

    def _offer(self, q: queue.Queue, item, must: bool = False) -> bool:
        """Deliver one item to a subscriber queue without ever blocking.

        ``must=False``: on a full queue the item is dropped (a slow SSE
        client loses one progress tick).  ``must=True``: the oldest queued
        item is discarded first, so terminal events always arrive — without
        this a full queue would strand the stream past its terminator and
        the client would keepalive forever.
        """
        try:
            q.put_nowait(item)
            return True
        except queue.Full:
            if not must:
                return False
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            return self._offer(q, item, must)

    def _broadcast(self, job: _Job, item, must: bool = False) -> None:
        with self.lock:
            for q in list(job.subscribers):
                self._offer(q, item, must=must)

    def subscribe(self, job: _Job) -> queue.Queue:
        """Register a new SSE subscriber, replay-safe and race-free.

        Registration and the history snapshot happen under the same lock the
        publisher holds, so an event is either already in the snapshot or
        fanned out to this queue — exactly once, never both, never missing.
        """
        q: queue.Queue = queue.Queue(maxsize=_SUBSCRIBER_QUEUE_MAX)
        with self.lock:
            job.subscribers.append(q)
            snapshot = list(job.events)
            terminal = job.status in TERMINAL_STATUSES
        # Replay outside the lock; a fresh queue overflows only when the run
        # produced >200 events — then the oldest replayed items are dropped
        # (the newest matter most) and the terminator is still guaranteed.
        for item in snapshot:
            self._offer(q, item, must=True)
        if terminal:
            # Contract: a finished job's queue ALWAYS ends with exactly one
            # None terminator, so the HTTP loop can never stay in keepalive
            # purgatory on a late join.
            self._offer(q, None, must=True)
        return q

    def _publish(self, job: _Job, ev: ProgressEvent):
        job.stage = ev.stage
        job.progress = ev.progress
        with self.lock:
            job.events.append(ev)
            for q in list(job.subscribers):
                self._offer(q, ev)

    def _run(self, job: _Job):
        def cb(ev: ProgressEvent):
            self._publish(job, ev)

        def stage_cb(stage: str, message: str):
            idx = STAGES.index(stage) if stage in STAGES else 0
            cb(ProgressEvent(job.id, stage, message, (idx + 1) / len(STAGES)))

        try:
            if job.is_follow_up:
                report = self.engine.follow_up(
                    job.request, job.prior_report, stage_cb,
                    job.cancel, investigation_id=job.id)
            else:
                report = self.engine.investigate(
                    job.request, progress_cb=cb,
                    cancel_event=job.cancel, investigation_id=job.id)
            job.report = report.to_dict()
            if job.request.follow_up_of and not job.report.get("follow_up_of"):
                # The request asked for a follow-up: keep the link visible even
                # if the engine had to fall back to the first-pass path.
                job.report["follow_up_of"] = job.request.follow_up_of
            if job.cancel.is_set():
                job.status = "cancelled"
            else:
                job.status = "done"
                job.stage = "report"
                job.progress = 1.0
        except InvestigationCancelled as e:
            job.status = "cancelled"
            job.error = {"code": "cancelled", "message": str(e)}
        except Exception as e:  # never leak a traceback to a hung job
            job.status = "error"
            job.error = {"code": "internal", "message": f"{type(e).__name__}: {e}"}
        finally:
            if job.status == "running":
                job.status = "error"
                job.error = job.error or {
                    "code": "internal",
                    "message": "Investigation ended unexpectedly.",
                }
            done = ProgressEvent(job.id, job.status,
                                 f"Investigation {job.status}.", job.progress)
            try:
                # A client refreshing history on the final event should
                # already see this report, even for a very fast investigation.
                self._record(job)
            finally:
                self._publish(job, done)
                self._broadcast(job, None, must=True)

    def _record(self, job: _Job) -> None:
        """Persist the final verdict so it survives a restart."""
        if self.history is None:
            return
        report = job.report or {}
        self.history.record(job.id, {
            "investigation_id": job.id,
            "status": job.status,
            "progress": job.progress,
            "stage": job.stage,
            "created_at": report.get("created_at") or time.time(),
            "report": job.report,
            "error": job.error,
            "request": {
                "request_text_preview": (job.request.request_text or "")[:300],
                "project_dir": job.request.project_dir or "",
                "follow_up_of": job.request.follow_up_of or "",
                "investigation_type": job.request.investigation_type,
            },
        })

    def get(self, inv_id: str) -> _Job | None:
        with self.lock:
            return self.jobs.get(inv_id)

    def list_history(self, limit: int = 50, *, query: str = "") -> list[dict]:
        """Newest-first summaries of past investigations (may be empty)."""
        if self.history is None:
            return []
        return self.history.list(limit=limit, query=query)

    def delete_history(self, inv_id: str) -> str:
        """Delete one stored investigation.

        Returns ``"deleted"``, ``"running"`` (a live job must be cancelled
        first) or ``"missing"`` (never recorded / history off).
        """
        job = self.get(inv_id)
        if job is not None and job.status == "running":
            return "running"
        if self.history is None or not self.history.delete(inv_id):
            return "missing"
        with self.lock:
            self.jobs.pop(inv_id, None)
        return "deleted"

    def clear_history(self) -> int:
        """Delete every finished, stored investigation; return the count.

        Running jobs are left untouched (they are not history yet) and keep
        streaming; once finished they are journaled normally.
        """
        if self.history is None:
            return 0
        removed = self.history.clear()
        with self.lock:
            for inv_id, job in list(self.jobs.items()):
                if job.status != "running":
                    self.jobs.pop(inv_id, None)
        return removed

    def recall(self, inv_id: str) -> InvestigationStatus | None:
        """A finished investigation that is no longer in memory.

        Returns ``None`` when it was never recorded (or history is off), so the
        caller answers 404 honestly instead of inventing a verdict.
        """
        if self.history is None:
            return None
        payload = self.history.get(inv_id)
        if payload is None:
            return None
        report = payload.get("report")
        error = payload.get("error")
        req = payload.get("request")
        return InvestigationStatus(
            investigation_id=payload.get("investigation_id") or inv_id,
            status=payload.get("status", "done"),
            progress=float(payload.get("progress") or 1.0),
            stage=payload.get("stage", "report"),
            report=report if isinstance(report, dict) else None,
            error=error if isinstance(error, dict) else None,
            investigation_type=(req or {}).get("investigation_type", "debug")
            if isinstance(req, dict) else "debug")

    def resolve_report(self, inv_id: str) -> dict | None:
        """The report for ``inv_id``: in-memory job first, then the journal."""
        job = self.get(inv_id)
        if job is not None and job.report is not None:
            return job.report
        if job is not None and job.status == "running":
            return None  # it exists but has no verdict yet
        recalled = self.recall(inv_id)
        return recalled.report if recalled is not None else None

    def apply_fix(self, inv_id: str, dry_run: bool) -> dict | None:
        """Keep the displayed verdict and the journal aligned with disk."""
        with self.edit_lock:
            report = self.resolve_report(inv_id)
            if report is None:
                return None
            previous = report.get("fix_applied")
            if isinstance(previous, dict) and previous.get("applied"):
                return {"ok": False, "reason": "This patch was already applied."}
            context = self.request_context(inv_id)
            investigation_type = str(
                context.get("investigation_type") or "debug").lower()
            if investigation_type != "debug":
                return {
                    "ok": False,
                    "applied": False,
                    "reason": "apply-fix is only available in debug mode",
                }
            project_dir = context.get("project_dir") or None
            outcome = self.engine.apply_fix(report, project_dir, dry_run=dry_run)
            if outcome.get("applied") and not dry_run:
                report["fix_applied"] = dict(outcome)
                if self.history is not None:
                    self.history.record_fix(inv_id, outcome)
            return outcome

    def request_context(self, inv_id: str) -> dict:
        """The recorded request (project_dir etc.) for a past investigation."""
        job = self.get(inv_id)
        if job is not None:
            return {"request_text": job.request.request_text,
                    "project_dir": job.request.project_dir or "",
                    "follow_up_of": job.request.follow_up_of or "",
                    "investigation_type": job.request.investigation_type}
        if self.history is None:
            return {}
        payload = self.history.get(inv_id) or {}
        req = payload.get("request")
        return req if isinstance(req, dict) else {}

    def cancel(self, inv_id: str) -> bool:
        job = self.get(inv_id)
        if job is None or job.status != "running":
            return False
        job.cancel.set()
        return True


# Line-aware editors, tried in order (first found on PATH wins). Each entry
# is (display name, PATH executable, argv template WITH a line, template
# WITHOUT one); {path} and {line} are substituted, never interpreted by a
# shell. When no editor matches, the OS default handler opens the file and
# the response says so honestly — line numbers are never claimed then.
_LINE_EDITORS: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("VS Code", "code", ("--goto", "{path}:{line}"), ("--goto", "{path}")),
    ("VS Code Insiders", "code-insiders", ("--goto", "{path}:{line}"), ("--goto", "{path}")),
    ("Cursor", "cursor", ("--goto", "{path}:{line}"), ("--goto", "{path}")),
    ("Sublime Text", "subl", ("{path}:{line}",), ("{path}",)),
    ("Zed", "zed", ("{path}:{line}",), ("{path}",)),
    ("Notepad++", "notepad++", ("-n", "{line}", "{path}"), ("{path}",)),
)


def _editor_argv(template: tuple[str, ...], path: str, line: int | None) -> list[str]:
    """Substitute {path}/{line} into an argv template (never shell-interpreted)."""
    out = []
    for part in template:
        if "{line}" in part and line is None:
            continue  # a line-conditional flag vanishes when there is no line
        out.append(part.replace("{path}", path).replace(
            "{line}", str(line) if line is not None else ""))
    return out


def _popen_argv(argv: list[str]) -> list[str]:
    """Wrap Windows .cmd/.bat shims (VS Code's `code`) for CreateProcess."""
    if os.name == "nt" and re.search(r"\.(cmd|bat)$", argv[0], re.I):
        return [os.environ.get("COMSPEC") or "cmd.exe", "/c", *argv]
    return argv


def open_file_in_editor(path: str, line: int | None = None,
                         allowed_root: str | Path | None = None) -> dict:
    """Open ``path`` at ``line`` in a real editor when one is available.

    Order: ``TRACE_EDITOR`` (a user command template such as
    ``code --goto {path}:{line}``), then common editors on PATH, then the OS
    default handler. Returns {ok, ...} and never claims a line jump that did
    not happen: the fallback's note is explicit about the limitation.

    When ``allowed_root`` is provided, the target must resolve inside that
    directory.
    """
    try:
        target = Path(path)
        if allowed_root is not None:
            root = Path(allowed_root).resolve()
            target = root / target
        p = target.resolve()
        if allowed_root is not None and not p.is_relative_to(root):
            return {"ok": False, "error": "Path is outside the allowed project root.",
                    "status": 403}
        if not p.exists():
            return {"ok": False, "error": f"File not found: {path}", "status": 404}
        if not p.is_file():
            return {"ok": False, "error": f"Path is not a regular file: {path}",
                    "status": 400}
    except (OSError, RuntimeError, ValueError):
        return {"ok": False, "error": f"Invalid path: {path}", "status": 400}
    line = int(line) if line is not None and int(line) > 0 else None

    # 1. Explicit user override. shlex-split (no shell), placeholders
    #    substituted per token; a template without {path} gets it appended.
    custom = (os.environ.get("TRACE_EDITOR") or "").strip()
    if custom:
        try:
            # posix=False on Windows so backslash paths survive; quote marks
            # retained by that mode are stripped per token afterwards.
            tokens = shlex.split(custom, posix=(os.name != "nt"))
            tokens = [re.sub(r'^"(.*)"$', r"\1", t) for t in tokens]
            argv = _editor_argv(tuple(tokens), str(p), line)
            if not any("{path}" in t for t in tokens):
                argv.append(str(p))
            if argv and argv[0]:
                exe = shutil.which(argv[0]) or argv[0]
                subprocess.Popen(_popen_argv([exe, *argv[1:]]))
                return {"ok": True, "path": str(p), "line": line, "editor": "TRACE_EDITOR",
                        "note": (f"Opened with TRACE_EDITOR at line {line}."
                                 if line else "Opened with TRACE_EDITOR.")}
        except (ValueError, OSError):
            pass  # a broken TRACE_EDITOR falls through to the known editors

    # 2. Known editors on PATH.
    for display, exe_name, with_line, without_line in _LINE_EDITORS:
        exe = shutil.which(exe_name)
        if not exe:
            continue
        argv = _editor_argv(with_line if line is not None else without_line,
                            str(p), line)
        try:
            subprocess.Popen(_popen_argv([exe, *argv]))
            return {"ok": True, "path": str(p), "line": line, "editor": display,
                    "note": (f"Opened in {display} at line {line}."
                             if line else f"Opened in {display}.")}
        except OSError:
            continue  # try the next editor, then the default handler

    # 3. OS default handler. Line navigation depends on editor integration;
    #    report honestly instead of claiming a jump.
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(p))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
        return {"ok": True, "path": str(p), "line": line,
                "note": "Opened with OS default handler. Line navigation requires "
                        "a supported editor (e.g. VS Code) or TRACE_EDITOR."}
    except Exception as e:
        return {"ok": False, "error": f"Could not open {path}: {e}"}


def make_handler(store: InvestigationStore, config: TraceConfig):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Trace/0.1"
        timeout = 10

        def log_message(self, *args):  # quieter default logging
            pass

        # -- helpers ------------------------------------------------------
        def _trusted_request(self) -> bool:
            """Reject cross-origin browser requests and non-loopback hosts.

            The backend is loopback-only, but browsers can still reach loopback
            services; require a loopback Host and refuse unexpected Origin
            values so a malicious page cannot drive the API cross-site.
            """
            expected_port = str(config.bind_port)
            allowed_hosts = {
                f"127.0.0.1:{expected_port}",
                f"localhost:{expected_port}",
                f"[::1]:{expected_port}",
            }
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or hosts[0].lower() not in allowed_hosts:
                self._send_json(error_envelope(
                    "forbidden", "Request host is not allowed."), 403)
                return False
            origins = self.headers.get_all("Origin", [])
            if origins and [origin.lower() for origin in origins] != [f"http://{hosts[0].lower()}"]:
                self._send_json(error_envelope(
                    "forbidden", "Cross-origin requests are not allowed."), 403)
                return False
            return True

        def _send_json(self, obj: dict | list, status: int = 200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict | None:
            if "Transfer-Encoding" in self.headers:
                self._send_json(error_envelope(
                    "bad_request", "Transfer-Encoding is not supported"), 400)
                return None
            lengths = self.headers.get_all("Content-Length", [])
            if not lengths:
                return {}
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0].strip()):
                self._send_json(error_envelope("bad_request", "Invalid Content-Length"), 400)
                return None
            digits = lengths[0].strip().lstrip("0") or "0"
            length = (int(digits) if len(digits) <= len(str(_MAX_REQUEST_BYTES))
                      else _MAX_REQUEST_BYTES + 1)
            if length > _MAX_REQUEST_BYTES:
                self._send_json(error_envelope("payload_too_large", "Request body too large"), 413)
                return None
            if length == 0:
                return {}
            try:
                raw = self.rfile.read(length)
            except TimeoutError:
                self._send_json(error_envelope("request_timeout", "Request body timed out"), 408)
                return None
            except OSError:
                self._send_json(error_envelope("bad_request", "Could not read request body"), 400)
                return None
            if len(raw) != length:
                self._send_json(error_envelope("bad_request", "Request body was incomplete"), 400)
                return None
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                self._send_json(error_envelope("bad_request", "Request body must be valid JSON"), 400)
                return None
            if not isinstance(data, dict):
                self._send_json(error_envelope("bad_request", "Request body must be a JSON object"), 400)
                return None
            return data

        def _history_list(self, query: str) -> dict | None:
            """GET /api/v1/investigations?limit=N&q=… — newest-first summaries.

            ``limit`` is also the search depth: a ``q`` filter scans at least
            the newest 500 entries, and deeper when the UI asks for more, so
            "show older" keeps working while a search is active.
            """
            limit = 50
            params = urllib.parse.parse_qs(query)
            raw = params.get("limit", [""])[0]
            needle = params.get("q", [""])[0].strip()
            if raw:
                try:
                    limit = int(raw)
                except ValueError:
                    self._send_json(error_envelope(
                        "bad_request", "limit must be an integer"), 400)
                    return None
            limit = max(1, min(5000, limit))
            depth = max(500, limit) if needle else limit
            entries = store.list_history(depth, query=needle)
            return {"investigations": entries, "count": len(entries)}

        def _provider_candidate(self, data: dict, *, use_saved: bool,
                                require_model: bool = True) -> TraceConfig | None:
            def field(name: str, fallback: str = "") -> str:
                value = data.get(name)
                if value is None:
                    return fallback
                if not isinstance(value, str):
                    raise ValueError(f"{name} must be a string")
                return value

            try:
                provider = field("provider", config.provider if use_saved else "ollama").strip().lower()
                same_provider = use_saved and provider == config.provider
                model = field("model", config.ollama_model if same_provider else "").strip()
                saved_base = config.api_base or ""
                base = field("api_base", saved_base if same_provider else "").strip()
                default_base = config.ollama_host if provider == "ollama" else ""
                same_endpoint = (same_provider and (base or default_base).rstrip("/")
                                 == (saved_base or default_base).rstrip("/"))
                key = field("api_key", (config.ollama_api_key or "") if same_endpoint else "")
                if provider not in ("ollama", "openai-compatible"):
                    raise ValueError("Choose a supported provider.")
                if require_model and not model:
                    raise ValueError("Choose a model.")
                candidate = dataclasses.replace(
                    config, provider=provider, ollama_model=model,
                    api_base=base or None, ollama_api_key=key or None)
                problem = candidate.provider_url_problem()
                if problem:
                    raise ValueError(problem)
            except ValueError as exc:
                self._send_json(error_envelope("bad_request", str(exc)), 400)
                return None
            return candidate

        def _test_provider_connection(self):
            """POST /api/v1/config/test — the settings panel's probe.

            One minimal "Say OK" round-trip against the provider. The body is
            optional and is NEVER persisted: fields mirror POST /config
            (provider, model, api_base, api_key), omitted fields fall back to
            the running configuration, so a bare request re-tests the live
            connection. Returns {"ok": true, "latency_ms": N} when the model
            answers and {"ok": false, "error": "..."} when it does not (200
            either way; 400 only for an invalid request body).
            """
            data = self._read_json()
            if data is None:
                return

            probe_cfg = self._provider_candidate(data, use_saved=True)
            if probe_cfg is None:
                return
            started = time.monotonic()
            try:
                store.engine.ollama.probe(probe_cfg, timeout=PROBE_TIMEOUT_S)
            except Exception as e:  # transport, auth or model errors all mean "not connected"
                message = str(e).strip() or type(e).__name__
                return self._send_json({"ok": False, "error": message[:500]})
            latency_ms = int((time.monotonic() - started) * 1000)
            return self._send_json({"ok": True, "latency_ms": latency_ms})

        def _list_models(self):
            """GET/POST /api/v1/models — provider model names for the picker.

            The body (POST) or query (GET) mirrors POST /config field names
            (provider, api_base, api_key); omitted fields fall back to the live
            configuration and are NEVER persisted. GET accepts provider /
            api_base only, so an API key never has to travel in a URL. Returns
            ``{"ok": true, "models": [...]}`` on success and
            ``{"ok": false, "models": [], "error": "..."}`` (200) on failure,
            so the settings panel can stay open and show the reason.
            """
            if self.command == "POST":
                data = self._read_json()
                if data is None:
                    return
            else:
                params = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query, keep_blank_values=True)
                data = {key: params[key][0] for key in ("provider", "api_base") if key in params}

            candidate = self._provider_candidate(data, use_saved=True, require_model=False)
            if candidate is None:
                return
            try:
                result = store.engine.ollama.list_models(
                    candidate, timeout=PROBE_TIMEOUT_S)
            except Exception as e:  # transport, auth or malformed reply
                message = str(e).strip() or type(e).__name__
                return self._send_json(
                    {"ok": False, "models": [], "error": message[:500]})
            models = [str(m) for m in result.get("models", []) if m]
            return self._send_json(
                {"ok": True, "models": models, "provider": candidate.provider})

        # -- routes -------------------------------------------------------
        def do_GET(self):
            if not self._trusted_request():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path == "/api/v1/health":
                payload = {"ok": True, "service": "trace", "time": time.time()}
                if config.feature_enabled("DETAILED_HEALTH"):
                    payload["provider"] = config.provider
                    payload["model"] = config.ollama_model
                    payload["feature_flags"] = dict(config.feature_flags)
                return self._send_json(payload)
            if path == "/api/v1/config":
                return self._send_json(config.redacted())
            if path == "/api/v1/models":
                return self._list_models()
            if path == "/api/v1/investigations":
                listing = self._history_list(parsed.query)
                if listing is None:
                    return
                return self._send_json(listing)
            parts = path.split("/")
            # /api/v1/investigations/{id}[/events]
            if len(parts) == 5 and parts[1:4] == ["api", "v1", "investigations"]:
                job = store.get(parts[4])
                if job is not None:
                    status = InvestigationStatus(
                        investigation_id=job.id, status=job.status,
                        progress=job.progress, stage=job.stage,
                        report=job.report, error=job.error,
                        investigation_type=job.request.investigation_type)
                    return self._send_json(status.to_dict())
                # Not in memory: fall back to the journal so a verdict stays
                # recallable after a restart. Absent there → honest 404.
                recalled = store.recall(parts[4])
                if recalled is None:
                    return self._send_json(error_envelope(
                        "not_found", f"Unknown investigation {parts[4]}"), 404)
                return self._send_json(recalled.to_dict())
            if (len(parts) == 6 and parts[1:4] == ["api", "v1", "investigations"]
                    and parts[5] == "events"):
                return self._stream_events(parts[4])
            return self._send_json(error_envelope("not_found", "Unknown route"), 404)

        def _stream_events(self, inv_id: str):
            job = store.get(inv_id)
            if job is None:
                return self._send_json(error_envelope(
                    "not_found", f"Unknown investigation {inv_id}"), 404)
            q = store.subscribe(job)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                while True:
                    try:
                        item = q.get(timeout=25)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    if item is None:
                        break
                    if isinstance(item, ProgressEvent):
                        self.wfile.write(item.to_sse().encode("utf-8"))
                        self.wfile.flush()
                    if item.stage in TERMINAL_STATUSES:
                        # The terminal event itself ends the stream (defence
                        # in depth alongside the None terminator).
                        break
            except (ConnectionError, TimeoutError):
                pass
            finally:
                try:
                    job.subscribers.remove(q)
                except ValueError:
                    pass

        def do_POST(self):
            if not self._trusted_request():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path == "/api/v1/config/test":
                return self._test_provider_connection()
            if path == "/api/v1/models":
                return self._list_models()
            if path == "/api/v1/config":
                data = self._read_json()
                if data is None:
                    return
                next_cfg = self._provider_candidate(data, use_saved=False)
                if next_cfg is None:
                    return
                config.__dict__.update(next_cfg.__dict__)
                store.engine.config = config
                store.engine.ollama.config = config
                return self._send_json(config.redacted())
            if path == "/api/v1/investigations":
                data = self._read_json()
                if data is None:
                    return
                req = InvestigationRequest.from_dict(data)
                problems = req.validate()
                if problems:
                    return self._send_json(error_envelope(
                        "bad_request", "; ".join(problems)), 400)
                # follow_up_of in the body is equivalent to the follow-up
                # route: resolve the parent, or refuse honestly.
                prior = store.resolve_report(req.follow_up_of) \
                    if req.follow_up_of else None
                if req.follow_up_of and prior is None:
                    return self._send_json(error_envelope(
                        "not_found",
                        f"No completed report for {req.follow_up_of} "
                        "to follow up on"), 404)
                job = store.start(req, prior_report=prior)
                return self._send_json({"investigation_id": job.id}, 202)
            parts = path.split("/")
            if (len(parts) == 6 and parts[1:4] == ["api", "v1", "investigations"]
                    and parts[5] == "cancel"):
                ok = store.cancel(parts[4])
                if not ok:
                    job = store.get(parts[4])
                    if job is None:
                        return self._send_json(error_envelope(
                            "not_found", "Unknown investigation"), 404)
                    return self._send_json(error_envelope(
                        "bad_state", f"Investigation is {job.status}, cannot cancel"), 409)
                return self._send_json({"ok": True, "investigation_id": parts[4]})
            if (len(parts) == 6 and parts[1:4] == ["api", "v1", "investigations"]
                    and parts[5] == "follow-up"):
                return self._start_follow_up(parts[4])
            if (len(parts) == 6 and parts[1:4] == ["api", "v1", "investigations"]
                    and parts[5] == "apply-fix"):
                return self._apply_fix(parts[4])
            if path == "/api/v1/cleanup-backups":
                # Explicit, opt-in backup lifecycle: defaults to a dry-run
                # listing so nothing is deleted without intent. Only
                # *.trace-bak / *.trace-bak-1 inside the project root qualify.
                data = self._read_json()
                if data is None:
                    return
                project_dir = str(data.get("project_dir") or "").strip() or None
                dry_run = _dry_run_flag(data, default=True)
                if dry_run is None:
                    return self._send_json(error_envelope(
                        "bad_request", "dry_run must be a boolean"), 400)
                result = store.engine.cleanup_backups(project_dir, dry_run=dry_run)
                return self._send_json(result, 200 if result.get("ok") else 400)
            if path == "/api/v1/open-file":
                data = self._read_json()
                if data is None:
                    return
                target = str(data.get("path", ""))
                line = data.get("line")
                inv_id = str(data.get("investigation_id") or "").strip()
                project_dir = str(data.get("project_dir") or "").strip()
                if not target:
                    return self._send_json(error_envelope(
                        "bad_request", "Missing 'path'"), 400)
                if not inv_id and not project_dir:
                    return self._send_json(error_envelope(
                        "bad_request",
                        "Missing 'investigation_id' or 'project_dir'"), 400)
                try:
                    root_path = Path(project_dir).resolve() if not inv_id else None
                    if inv_id:
                        report = store.resolve_report(inv_id) or {}
                        root = report.get("project_root")
                        if root:
                            root_path = Path(root).resolve()
                        elif "project_root" not in report:
                            # Older reports retained the project hint in the request.
                            hint = store.request_context(inv_id).get("project_dir")
                            if hint:
                                root_path = Path(hint).resolve()
                    valid_root = root_path is not None and root_path.is_dir()
                except (OSError, RuntimeError, TypeError, ValueError):
                    valid_root = False
                if not valid_root:
                    return self._send_json(error_envelope(
                        "bad_request", "Project root is unavailable or is not a directory."), 400)
                result = open_file_in_editor(
                    target, line if type(line) is int else None,
                    allowed_root=root_path)
                status = 200 if result.get("ok") else int(result.get("status", 404))
                result = {k: v for k, v in result.items() if k != "status"}
                return self._send_json(result, status)
            if path == "/api/v1/chat":
                # Plain conversation: model round-trip only, no evidence, no
                # tools. Also answer in text the UI can show as a bubble.
                data = self._read_json()
                if data is None:
                    return
                message = str(data.get("message", "")).strip()
                if not message:
                    return self._send_json(error_envelope(
                        "bad_request", "Missing 'message'"), 400)
                if len(message) > 8000:
                    return self._send_json(error_envelope(
                        "bad_request", "Chat message too long"), 400)
                try:
                    reply = chat_reply(store.engine, message,
                                       data.get("history"))
                except ChatModelError as exc:
                    return self._send_json(error_envelope(
                        "ollama_error", str(exc)), 502)
                return self._send_json({"reply": reply})
            return self._send_json(error_envelope("not_found", "Unknown route"), 404)

        def _start_follow_up(self, parent_id: str):
            """POST /api/v1/investigations/{id}/follow-up → 202.

            Re-asks the model about an existing verdict. The parent report is
            resolved from memory first and the journal second, so a follow-up
            also works after a restart. The new investigation links back with
            ``follow_up_of``.
            """
            data = self._read_json()
            if data is None:
                return
            prior = store.resolve_report(parent_id)
            if prior is None:
                return self._send_json(error_envelope(
                    "not_found",
                    f"No completed report for {parent_id} to follow up on"), 404)
            # Keep the parent's project unless the caller overrides it: the
            # follow-up still verifies locations against the same tree.
            project_dir = str(data.get("project_dir") or "") \
                or store.request_context(parent_id).get("project_dir") or None
            req = InvestigationRequest.from_dict({
                "request_text": data.get("request_text", ""),
                "project_dir": project_dir,
                "include_screenshot": False,
                "include_clipboard": False,
                "follow_up_of": parent_id,
            })
            problems = req.validate()
            if problems:
                return self._send_json(error_envelope(
                    "bad_request", "; ".join(problems)), 400)
            job = store.start(req, prior_report=prior)
            return self._send_json({"investigation_id": job.id,
                                    "follow_up_of": parent_id}, 202)

        def _apply_fix(self, inv_id: str):
            """POST /api/v1/investigations/{id}/apply-fix → 200.

            Applies the completed report's VERIFIED fix diff straight to the
            files on disk (with .trace-bak backups). Unverified diffs are
            refused with 409, never force-applied. Body: {"dry_run": bool}.
            """
            data = self._read_json()
            if data is None:
                return
            dry_run = _dry_run_flag(data, default=False)
            if dry_run is None:
                return self._send_json(error_envelope(
                    "bad_request", "dry_run must be a boolean"), 400)
            outcome = store.apply_fix(inv_id, dry_run)
            if outcome is None:
                job = store.get(inv_id)
                if job is not None and job.status == "running":
                    return self._send_json(error_envelope(
                        "bad_state",
                        "Investigation is still running; wait for it to finish "
                        "before applying its fix."), 409)
                return self._send_json(error_envelope(
                    "not_found",
                    f"No completed report for {inv_id} to fix from"), 404)
            if outcome.get("ok"):
                return self._send_json(outcome, 200)
            reason = str(outcome.get("reason", ""))
            if "verif" in reason.lower() or "running" in reason.lower():
                return self._send_json(error_envelope(
                    "bad_state", reason,
                    "Only a verified diff can be applied; re-run the "
                    "investigation if the files changed."), 409)
            if "disabled" in reason.lower():
                return self._send_json(error_envelope(
                    "forbidden", reason,
                    "Set TRACE_ALLOW_FILE_EDITS=1 to enable safe auto-fix."), 403)
            if "no fix" in reason.lower():
                return self._send_json(error_envelope(
                    "bad_state", reason), 409)
            return self._send_json(error_envelope(
                "bad_state", reason or "Fix could not be applied.",
                "; ".join(outcome.get("warnings", []) or "")), 409)

        def do_DELETE(self):
            if not self._trusted_request():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path == "/api/v1/investigations":
                removed = store.clear_history()
                return self._send_json({"ok": True, "removed": removed})
            parts = path.split("/")
            if (len(parts) == 5
                    and parts[1:4] == ["api", "v1", "investigations"]):
                inv_id = parts[4]
                outcome = store.delete_history(inv_id)
                if outcome == "running":
                    return self._send_json(error_envelope(
                        "bad_state",
                        "Investigation is still running; cancel it first."), 409)
                if outcome == "missing":
                    return self._send_json(error_envelope(
                        "not_found", f"Unknown investigation {inv_id}"), 404)
                return self._send_json(
                    {"ok": True, "investigation_id": inv_id})
            return self._send_json(error_envelope("not_found", "Unknown route"), 404)

        def do_OPTIONS(self):
            if not self._trusted_request():
                return
            self.send_response(204)
            self.end_headers()

    return Handler


def _apply_background_identity() -> None:
    """Give the background backend process the Trace identity (best-effort).

    Inline + stdlib-only on purpose: server.py must stay a thin host and
    must never import trace_ui (see tests/test_layering.py). Sets the
    AppUserModelID (taskbar grouping), the console title, and the console
    window icon from assets/icons/trace.ico so ``python main.py
    --backend-only`` also carries the Trace icon.
    """
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "Trace.Trace.0.1")
        except Exception:
            pass
        try:
            ctypes.windll.kernel32.SetConsoleTitleW("Trace Backend")
        except Exception:
            pass
        try:
            ico = Path(__file__).resolve().parent.parent / "assets" / "icons" / "trace.ico"
            if ico.is_file():
                hwnd = ctypes.windll.kernel32.GetConsoleWindow()
                if hwnd:
                    hicon = ctypes.windll.user32.LoadImageW(
                        None, str(ico), 1, 0, 0, 0x10 | 0x40)
                    if hicon:
                        ctypes.windll.user32.SendMessageW(hwnd, 0x80, 0, hicon)
                        ctypes.windll.user32.SendMessageW(hwnd, 0x80, 1, hicon)
        except Exception:
            pass
    except Exception:
        pass


def run_server(config: TraceConfig | None = None, *,
               engine: InvestigationEngine | None = None,
               block: bool = True) -> ThreadingHTTPServer:
    """Bind loopback-only and serve. Raises if config is not loopback."""
    config = config or TraceConfig.from_env()
    config.require_valid()
    _apply_background_identity()
    engine = engine or InvestigationEngine(config)
    store = InvestigationStore(engine, config)
    handler = make_handler(store, config)
    server = ThreadingHTTPServer((config.bind_host, config.bind_port), handler)
    server.daemon_threads = True
    if block:
        print(f"Trace backend on http://{config.bind_host}:{config.bind_port} "
              f"(model: {config.ollama_model}) — loopback only. Ctrl+C to stop.")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return server


if __name__ == "__main__":
    try:
        run_server()
    except TraceConfigError as exc:
        raise SystemExit(str(exc)) from None
