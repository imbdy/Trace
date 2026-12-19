"""Safe file fixing: apply a verified unified diff to the project on disk.

Safety contract (mirrors project_inspector / validator):

- Only files inside the detected project ``root`` are ever touched.
  Anything escaping the root is skipped with a warning, never written.
- Only diffs whose old-side (context + removed lines) matches the real file
  are applied. Unverified hunks are skipped, never force-applied.
- Every overwritten file gets a ``<name>.trace-bak`` backup first (unless
  ``create_backup=False``), written atomically (temp file + ``os.replace``).
  The backup is never allowed to destroy the true original: before writing
  an existing ``.trace-bak``, the previous backup is rotated once into
  ``<name>.trace-bak-1`` (which itself is then permanent), so repeated fixes
  keep both the previous version AND the file's very first backed-up state.
- The fixer does not silently transcode files: line endings and encoding of
  each file are detected and preserved (CRLF stays CRLF; a non-UTF-8 file is
  round-tripped byte-for-byte via latin-1 instead of being rewritten with
  U+FFFD replacement characters).
- ``dry_run=True`` verifies without writing anything.
- Never raises into the caller: all failures become warnings.

Layering: imports only ``project_inspector`` (root/excludes), ``validator``
(diff parsing + grounding) and ``schemas`` types. Never touches the model,
the server, or any UI code.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .project_inspector import is_excluded, resolve_within_root
from .validator import _old_side_matches, _parse_diff_hunks


@dataclass
class FixResult:
    ok: bool = False
    applied: bool = False
    dry_run: bool = False
    applied_files: list[str] = field(default_factory=list)
    backup_paths: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "applied": self.applied,
            "dry_run": self.dry_run,
            "applied_files": list(self.applied_files),
            "backup_paths": list(self.backup_paths),
            "skipped": list(self.skipped),
            "warnings": list(self.warnings),
        }


def _decode_text(data: bytes) -> tuple[list[str], bool, str, str]:
    enc = "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"
    try:
        raw = data.decode(enc)
    except UnicodeDecodeError:
        # latin-1 maps every byte; encode->decode round-trips losslessly.
        enc = "latin-1"
        raw = data.decode(enc)
    ends = raw.endswith("\n")
    return raw.splitlines(), ends, ("\r\n" if b"\r\n" in data else "\n"), enc


def _read_text(path: Path) -> tuple[list[str], bool, str, str]:
    """Return (lines, ends_with_newline, line_ending, encoding).

    Preserves the file's own format instead of silently transcoding it:
    - encoding is UTF-8, UTF-8 with BOM, or (lossless byte round-trip)
      latin-1 for non-standard-UTF-8 files — never ``errors="replace"``,
      which permanently turned unknown bytes into U+FFFD on save;
    - ``line_ending`` is "\n" or "\r\n", detected from the raw bytes, so a
      CRLF file does not come back with rewritten endings.
    Never raises (caller handles).
    """
    return _decode_text(path.read_bytes())


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` through a uniquely created sibling temp file."""
    try:
        existing_mode = os.stat(path).st_mode & 0o7777
    except OSError:
        existing_mode = None
    fd = -1
    tmp: Path | None = None
    replaced = False
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".trace-tmp",
            dir=str(path.parent))
        tmp = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
        if existing_mode is not None:
            try:
                os.chmod(tmp, existing_mode)
            except OSError:
                pass
        os.replace(tmp, path)
        replaced = True
    finally:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None and not replaced:
            try:
                tmp.unlink()
            except OSError:
                pass


def _restore_backup_state(bak: Path, had_bak: bool, prev_bak: bytes | None,
                          bak1: Path, had_bak1: bool) -> None:
    """Best-effort undo of one backup write/rotation during a failed patch."""
    try:
        if had_bak and prev_bak is not None:
            _atomic_write_bytes(bak, prev_bak)
        elif not had_bak and bak.exists():
            bak.unlink()
        if had_bak and not had_bak1 and bak1.exists():
            bak1.unlink()
    except OSError:
        pass


def _read_lines(path: Path) -> tuple[list[str], bool]:
    """Return (lines, ends_with_newline). Never raises (caller handles)."""
    lines, ends, _eol, _enc = _read_text(path)
    return lines, ends


