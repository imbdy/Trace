"""Safe project inspection: root detection, file reading, error parsing, diagnostics.

Safety rules:
- Never read outside the detected project root (path traversal rejected).
- Skip .git, dependency dirs, build outputs, venvs, caches (EXCLUDE_DIRS).
- Only read allowlisted text extensions (ALLOWED_EXTENSIONS) + known config names.
- Never execute project scripts. Diagnostics run ONLY allowlisted CLI tools
  that are already installed, with timeouts, and output is truncated.
- Secrets are redacted before anything is sent to the model.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


EXCLUDE_DIRS = {
    ".git", ".hg", ".svn",
    "node_modules", "bower_components", "vendor",
    "__pycache__", ".venv", "venv", ".tox", ".nox",
    "build", "dist", "out", "target", ".gradle",
    ".cache", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".idea", ".vscode", ".vs",
    "coverage", ".coverage", "htmlcov",
    ".next", ".nuxt", ".parcel-cache",
}

ALLOWED_EXTENSIONS = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".kt", ".kts", ".scala", ".go", ".rs", ".c", ".h",
    ".cpp", ".hpp", ".cc", ".cs", ".rb", ".php", ".swift", ".m",
    ".html", ".htm", ".css", ".scss", ".json", ".toml", ".yaml",
    ".yml", ".xml", ".ini", ".cfg", ".sh", ".bash", ".sql", ".md",
    ".txt", ".log", ".gradle", ".properties", ".env.example",
}

CONFIG_FILENAMES = {
    "pyproject.toml", "package.json", "cargo.toml", "go.mod", "pom.xml",
    "build.gradle", "requirements.txt", "setup.py", "setup.cfg",
    "makefile", "dockerfile", "tox.ini", "pytest.ini",
}

ROOT_MARKERS = [
    ".git", "pyproject.toml", "setup.py", "package.json", "cargo.toml",
    "go.mod", "pom.xml", "build.gradle", ".sln", "makefile", "Makefile",
]

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)[\"']?(?:api[_-]?key|secret|password|passwd|pwd|bearer|token|"
        r"client_secret|access_token|refresh_token)[\"']?\s*[:=]\s*"
        r"[\"']?([^\s\"',}]{4,})"),
    re.compile(r"(?i)(aws_secret_access_key|aws_access_key_id)\s*[:=]\s*['\"]?([^\s'\"]+)"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{20,}|"
        r"github_pat_[A-Za-z0-9_]{20,}|xox[bap]-[A-Za-z0-9-]+)\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(
        r"(?i)\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://"
        r"[^/\s:@]+:([^/\s@]+)@"),
]

MAX_CANDIDATE_FILES = 60
MAX_RELATED_DEPTH = 2


def is_excluded(path: Path) -> bool:
    return any(part in EXCLUDE_DIRS for part in path.parts)


def is_readable_name(path: Path) -> bool:
    if path.suffix.lower() in ALLOWED_EXTENSIONS:
        return True
    return path.name.lower() in CONFIG_FILENAMES


def find_project_root(start: str | Path | None) -> Path | None:
    """Walk up from ``start`` (or CWD) looking for project markers."""
    base = Path(start).resolve() if start else Path.cwd().resolve()
    if base.is_file():
        base = base.parent
    if not base.exists():
        return None
    for candidate in [base, *base.parents]:
        for marker in ROOT_MARKERS:
            if (candidate / marker).exists():
                return candidate
        # *.sln glob (next with a default never raises StopIteration).
        try:
            if next(candidate.glob("*.sln"), None) is not None:
                return candidate
        except OSError:
            pass
    return base if base.is_dir() else None


def resolve_within_root(root: Path, target: str | Path) -> Path | None:
    """Resolve ``target`` and ensure it stays inside ``root``. None if unsafe."""
    try:
        resolved = (root / target).resolve() if not Path(target).is_absolute() \
            else Path(target).resolve()
    except (OSError, RuntimeError):
        return None
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        # Allow the root itself.
        if resolved != root.resolve():
            return None
    return resolved


def redact_secrets(text: str) -> str:
    redacted = text
    for pat in SECRET_PATTERNS:
        redacted = pat.sub(lambda m: m.group(0)[: min(8, len(m.group(0)))] + "…[REDACTED]", redacted)
    return redacted


def safe_read(root: Path, target: str | Path,
              max_bytes: int = 200_000) -> tuple[str | None, str]:
    """Read a file safely. Returns (content_or_None, note)."""
    resolved = resolve_within_root(root, target)
    if resolved is None:
        return None, f"rejected: {target} is outside project root {root}"
    if not resolved.is_file():
        return None, f"not found: {target}"
    if is_excluded(resolved.relative_to(root.resolve())
                   if resolved != root.resolve() else Path(".")):
        return None, f"excluded directory: {target}"
    if not is_readable_name(resolved) and resolved.suffix:
        return None, f"skipped non-text extension: {resolved.suffix}"
    try:
        size = resolved.stat().st_size
    except OSError as e:
        return None, f"unreadable: {e}"
    if size > max_bytes:
        return None, f"too large ({size} bytes > {max_bytes}); skipped"
    try:
        data = resolved.read_bytes()
    except OSError as e:
        return None, f"unreadable: {e}"
    if b"\x00" in data[:8192]:
        return None, "binary file; skipped"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="replace")
    return text, f"ok ({len(text)} chars)"


# --- error extraction -------------------------------------------------------

PY_TB = re.compile(r'File "([^"]+)", line (\d+)(?:, in (\S+))?')
GENERIC_LOC = re.compile(r"([\w\-./\\]+\.(?:py|pyi|js|jsx|ts|tsx|mjs|cjs|java|go|rs|cpp|cc|c|h|hpp|cs|rb|php|swift|kt|kts|scala|m))[:\(](\d+)")
NODE_FRAME = re.compile(
    r"(?m)^\s*at\s+(?:async\s+)?(?:[^\n()]*?\s+\()?"
    r"((?:file://)?[^\s()]+\.(?:[cm]?[jt]sx?|py|rb|go|rs|java|kt|kts|"
    r"cs|php|swift|c|h|cpp|cc|hpp|scala|m)):(\d+)(?::\d+)?\)?\s*$")

ERROR_HEADER = re.compile(
    r"(?im)^(.*?(Error|Exception|Traceback|FAILED|failed|panic|error[:\s]).*)$")
ERROR_MESSAGE = re.compile(
    r"(?i)(?:\b[A-Za-z_$][\w$]*(?:Error|Exception)\b|"
    r"\b(?:panic|fatal|failed|failure|assert\w*|segfault)\b|"
    r"\berror\s+TS\d+\b|\bundefined reference\b)")
SUMMARY_COUNTER = re.compile(r"(?i)^\d+\s+errors?(?:\s+and\s+\d+\s+warnings?)?\.?$")


@dataclass
class StackFrame:
    file: str
    line: int
    func: str | None = None


@dataclass
class ErrorInfo:
    message: str = ""
    frames: list[StackFrame] = field(default_factory=list)
    raw_excerpt: str = ""


def extract_error_info(text: str | None) -> ErrorInfo:
    if not text or not text.strip():
        return ErrorInfo()
    lines = text.strip().splitlines()
    nonempty = [line.strip() for line in lines if line.strip()]

    # Prefer the nearest concrete error line (TypeError/AssertionError/TS error)
    # over trailing summary counters such as "1 error" or prose after a stack.
    message = ""
    for line in reversed(nonempty[-40:]):
        if SUMMARY_COUNTER.match(line):
            continue
        if line.startswith(("File ", "at ", "Traceback (most recent call last)")):
            continue
        if ERROR_MESSAGE.search(line):
            message = line[:1000]
            break
    if not message and nonempty:
        message = nonempty[-1][:1000]
    header = ERROR_HEADER.search(text)
    if header and len(message) < 10:
        message = header.group(1).strip()[:1000]

    frames: list[StackFrame] = []
    seen: set[tuple[str, int]] = set()

    def add_frame(file_name: str, line_no: int, func: str | None = None) -> None:
        if file_name.startswith("file://"):
            file_name = file_name[len("file://"):]
        key = (file_name, line_no)
        if key in seen or len(frames) >= 40:
            return
        seen.add(key)
        frames.append(StackFrame(file=file_name, line=line_no, func=func))

    for m in PY_TB.finditer(text):
        try:
            add_frame(m.group(1), int(m.group(2)), m.group(3))
        except ValueError:
            pass
    if not frames:
        for m in NODE_FRAME.finditer(text):
            try:
                add_frame(m.group(1), int(m.group(2)))
            except ValueError:
                pass
    if not frames:
        for m in GENERIC_LOC.finditer(text):
            try:
                add_frame(m.group(1), int(m.group(2)))
            except ValueError:
                pass
            if len(frames) >= 20:
                break
    tail = "\n".join(lines[-40:])
    return ErrorInfo(message=message, frames=frames, raw_excerpt=tail[-4000:])


# --- candidate file ranking --------------------------------------------------

def list_candidate_files(root: Path, query: str = "",
                         limit: int = MAX_CANDIDATE_FILES) -> list[Path]:
    """Rank project files by filename overlap with the query; bounded walk."""
    tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9_]+", query or "") if len(t) > 2]
    scored: list[tuple[int, float, Path]] = []
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        # Keep walk bounded for huge repos.
        dirnames.sort()
        for fn in filenames:
            p = Path(dirpath) / fn
            try:
                rel = p.relative_to(root)
            except ValueError:
                continue
            if is_excluded(rel) or not is_readable_name(p):
                continue
            try:
                st = p.stat()
                if st.st_size > 500_000:
                    continue
                mtime = st.st_mtime
            except OSError:
                continue
            name = fn.lower()
            score = 0
            for tok in tokens:
                if tok in name:
                    score += 3
                if tok in str(rel).lower():
                    score += 1
            scored.append((score, mtime, p))
            count += 1
            if count > 20_000:
                break
        if count > 20_000:
            break
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [p for _, _, p in scored[:limit]]


IMPORT_PATTERNS = [
    re.compile(r"(?m)^\s*(?:from|import)\s+([\w.]+)"),
    re.compile(r"(?m)^\s*import\s+['\"]([\w./-]+)['\"]"),
    re.compile(r"(?m)(?:import|from)\s+['\"]([\w./@-]+)['\"]"),
    re.compile(r'(?m)require\(\s*[\'"]([\w./-]+)[\'"]\s*\)'),
]


def follow_imports(source: Path, root: Path,
                   max_results: int = 10) -> list[Path]:
    """Best-effort related-file discovery from import statements (depth 1)."""
    try:
        text = source.read_text(encoding="utf-8", errors="replace")[:50_000]
    except OSError:
        return []
    candidates: list[Path] = []
    for pat in IMPORT_PATTERNS:
        for m in pat.finditer(text):
            mod = m.group(1).strip()
            for trial in _module_to_trials(mod, source, root):
                if trial.is_file() and not is_excluded(
                        trial.relative_to(root) if _inside(trial, root) else Path(trial.name)):
                    if trial not in candidates:
                        candidates.append(trial)
                if len(candidates) >= max_results:
                    return candidates
    return candidates


def _inside(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _module_to_trials(mod: str, source: Path, root: Path) -> list[Path]:
    """Candidate files for an import string (relative first, then rooted)."""
    trials: list[Path] = []
    if mod.startswith(("./", "../")):
        # Explicit relative path (JS/TS style): resolve against the importer.
        base = source.parent
        for ext in (".ts", ".tsx", ".js", ".jsx", ".py"):
            trials.append((base / mod).with_suffix(ext))
        return trials
    if mod.startswith("."):
        # Dotted relative import (Python style): resolve against the importer.
        base = source.parent
        rel = mod.lstrip(".").replace(".", "/")
        trials += [base / (rel + ".py"), base / rel / "__init__.py",
                   base / (rel + ".ts"), base / (rel + ".js")]
        return trials
    # Bare module: same-dir first, then root-relative.
    rel = mod.replace(".", "/")
    for base in (source.parent, root):
        for ext in (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java"):
            trials.append(base / (rel + ext))
        trials.append(base / rel / "__init__.py")
    return trials


# --- diagnostics (allowlisted CLI tools only) --------------------------------

@dataclass
class DiagnosticResult:
    tool: str
    ok: bool
    output: str
    skipped_reason: str = ""


def _run(cmd: list[str], cwd: Path, timeout_s: float) -> str:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True,
                              text=True, timeout=timeout_s)
        out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return out[-6000:]
    except subprocess.TimeoutExpired:
        return f"[{cmd[0]} timed out after {timeout_s}s]"
    except Exception as e:
        return f"[{cmd[0]} failed: {e}]"


def collect_diagnostics(root: Path, target_files: list[Path],
                        timeout_s: float = 30.0) -> list[DiagnosticResult]:
    """Run whichever allowlisted tools are installed, concurrently.

    Each tool is an independent, already-installed CLI subprocess: they are
    collected first (still allowlisted, still no project-code execution),
    then started together on a small bounded pool so a slow linter cannot
    serialize the whole diagnostics stage. Results keep the same order as a
    sequential run, and per-tool failures degrade to a skipped note, never
    an exception into the pipeline.
    """
    suffixes = {p.suffix.lower() for p in target_files}

    def have(tool: str) -> bool:
        return shutil.which(tool) is not None

    jobs: list[tuple[str, list[str]]] = []
    # Python: compile-check target files only (no execution).
    if ".py" in suffixes and have("python"):
        for p in target_files[:5]:
            if p.suffix == ".py":
                try:
                    rel = p.relative_to(root)
                except ValueError:
                    continue
                jobs.append((f"py_compile:{rel}",
                             ["python", "-m", "py_compile", str(rel)]))
    if have("ruff"):
        jobs.append(("ruff", ["ruff", "check", "."]))
    if have("mypy") and ".py" in suffixes:
        jobs.append(("mypy", ["mypy", "."]))
    if have("tsc") and suffixes & {".ts", ".tsx", ".js", ".jsx"}:
        jobs.append(("tsc", ["tsc", "--noEmit"]))
    if have("eslint") and suffixes & {".ts", ".tsx", ".js", ".jsx"}:
        jobs.append(("eslint", ["eslint", "."]))
    if (root / "Cargo.toml").exists() and have("cargo"):
        jobs.append(("cargo-check", ["cargo", "check", "--message-format=short"]))
    if (root / "go.mod").exists() and have("go"):
        jobs.append(("go-vet", ["go", "vet", "./..."]))
    if any(root.glob(f) for f in ("*.sln", "*.csproj")) and have("dotnet"):
        jobs.append(("dotnet-build", ["dotnet", "build", "--nologo", "-v", "q"]))
    if not jobs:
        return [DiagnosticResult(
            tool="none", ok=True, output="",
            skipped_reason="No supported linter/compiler found on PATH; skipped diagnostics.")]

    def _guarded(job: tuple[str, list[str]]) -> DiagnosticResult:
        tool, cmd = job
        try:
            return DiagnosticResult(tool=tool, ok=True, output=_run(cmd, root, timeout_s))
        except Exception as e:  # never let one tool break the batch
            return DiagnosticResult(tool=tool, ok=False, output="",
                                    skipped_reason=f"failed: {e}")

    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, len(jobs)),
                                thread_name_prefix="trace-diag") as ex:
            results = list(ex.map(_guarded, jobs))
    except Exception:
        results = [_guarded(job) for job in jobs]
    return results


# --- model context bundle ----------------------------------------------------

def build_model_context(*,
                        request_text: str,
                        error: ErrorInfo,
                        files: list[tuple[Path, str]],
                        diagnostics: list[DiagnosticResult],
                        local_summary: str,
                        budget_chars: int = 24_000) -> str:
    """Assemble a minimised, secrets-redacted evidence bundle for the model."""
    try:
        budget = max(0, int(budget_chars))
    except (TypeError, ValueError):
        budget = 24_000
    if budget <= 0:
        return ""
    sep = "\n\n---\n\n"
    parts: list[str] = [f"USER REQUEST:\n{request_text[:2000]}"]
    if error.message:
        parts.append(f"ERROR MESSAGE:\n{error.message[:2000]}")
    if error.raw_excerpt:
        parts.append(f"ERROR EXCERPT (tail):\n{error.raw_excerpt[:3000]}")
    if local_summary:
        parts.append(f"LOCAL CONTEXT:\n{local_summary[:1500]}")
    diag_text = "\n\n".join(
        f"[{d.tool}]\n{(d.output or d.skipped_reason)[:2000]}" for d in diagnostics)
    if diag_text:
        parts.append(f"DIAGNOSTICS:\n{diag_text[:4000]}")
    used = sum(len(p) for p in parts) + len(sep) * max(0, len(parts) - 1)
    omitted = False
    for path, content in files:
        header = f"FILE: {path}\n"
        join_cost = len(sep) if parts else 0
        room = budget - used - join_cost - len(header)
        if room <= 0:
            omitted = True
            break
        if len(content) > room:
            suffix = "\n…[truncated to fit context budget]"
            snippet = (content[:room - len(suffix)] + suffix
                       if room > len(suffix) else content[:room])
        else:
            snippet = content
        parts.append(header + snippet)
        used += join_cost + len(header) + len(snippet)
    if omitted:
        marker = "…[file budget exhausted; remaining files omitted]"
        join_cost = len(sep) if parts else 0
        if used + join_cost + len(marker) <= budget:
            parts.append(marker)
    bundle = sep.join(parts)
    return redact_secrets(bundle[:budget])
