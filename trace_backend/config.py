"""Central configuration for the Trace debugging backend.

All settings are environment-overridable; no secrets are hardcoded.
Ollama cloud inference (``gemma4:31b-cloud``) is NOT local-only: any code,
screenshot, or log included in an investigation may be processed through
Ollama's cloud service. The backend minimises what is sent (see
project_inspector.build_model_context) and never intentionally includes
secrets (see project_inspector.redact_secrets).
"""

from __future__ import annotations

import os
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path


DEFAULT_MODEL = "gemma4:31b-cloud"
DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_BIND_PORT = 3777
# The agent-graph cycle guard: max node steps per investigation. The happy
# path takes ~13; raising the bound only matters if the graph grows.
DEFAULT_MAX_ITERATIONS = 64

# .env files already loaded this process (from_env can be called more than
# once); each candidate file is read at most once per process.
_ENV_FILES_LOADED: set[str] = set()


class TraceConfigError(ValueError):
    """Invalid settings supplied to Trace."""


def _load_env_file(path: Path) -> None:
    """Minimal stdlib KEY=VALUE loader — no third-party dotenv.

    Existing process environment always wins (standard .env behavior),
    values are trimmed and unquoted, and file errors are ignored silently:
    missing/unreadable .env simply means defaults.
    """
    key = str(path)
    if key in _ENV_FILES_LOADED:
        return
    _ENV_FILES_LOADED.add(key)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name and name not in os.environ:
            os.environ[name] = value


def _candidate_env_files() -> list[Path]:
    """Where a .env is looked for, first match wins: CWD, then repo root."""
    out: list[Path] = []
    for cand in (Path.cwd() / ".env",
                 Path(__file__).resolve().parent.parent / ".env"):
        if cand not in out:
            out.append(cand)
    return out