def _backup_path(path: Path) -> Path:
    return path.parent / (path.name + ".trace-bak")


def _rotate_backup_once(bak: Path) -> None:
    """Preserve the true original across repeated fixes.

    ``<name>.trace-bak`` is the file's state as of the MOST RECENT fix. The
    very first backup ever taken is moved into ``<name>.trace-bak-1`` and
    that slot is never overwritten afterwards, so the original survives any
    number of later fix/undo cycles. Best effort: rotation failure only
    means the current backup is overwritten (previous behaviour).
    """
    prev = Path(str(bak) + "-1")
    try:
        if bak.exists() and not prev.exists():
            os.replace(bak, prev)
    except OSError:
        pass  # rotation is best-effort; the overwrite below still works


def apply_unified_diff(
    root: Path | None,
    diff: str | None,
    *,
    dry_run: bool = False,
    create_backup: bool = True,
) -> FixResult:
    """Apply ``diff`` to files under ``root``. Never raises."""
    res = FixResult(dry_run=bool(dry_run))
    if root is None:
        res.warnings.append("No project root: refusing to edit files.")
        return res
    if not diff or not diff.strip():
        res.warnings.append("No diff to apply.")
        return res
    try:
        hunks = _parse_diff_hunks(diff)
    except Exception:
        res.warnings.append("Could not parse the diff; nothing was changed.")
        return res
    if not hunks:
        res.warnings.append("No applicable hunks found in the diff.")
        return res

    # Group hunks per target file, preserving order.
    by_file: dict[str, list[dict]] = {}
    for h in hunks:
        path = (h.get("path") or "").strip()
        if not path or path == "/dev/null":
            res.skipped.append(path or "(no path)")
            continue
        by_file.setdefault(path, []).append(h)

    if not by_file:
        res.warnings.append("Diff targets no real files; nothing was changed.")
        return res

    # Preflight the entire patch before editing the first file. A stale
    # second file must not leave a half-applied fix or rotate a good backup.
    # The write pass still checks each file at the point of use.
    if not dry_run:
        check = apply_unified_diff(root, diff, dry_run=True)
        if not check.ok:
            res.skipped = check.skipped
            res.warnings = check.warnings or ["Could not verify every file."]
            return res

    try:
        resolved_root = root.resolve()
    except OSError:
        res.warnings.append(f"Project root is unreadable: {root}")
        return res

    overall_ok = True
    rollback: list[dict] = []
    for rel, file_hunks in by_file.items():
        resolved = resolve_within_root(root, rel)
        if resolved is None:
            overall_ok = False
            msg = f"Refused to edit {rel}: outside project root."
            res.warnings.append(msg)
            res.skipped.append(rel)
            continue
        try:
            rel_to_root = resolved.relative_to(resolved_root)
        except ValueError:
            if resolved != resolved_root:
                overall_ok = False
                res.warnings.append(f"Refused to edit {rel}: outside project root.")
                res.skipped.append(rel)
                continue
            rel_to_root = Path(".")
        if is_excluded(rel_to_root):
            overall_ok = False
            res.warnings.append(f"Refused to edit {rel}: excluded directory.")
            res.skipped.append(rel)
            continue

        exists = resolved.is_file()
        if not exists and any(h.get("old") for h in file_hunks):
            # Hunks expect existing content but the file is missing.
            overall_ok = False
            res.warnings.append(f"Could not verify {rel}: file not found.")
            res.skipped.append(rel)
            continue

        # Verify every hunk's old-side against disk before touching anything.
        file_ok = True
        for h in file_hunks:
            old = h.get("old") or []
            start = int(h.get("old_start") or 0)
            if not old:
                continue  # pure insertion: line anchor checked below
            if start < 1 or not _old_side_matches(root, rel, start, old):
                file_ok = False
                break
        if not file_ok:
            overall_ok = False
            res.warnings.append(
                f"The suggested fix could not be verified against {rel} "
                "and was not applied.")
            res.skipped.append(rel)
            continue
        # Pure-insertion anchors: start must be within [1, len+1].
        if exists:
            try:
                current, _ = _read_lines(resolved)
            except OSError as e:
                overall_ok = False
                res.warnings.append(f"Could not read {rel}: {e}")
                res.skipped.append(rel)
                continue
            for h in file_hunks:
                if not (h.get("old") or []):
                    start = int(h.get("old_start") or 0)
                    if start < 1 or start > len(current) + 1:
                        file_ok = False
                        break
            if not file_ok:
                overall_ok = False
                res.warnings.append(
                    f"The suggested fix could not be verified against {rel} "
                    "and was not applied.")
                res.skipped.append(rel)
                continue

        if res.dry_run:
            res.applied_files.append(rel)
            continue

        try:
            original_bytes = resolved.read_bytes() if exists else None
            if exists:
                lines, ends_nl, eol, enc = _decode_text(original_bytes)
            else:
                # Brand-new file: plain UTF-8, platform-neutral LF.
                lines, ends_nl, eol, enc = [], True, "\n", "utf-8"
            # Apply bottom-up so earlier line numbers stay valid.
            ordered = sorted(file_hunks,
                             key=lambda h: int(h.get("old_start") or 0),
                             reverse=True)
            for h in ordered:
                old = h.get("old") or []
                new = h.get("new") or []
                start = int(h.get("old_start") or 0)
                idx = max(0, start - 1)
                if not old:
                    # Pure insertion before line ``start`` (start may be len+1).
                    idx = min(max(0, start - 1), len(lines))
                    lines[idx:idx] = list(new)
                else:
                    lines[idx:idx + len(old)] = list(new)
            # Re-join with the file's OWN line ending, not a bolted-on LF.
            text = eol.join(lines) + (eol if (lines and ends_nl) else "")
            bak: Path | None = None
            had_bak = had_bak1 = False
            prev_bak: bytes | None = None
            bak1 = Path("")
            if create_backup and exists:
                bak = _backup_path(resolved)
                bak1 = Path(str(bak) + "-1")
                had_bak = bak.exists()
                had_bak1 = bak1.exists()
                prev_bak = bak.read_bytes() if had_bak else None
                try:
                    _rotate_backup_once(bak)
                    _atomic_write_bytes(bak, original_bytes or b"")
                    res.backup_paths.append(str(bak))
                except OSError as e:
                    if bak is not None:
                        _restore_backup_state(bak, had_bak, prev_bak,
                                              bak1, had_bak1)
                    overall_ok = False
                    res.warnings.append(f"Backup failed for {rel}: {e}")
                    res.skipped.append(rel)
                    continue
            if not exists:
                try:
                    resolved.parent.mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    if bak is not None:
                        _restore_backup_state(bak, had_bak, prev_bak,
                                              bak1, had_bak1)
                        if str(bak) in res.backup_paths:
                            res.backup_paths.remove(str(bak))
                    overall_ok = False
                    res.warnings.append(f"Could not create {rel}: {e}")
                    res.skipped.append(rel)
                    continue
            try:
                # Save in the file's ORIGINAL encoding (and BOM state), so a
                # fix never silently rewrites a whole file's bytes.
                _atomic_write_bytes(resolved, text.encode(enc))
            except OSError:
                if bak is not None:
                    _restore_backup_state(bak, had_bak, prev_bak,
                                          bak1, had_bak1)
                    if str(bak) in res.backup_paths:
                        res.backup_paths.remove(str(bak))
                raise
            res.applied_files.append(rel)
            rollback.append({
                "rel": rel, "path": resolved, "original": original_bytes,
                "backup": bak, "had_bak": had_bak, "prev_bak": prev_bak,
                "bak1": bak1, "had_bak1": had_bak1,
            })
        except OSError as e:
            overall_ok = False
            res.warnings.append(f"Could not write {rel}: {e}")
            res.skipped.append(rel)
        except Exception as e:  # pragma: no cover - defensive
            overall_ok = False
            res.warnings.append(f"Could not apply fix to {rel}: {e}")
            res.skipped.append(rel)

    if not overall_ok and rollback:
        failed_rollbacks: list[str] = []
        for item in reversed(rollback):
            rel = item["rel"]
            restored = False
            try:
                if item["original"] is None:
                    if item["path"].exists():
                        item["path"].unlink()
                else:
                    _atomic_write_bytes(item["path"], item["original"])
                restored = True
            except OSError:
                failed_rollbacks.append(rel)
            if restored:
                if item["backup"] is not None:
                    _restore_backup_state(
                        item["backup"], item["had_bak"], item["prev_bak"],
                        item["bak1"], item["had_bak1"])
                if rel in res.applied_files:
                    res.applied_files.remove(rel)
                if item["backup"] is not None:
                    bak_str = str(item["backup"])
                    if bak_str in res.backup_paths:
                        res.backup_paths.remove(bak_str)
        if failed_rollbacks:
            res.warnings.append(
                "Rollback incomplete for "
                f"{len(failed_rollbacks)} file(s) "
                f"({', '.join(failed_rollbacks)}); files listed in "
                "applied_files may remain modified and recovery backups "
                "were preserved where available.")
        else:
            res.warnings.append(
                f"Rolled back {len(rollback)} file(s) after a later patch failure.")

    res.ok = overall_ok and not res.skipped and bool(res.applied_files)
    res.applied = res.ok and not res.dry_run
    return res


