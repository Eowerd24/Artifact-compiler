"""The v1 legacy ledger writer (roadmap step 23, docs/soloctl-ledger-v1.md §1).

Rebuilt from the reference writer, the prototype `soloctl/ledger.py` in
`soloctl-0.1.0.tar.gz` ("Schema contract: LEDGER_SCHEMA.md v1", shared with
nodepanel). Where docs/soloctl-ledger-v1.md and that writer disagree about
the envelope, the writer wins; this module emits exactly its envelope:

    {"v": 1, "id": <bare ULID>, "ts": <local, ms, numeric offset>,
     "tool": "soloctl", "actor": ..., "action": ..., "target": ...,
     "params": {...}, "status": ...,
     ["exit"], ["duration_s"], ["artifacts"], ["links"], ["note"]}

The writer's invariants, kept:
  - append-only: `library/ledger/YYYY-MM.jsonl`, rotated by the entry's own
    timestamp, opened O_APPEND, one `write()` per entry, then `fsync`;
  - scrub-before-write: `params`, `links` and `note` go through the
    library's scrub patterns (the same table the secret refusal uses);
  - metadata, not content: `params` is capped at 4 KB after scrubbing
    (oversize becomes `{"_truncated": true, ...}`), and a serialized entry
    over 8 KB is replaced by the writer's minimal `ledger.error` entry
    (`params.reason = "entry_too_large"`) — that records the event, it is
    not a way to drop one;
  - the directory is created 0750 and each file 0640.

**One deliberate difference** (spec §1, §6): the prototype's `write()`
catches every exception and never raises. This one raises
`LedgerWriteError` on any I/O failure and `LedgerError` on an invalid
entry, per the project rule against broad exception swallowing; the edge
turns a failed append into exit 10.

Contract-free (no `ucc_contracts`), so `library/repository.py` can use
`new_ulid` for the instance ID without crossing the edge.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import LedgerError, LedgerWriteError
from .ledger import scrub_obj, scrub_text

SCHEMA_VERSION = 1
TOOL = "soloctl"

MAX_ENTRY_BYTES = 8 * 1024
MAX_PARAMS_BYTES = 4 * 1024
MAX_NOTE_CHARS = 1024

VALID_STATUS = frozenset({"ok", "fail", "denied", "error", "partial"})

DIR_MODE = 0o750
FILE_MODE = 0o640

Patterns = list[tuple[str, re.Pattern[str]]]

# ---------------------------------------------------------------------------
# ULID (Crockford base32: 48-bit millisecond time + 80-bit randomness), the
# reference writer's form: bare, 26 characters, monotonic within a process
# for entries sharing a millisecond.
# ---------------------------------------------------------------------------
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ULID_RX = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_ulid_lock = threading.Lock()
_last_ms = -1
_last_rand = 0


def _encode_crockford(value: int, length: int) -> str:
    out = bytearray(length)
    for i in range(length - 1, -1, -1):
        out[i] = ord(_CROCKFORD[value & 0x1F])
        value >>= 5
    return out.decode("ascii")


def new_ulid(now_ms: int | None = None) -> str:
    """A 26-character, lexicographically sortable ULID."""
    global _last_ms, _last_rand
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    with _ulid_lock:
        if ms == _last_ms:
            _last_rand = (_last_rand + 1) & ((1 << 80) - 1)
        else:
            _last_ms = ms
            _last_rand = secrets.randbits(80)
        rand = _last_rand
    return _encode_crockford(ms, 10) + _encode_crockford(rand, 16)


def local_now_iso() -> str:
    """Local time with a numeric offset, millisecond precision (v1 `ts`)."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class LedgerWriter:
    """Append-only v1 ledger writer for one library.

        writer = LedgerWriter(paths.ledger_dir, patterns)
        entry_id = writer.write(actor="human:act_…", action="lib.compile",
                                target="transcript:transcripts/…", status="ok",
                                params={"drafts": 3}, links={...})
    """

    def __init__(self, ledger_dir: Path, patterns: Patterns, *,
                 fsync: bool = True) -> None:
        self.ledger_dir = ledger_dir
        self.patterns = patterns
        self.fsync = fsync

    # -- public -------------------------------------------------------------
    def write(self, *, actor: str, action: str, target: str, status: str,
              params: Mapping[str, Any] | None = None,
              exit_code: int | None = None,
              duration_s: float | None = None,
              artifacts: Iterable[str] | None = None,
              links: Mapping[str, Any] | None = None,
              note: str = "") -> str:
        """Append one entry and return its id. Raises `LedgerError` for an
        invalid entry and `LedgerWriteError` if the append fails."""
        ts = local_now_iso()
        entry_id = new_ulid()
        entry = self.build(entry_id=entry_id, ts=ts, actor=actor, action=action,
                           target=target, status=status, params=params,
                           exit_code=exit_code, duration_s=duration_s,
                           artifacts=artifacts, links=links, note=note)
        data = (_dumps(entry) + "\n").encode("utf-8")
        if len(data) > MAX_ENTRY_BYTES:
            data = self.fallback(entry_id, ts, action, target, reason="entry_too_large")
        self._append(self.ledger_dir / f"{ts[:7]}.jsonl", data)
        return entry_id

    def build(self, *, entry_id: str, ts: str, actor: str, action: str,
              target: str, status: str,
              params: Mapping[str, Any] | None = None,
              exit_code: int | None = None,
              duration_s: float | None = None,
              artifacts: Iterable[str] | None = None,
              links: Mapping[str, Any] | None = None,
              note: str = "") -> dict[str, Any]:
        """The v1 envelope, scrubbed and capped (no I/O)."""
        if status not in VALID_STATUS:
            # The prototype rewrites an invalid status to "error"; a strict
            # writer refuses instead (it's an edge bug, not an outcome).
            raise LedgerError(
                f"ledger status {status!r} isn't one of {sorted(VALID_STATUS)}; "
                f"nothing was appended")
        for name, value in (("actor", actor), ("action", action), ("target", target)):
            if not isinstance(value, str) or not value:
                raise LedgerError(f"ledger {name} must be a non-empty string, got {value!r}")

        scrubbed = scrub_obj(dict(params or {}), self.patterns)
        if len(_dumps(scrubbed).encode("utf-8")) > MAX_PARAMS_BYTES:
            scrubbed = {"_truncated": True, "_note": "params exceeded 4KB; see artifacts"}

        entry: dict[str, Any] = {
            "v": SCHEMA_VERSION,
            "id": entry_id,
            "ts": ts,
            "tool": TOOL,
            "actor": actor,
            "action": action,
            "target": target,
            "params": scrubbed,
            "status": status,
        }
        if exit_code is not None:
            entry["exit"] = int(exit_code)
        if duration_s is not None:
            entry["duration_s"] = round(float(duration_s), 3)
        listed = list(artifacts or ())
        if listed:
            entry["artifacts"] = scrub_obj(listed, self.patterns)
        if links:
            entry["links"] = scrub_obj(dict(links), self.patterns)
        clean_note = scrub_text(note, self.patterns)[:MAX_NOTE_CHARS]
        if clean_note:
            entry["note"] = clean_note
        return entry

    @staticmethod
    def fallback(entry_id: str, ts: str, action: str, target: str, *,
                 reason: str) -> bytes:
        """The reference writer's minimal, always-serializable entry."""
        obj = {
            "v": SCHEMA_VERSION, "id": entry_id, "ts": ts, "tool": TOOL,
            "actor": "system", "action": "ledger.error", "target": target,
            "params": {"reason": str(reason)[:200], "for_action": action},
            "status": "error",
        }
        return (_dumps(obj) + "\n").encode("utf-8")

    # -- internals ------------------------------------------------------------
    def _ensure_dir(self) -> None:
        if self.ledger_dir.is_dir():
            return
        try:
            self.ledger_dir.mkdir(parents=True, mode=DIR_MODE)
            os.chmod(self.ledger_dir, DIR_MODE)      # mkdir's mode is umask-filtered
        except FileExistsError:
            if not self.ledger_dir.is_dir():
                raise LedgerWriteError(
                    f"cannot create the ledger directory {self.ledger_dir}: a file "
                    f"is in the way; move it and re-run") from None
        except OSError as exc:
            raise LedgerWriteError(
                f"cannot create the ledger directory {self.ledger_dir}: {exc}") from exc

    def _append(self, path: Path, data: bytes) -> None:
        """One `write()` on an O_APPEND descriptor, then `fsync`. A new
        file is created 0640 (fchmod: open's mode is umask-filtered)."""
        self._ensure_dir()
        try:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL,
                             FILE_MODE)
                created = True
            except FileExistsError:
                fd = os.open(path, os.O_WRONLY | os.O_APPEND)
                created = False
        except OSError as exc:
            raise LedgerWriteError(f"cannot open the ledger file {path}: {exc}") from exc
        try:
            if created:
                os.fchmod(fd, FILE_MODE)
            written = os.write(fd, data)
            if written != len(data):
                raise LedgerWriteError(
                    f"short write to the ledger file {path}: {written} of "
                    f"{len(data)} bytes")
            if self.fsync:
                os.fsync(fd)
        except OSError as exc:
            raise LedgerWriteError(f"cannot append to the ledger file {path}: {exc}") from exc
        finally:
            os.close(fd)