def _env_flag(name: str, *, default: bool) -> bool:
    """Parse a boolean env switch without fail-open coercion.

    Missing variables keep ``default``. Only explicit affirmatives enable the
    flag; empty strings, typos and garbage all fail closed to False, so a
    malformed value can never silently allow writes, tests, or history.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class TraceConfig:
    """Runtime configuration. Use :meth:`from_env` in production code."""

    ollama_host: str = DEFAULT_OLLAMA_HOST
    ollama_model: str = DEFAULT_MODEL
    # Optional bearer token for Ollama cloud auth. Read ONLY from env.
    ollama_api_key: str | None = None
    # Provider mode. OpenAI-compatible covers OpenAI, OpenRouter, Groq,
    # Together, local gateways, and custom providers exposing /chat/completions.
    provider: str = "ollama"
    api_base: str | None = None
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 120.0
    list_models_timeout_s: float = 10.0
    # Transient provider failures (connection reset, 429, 5xx) are retried
    # with bounded exponential backoff; auth/model errors are never retried.
    provider_max_retries: int = 2
    provider_retry_backoff_s: float = 0.2
    max_context_chars: int = 24_000
    max_file_bytes: int = 200_000
    max_screenshot_dim: int = 1280
    diagnostics_timeout_s: float = 30.0
    bind_host: str = DEFAULT_BIND_HOST
    bind_port: int = DEFAULT_BIND_PORT
    # Investigation history: one small JSON file per finished investigation so
    # a completed verdict survives a restart and can be recalled (and followed
    # up on) without re-running the model. Disable with TRACE_HISTORY=0.
    history_enabled: bool = True
    history_dir: str | None = None  # None → default_history_dir()
    history_max_entries: int = 500
    # Safe auto-fix: when True, a verified unified diff may be written back to
    # files inside the project root (with a .trace-bak backup per file).
    # Unverified diffs are NEVER written. Disable with TRACE_ALLOW_FILE_EDITS=0.
    allow_file_edits: bool = True
    # Test execution is opt-in only (TRACE_ALLOW_TESTS=1): even then, only the
    # allowlisted runner from code_tools.detect_test_command is ever executed.
    # Project scripts are never executed.
    allow_test_execution: bool = False
    # Agent-graph step budget (TRACE_MAX_ITERATIONS): how many node hops one
    # investigation may take before the cycle guard stops it honestly.
    max_iterations: int = DEFAULT_MAX_ITERATIONS
    # Experimental feature switches (TRACE_FEATURE_<NAME>=1). Unknown flags are
    # ignored and every flag defaults OFF, so a typo can never enable a
    # half-finished behavior.
    feature_flags: dict[str, bool] = field(default_factory=dict)

    def feature_enabled(self, name: str) -> bool:
        """True only when TRACE_FEATURE_<NAME> was explicitly enabled."""
        return bool(self.feature_flags.get(name.strip().upper(), False))

    @classmethod
    def from_env(cls) -> "TraceConfig":
        for env_file in _candidate_env_files():
            _load_env_file(env_file)

        problems: list[str] = []

        def parse_int(name: str, raw: str, *, minimum: int,
                      maximum: int) -> int | None:
            try:
                value = int(raw.strip())
            except (TypeError, ValueError):
                problems.append(f"{name} must be an integer, got {raw!r}")
                return None
            if not minimum <= value <= maximum:
                problems.append(f"{name} must be between {minimum} and {maximum}, got {value!r}")
            return value

        def parse_float(name: str, raw: str, *, minimum: float,
                        maximum: float) -> float | None:
            try:
                value = float(raw.strip())
            except (TypeError, ValueError):
                problems.append(f"{name} must be a number, got {raw!r}")
                return None
            if not minimum <= value <= maximum:
                problems.append(f"{name} must be between {minimum} and {maximum}, got {value!r}")
            return value

        connect_timeout_s = parse_float(
            "TRACE_CONNECT_TIMEOUT_S",
            os.environ.get("TRACE_CONNECT_TIMEOUT_S", "5"),
            minimum=0.1, maximum=3600.0)
        read_timeout_s = parse_float(
            "TRACE_READ_TIMEOUT_S",
            os.environ.get("TRACE_READ_TIMEOUT_S", "120"),
            minimum=0.1, maximum=3600.0)
        bind_port = parse_int(
            "TRACE_BIND_PORT",
            os.environ.get("TRACE_BIND_PORT", str(DEFAULT_BIND_PORT)),
            minimum=1, maximum=65535)
        history_max_entries = parse_int(
            "TRACE_HISTORY_MAX",
            os.environ.get("TRACE_HISTORY_MAX", "500"),
            minimum=1, maximum=10000)
        max_iterations = parse_int(
            "TRACE_MAX_ITERATIONS",
            os.environ.get("TRACE_MAX_ITERATIONS", str(DEFAULT_MAX_ITERATIONS)),
            minimum=2, maximum=1000)
        provider_max_retries = parse_int(
            "TRACE_PROVIDER_RETRIES",
            os.environ.get("TRACE_PROVIDER_RETRIES", "2"),
            minimum=0, maximum=5)
        provider_retry_backoff_s = parse_float(
            "TRACE_PROVIDER_RETRY_BACKOFF_S",
            os.environ.get("TRACE_PROVIDER_RETRY_BACKOFF_S", "0.2"),
            minimum=0.0, maximum=10.0)

        if problems:
            raise TraceConfigError("Invalid Trace configuration: " + "; ".join(problems))

        api_base = os.environ.get("TRACE_API_BASE") or None
        if api_base is not None:
            api_base = api_base.strip() or None
        feature_flags = {
            key[len("TRACE_FEATURE_"):]: value.strip().lower()
            in ("1", "true", "yes", "on")
            for key, value in os.environ.items()
            if key.startswith("TRACE_FEATURE_") and len(key) > len("TRACE_FEATURE_")
        }
        return cls(
            ollama_host=os.environ.get("OLLAMA_HOST", DEFAULT_OLLAMA_HOST).strip(),
            ollama_model=os.environ.get("TRACE_MODEL", DEFAULT_MODEL),
            ollama_api_key=os.environ.get("OLLAMA_API_KEY"),
            provider=os.environ.get("TRACE_PROVIDER", "ollama").strip().lower(),
            api_base=api_base,
            connect_timeout_s=float(connect_timeout_s),
            read_timeout_s=float(read_timeout_s),
            provider_max_retries=int(provider_max_retries),
            provider_retry_backoff_s=float(provider_retry_backoff_s),
            bind_host=os.environ.get("TRACE_BIND_HOST", DEFAULT_BIND_HOST),
            bind_port=int(bind_port),
            history_enabled=_env_flag("TRACE_HISTORY", default=True),
            history_max_entries=int(history_max_entries),
            history_dir=os.environ.get("TRACE_HISTORY_DIR") or None,
            allow_file_edits=_env_flag("TRACE_ALLOW_FILE_EDITS", default=True),
            allow_test_execution=_env_flag("TRACE_ALLOW_TESTS", default=False),
            max_iterations=int(max_iterations),
            feature_flags=feature_flags,
        )

    @staticmethod
    def _validate_http_url(name: str, value: str, *, require_v1_base: bool = False) -> str | None:
        if re.search(r"[\s\x00-\x1f\x7f\\]", value):
            return f"{name} must be a valid http(s) URL"
        try:
            parts = urllib.parse.urlsplit(value)
            port = parts.port
        except ValueError:
            return f"{name} must be a valid http(s) URL"
        if parts.scheme not in ("http", "https"):
            return f"{name} must be an http(s) URL"
        if not parts.hostname:
            return f"{name} must include a hostname"
        if parts.username is not None or parts.password is not None:
            return f"{name} must not include embedded credentials"
        if port == 0 or parts.netloc.endswith(":"):
            return f"{name} must include a valid port or omit it"
        authority = r"(?:\[[^\]]+\]|[\w.-]+)(?::[0-9]+)?"
        if not re.fullmatch(authority, parts.netloc):
            return f"{name} must include a valid hostname"
        if "?" in value or "#" in value:
            return f"{name} must not include a query or fragment"
        path = (parts.path or "").rstrip("/")
        if require_v1_base:
            if path != "/v1":
                return f"{name} must be a provider base URL ending with /v1"
        elif path not in ("", "/"):
            # Ollama host is typically a root URL; reject unexpected path components.
            return f"{name} must not include a path component"
        return None

    def provider_url_problem(self) -> str | None:
        if self.provider == "openai-compatible":
            if not self.api_base:
                return "api_base is required for openai-compatible providers"
            return self._validate_http_url("api_base", self.api_base, require_v1_base=True)
        return self._validate_http_url("api_base", self.api_base) if self.api_base else None

    def validate(self) -> list[str]:
        """Return a list of problems; empty means valid."""
        problems: list[str] = []
        if self.bind_host not in ("127.0.0.1", "::1", "localhost"):
            problems.append(
                f"bind_host must be loopback-only, got {self.bind_host!r}. "
                "Trace never exposes its server to the network."
            )
        if not (1 <= int(self.bind_port) <= 65535):
            problems.append(
                f"bind_port must be between 1 and 65535, got {self.bind_port!r}")
        host_problem = self._validate_http_url("ollama_host", self.ollama_host)
        if host_problem:
            problems.append(host_problem)
        if not self.ollama_model.strip():
            problems.append("ollama_model must not be empty")
        if self.provider not in ("ollama", "openai-compatible"):
            problems.append("provider must be 'ollama' or 'openai-compatible'")
        base_problem = self.provider_url_problem()
        if base_problem:
            problems.append(base_problem)
        if not (0 < float(self.connect_timeout_s) <= 3600):
            problems.append(
                f"connect_timeout_s must be > 0 and <= 3600, got {self.connect_timeout_s!r}")
        if not (0 < float(self.read_timeout_s) <= 3600):
            problems.append(
                f"read_timeout_s must be > 0 and <= 3600, got {self.read_timeout_s!r}")
        if not (2 <= self.max_iterations <= 1000):
            problems.append(
                f"max_iterations must be between 2 and 1000, got "
                f"{self.max_iterations!r} (TRACE_MAX_ITERATIONS); the happy "
                "path needs ~13 steps")
        if not (0 <= int(self.provider_max_retries) <= 5):
            problems.append(
                "provider_max_retries must be between 0 and 5, got "
                f"{self.provider_max_retries!r} (TRACE_PROVIDER_RETRIES)")
        if not (0 <= float(self.provider_retry_backoff_s) <= 10):
            problems.append(
                "provider_retry_backoff_s must be between 0 and 10, got "
                f"{self.provider_retry_backoff_s!r} "
                "(TRACE_PROVIDER_RETRY_BACKOFF_S)")
        return problems

    def require_valid(self) -> None:
        problems = self.validate()
        if problems:
            raise TraceConfigError("Invalid Trace configuration: " + "; ".join(problems))

    def redacted(self) -> dict:
        """Config safe to return over the API (no secrets)."""
        return {
            "ollama_host": self.ollama_host,
            "ollama_model": self.ollama_model,
            "has_api_key": bool(self.ollama_api_key),
            "provider": self.provider,
            "api_base": self.api_base or self.ollama_host,
            "max_context_chars": self.max_context_chars,
            "bind_host": self.bind_host,
            "bind_port": self.bind_port,
            "allow_file_edits": self.allow_file_edits,
            "allow_test_execution": self.allow_test_execution,
            "max_iterations": self.max_iterations,
            "provider_max_retries": self.provider_max_retries,
            "provider_retry_backoff_s": self.provider_retry_backoff_s,
            "feature_flags": dict(self.feature_flags),
            "cloud_note": (
                f"Model {self.ollama_model!r} may process submitted context "
                "through Ollama's cloud service; it is not local-only."
            ),
        }