def apply_report_fix(
    root: Path | None,
    report: dict,
    *,
    dry_run: bool = False,
    create_backup: bool = True,
) -> FixResult:
    """Apply ``report['recommended_fix']['diff']``. Never raises."""
    try:
        fix = (report or {}).get("recommended_fix") or {}
        diff = fix.get("diff") if isinstance(fix, dict) else None
    except Exception:
        diff = None
    if not diff:
        res = FixResult(dry_run=bool(dry_run))
        res.warnings.append("Report has no fix diff to apply.")
        return res
    return apply_unified_diff(root, diff, dry_run=dry_run,
                              create_backup=create_backup)


# -- backup lifecycle (explicit, never automatic) ---------------------------

_BACKUP_SUFFIXES = (".trace-bak-1", ".trace-bak")


def _is_backup_name(name: str) -> bool:
    return name.endswith(".trace-bak") or name.endswith(".trace-bak-1")


def list_backups(root: Path | None) -> list[str]:
    """Return project-relative paths of Trace backup files under ``root``.

    Read-only and scoped to the project root; excluded directories are
    skipped. Never raises.
    """
    if root is None:
        return []
    try:
        resolved_root = root.resolve()
    except OSError:
        return []
    found: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(resolved_root):
            # Prune excluded dirs in-place so we never descend into them.
            try:
                rel_dir = Path(dirpath).resolve().relative_to(resolved_root)
            except ValueError:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if not is_excluded(rel_dir / d)]
            if is_excluded(rel_dir):
                continue
            for name in filenames:
                if not _is_backup_name(name):
                    continue
                full = Path(dirpath) / name
                try:
                    rel = full.resolve().relative_to(resolved_root)
                except (ValueError, OSError):
                    continue
                found.append(rel.as_posix())
    except OSError:
        return sorted(found)
    found.sort()
    return found


