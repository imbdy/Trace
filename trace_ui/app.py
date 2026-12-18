"""Application startup/shutdown: backend + companion + results wiring.

Owns the investigation worker thread so the character stays responsive
during long runs. UI updates flow worker -> queue -> Tk `after` pump.
Progress shown is always from real backend SSE events; nothing simulated.
"""

from __future__ import annotations

import dataclasses
import queue
import threading
import time
import tkinter as tk

from .api_client import ApiError, TraceApiClient
from .companion import Companion
from .results_window import ResultsWindowManager


def _fix_applied_summary(status: dict) -> str | None:
    """Describe a confirmed automatic edit in the companion."""
    try:
        report = (status or {}).get("report") or {}
        applied = report.get("fix_applied") or {}
        if isinstance(applied, dict) and applied.get("applied") is True:
            files = ", ".join(applied.get("applied_files", []))
            return (f"Fixed {files or 'the files'} in place "
                    "(backups kept as *.trace-bak).")
    except Exception:
        pass
    return None


class TraceApp:
    def __init__(self, base_url: str = "http://127.0.0.1:3777/api/v1",
                 project_dir: str | None = None,
                 api: TraceApiClient | None = None):
        self.base_url = base_url
        self.project_dir = project_dir
        self.api = api or TraceApiClient(base_url)
        self.root: tk.Tk | None = None
        self.companion: Companion | None = None
        self.results: ResultsWindowManager | None = None
        self._ui_queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()
        self._cancel_pending = False
        self._state_lock = threading.Lock()
        self._backend_lock = threading.Lock()
        self._autostart = True
        self._inv_id: str | None = None
        self._closed = False
        self._server = None

    # -- backend ------------------------------------------------------------
    def ensure_backend(self, autostart: bool = True,
                       wait_s: float = 8.0) -> bool:
        """Return True when the loopback backend answers health."""
        with self._backend_lock:
            return self._connect(autostart, wait_s)

    def _connect(self, autostart: bool, wait_s: float) -> bool:
        if self.api.backend_available():
            return True
        if not autostart or self._closed:
            return False
        try:
            from trace_backend.config import TraceConfig
            from trace_backend.server import run_server
            from urllib.parse import urlparse
            parts = urlparse(self.base_url)
            host, port = parts.hostname or "127.0.0.1", parts.port or 3777
            if host not in ("127.0.0.1", "localhost", "::1"):
                return False  # never autostart a non-loopback server
            # Preserve the chosen provider, timeouts, history and edit settings.
            config = dataclasses.replace(TraceConfig.from_env(),
                                         bind_host="127.0.0.1", bind_port=port)
            config.require_valid()
            self._server = run_server(config, block=False)
            t = threading.Thread(target=self._server.serve_forever,
                                 daemon=True, name="trace-backend")
            t.start()
        except Exception:
            return False
        deadline = time.time() + wait_s
        while time.time() < deadline and not self._closed:
            if self.api.backend_available():
                return True
            time.sleep(0.2)
        return False

    # -- lifecycle ----------------------------------------------------------
    def start(self, autostart_backend: bool = True):
        self.root = tk.Tk()
        try:
            from .icons import apply_window_icon, init_process_identity
            init_process_identity()
            try:
                self.root.title("Trace")
            except Exception:
                pass
            apply_window_icon(self.root)
        except Exception:
            pass
        try:
            self.root.withdraw()  # companion is the visible window
        except Exception:
            pass
        self._autostart = autostart_backend
        self.results = ResultsWindowManager(self.root, api_client=self.api)
        self.companion = Companion(
            self._companion_root(),
            on_submit=self.submit, on_cancel=self.cancel,
            on_close=self.shutdown, project_dir=self.project_dir)

        def connect():
            if not self.ensure_backend(autostart=self._autostart):
                self._ui_queue.put(("offline", "Start the backend and try again."))

        threading.Thread(target=connect, daemon=True, name="trace-connect").start()
        self.root.after(40, self._pump)
        try:
            self.root.mainloop()
        finally:
            self._teardown()

    def _companion_root(self) -> tk.Tk:
        win = tk.Toplevel(self.root)
        # Companion manages its own top-level behavior; the hidden Tk root
        # only hosts the event loop + results windows.
        try:
            from .icons import apply_window_icon
            apply_window_icon(win)
        except Exception:
            pass
        return win

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self.cancel()
        try:
            if self.results is not None:
                self.results.close()
        except Exception:
            pass
        try:
            if self.root is not None:
                self.root.destroy()
        except Exception:
            pass

    def _teardown(self):
        try:
            with self._backend_lock:
                if self._server is not None:
                    self._server.shutdown()
                    self._server.server_close()
        except Exception:
            pass
        finally:
            self._server = None

    # -- investigation flow -------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def submit(self, text: str, auto_fix: bool = False,
               investigation_type: str = "debug", *,
               include_screenshot: bool = False, project_dir: str | None = None):
        if self.is_running or self._closed:
            return
        if project_dir is not None:
            self.project_dir = project_dir or None
        with self._state_lock:
            self._cancel_pending = False
        if self.companion:
            self.companion.set_running(True)
            self.companion.set_stage("receive", "Connecting to Trace…")
        self._worker = threading.Thread(
            target=self._run_investigation,
            args=(text, auto_fix, investigation_type, include_screenshot),
            daemon=True, name="trace-investigation")
        self._worker.start()

    def cancel(self):
        # A user can press Stop before the POST has even returned an id.
        with self._state_lock:
            if self._cancel_pending:
                return
            self._cancel_pending = True
            inv = self._inv_id
        if inv:
            threading.Thread(target=self._request_cancel, args=(inv,),
                             daemon=True, name="trace-cancel").start()

    def _request_cancel(self, inv: str):
        try:
            self.api.cancel_investigation(inv)
        except ApiError as exc:
            with self._state_lock:
                if inv == self._inv_id:
                    self._cancel_pending = False
                    self._ui_queue.put(("cancel_failed", self._present(exc)))

    def _run_investigation(self, text: str, auto_fix: bool = False,
                           investigation_type: str = "debug",
                           include_screenshot: bool = False):
        q = self._ui_queue
        try:
            if not self.ensure_backend(autostart=self._autostart):
                q.put(("error", "Backend unavailable. Start it and try again."))
                return
            if self._closed or self._cancel_pending:
                q.put(("stopped", None))
                return
            inv_id = self.api.start_investigation({
                "request_text": text,
                "project_dir": self.project_dir,
                "include_screenshot": include_screenshot is True,
                "screenshot_mode": "active",
                "include_clipboard": False,
                "auto_fix": auto_fix is True and investigation_type == "debug",
                "investigation_type": investigation_type,
            })
            with self._state_lock:
                self._inv_id = inv_id
                pending = self._cancel_pending
            if pending:
                self._request_cancel(inv_id)

            def on_event(ev: dict):
                if ev.get("stage") not in ("done", "cancelled", "error"):
                    q.put(("event", ev))

            # A stop request is not a terminal event. Keep listening for the
            # real outcome even if completion raced the cancellation.
            try:
                self.api.stream_events(inv_id, on_event, stop=self._stop)
            except (ApiError, OSError):
                pass  # a dropped stream can still be recovered via status
            while not self._closed:
                status = self.api.get_status(inv_id)
                if status.get("status") != "running":
                    q.put(("finished", status))
                    return
                self._stop.wait(0.35)
        except ApiError as exc:
            q.put(("error", self._present(exc)))
        except Exception as exc:
            q.put(("error", str(exc)))
        finally:
            with self._state_lock:
                self._inv_id = None

    @staticmethod
    def _present(err: ApiError) -> str:
        return f"{err} {err.hint}".strip()

    # -- UI pump (runs on the Tk thread) ------------------------------------
    def _pump(self):
        try:
            for _ in range(64):
                kind, payload = self._ui_queue.get_nowait()
                if self.companion is not None:
                    self._update(kind, payload)
        except queue.Empty:
            pass
        finally:
            if self.root is not None and not self._closed:
                self.root.after(40, self._pump)

    def _update(self, kind, payload):
        comp = self.companion
        if kind == "event":
            if not self._cancel_pending:
                comp.set_stage(payload.get("stage", ""), payload.get("message", ""),
                               payload.get("progress", 0.0))
        elif kind == "cancel_failed":
            comp.cancel_failed(payload)
        elif kind == "offline":
            if not comp.running:
                comp.set_error(payload)
        elif kind == "error":
            comp.set_running(False)
            comp.set_error(payload)
        elif kind == "stopped":
            comp.set_running(False)
            comp.set_stage("cancelled", "Stopped before sending.")
        elif kind == "finished":
            comp.set_running(False)
            state = payload.get("status")
            if state == "cancelled":
                comp.set_stage(state, "Your draft is ready to edit.")
                return
            if state != "done" or not isinstance(payload.get("report"), dict):
                error = payload.get("error") or {}
                note = error.get("message") if isinstance(error, dict) else str(error)
                comp.set_error(note or "No report was returned. Try again.")
                return
            fixed = _fix_applied_summary(payload)
            comp.set_stage(state, fixed or "Investigation complete.", 1.0)
            if self.results is not None:
                try:
                    self.results.show(payload)
                    from .icons import apply_window_icon
                    apply_window_icon(self.results.win)
                except Exception as exc:
                    comp.set_error(f"Could not display the report. {exc}")