def cleanup_backups(root: Path | None, *, dry_run: bool = True) -> dict:
    """List or remove Trace backup files under ``root`` (explicit action).

    Only files whose names end with ``.trace-bak`` / ``.trace-bak-1`` inside
    the project root are ever removed — originals and unrelated files are
    never touched. ``dry_run`` defaults to True so nothing is deleted unless
    the caller explicitly requests it. Never raises.
    """
    if root is None:
        return {"ok": False, "dry_run": bool(dry_run), "backups": [],
                "removed": [], "warnings": ["No project root provided."]}
    try:
        resolved_root = root.resolve()
    except OSError:
        return {"ok": False, "dry_run": bool(dry_run), "backups": [],
                "removed": [], "warnings": [f"Project root is unreadable: {root}"]}
    backups = list_backups(root)
    result = {"ok": True, "dry_run": bool(dry_run), "backups": backups,
              "removed": [], "warnings": []}
    if dry_run:
        return result
    for rel in backups:
        resolved = resolve_within_root(root, rel)
        if resolved is None or not _is_backup_name(resolved.name):
            result["warnings"].append(f"Skipped {rel}: refused as unsafe.")
            continue
        try:
            # Re-confirm confinement after resolution (defense in depth).
            resolved.resolve().relative_to(resolved_root)
        except (ValueError, OSError):
            result["warnings"].append(f"Skipped {rel}: outside project root.")
            continue
        try:
            if resolved.is_file():
                resolved.unlink()
                result["removed"].append(rel)
        except OSError as e:
            result["ok"] = False
            result["warnings"].append(f"Could not remove {rel}: {e}")
    return result
