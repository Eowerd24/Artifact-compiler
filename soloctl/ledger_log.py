"""`soloctl log`: a read-only view of the v1 ledger
(docs/soloctl-log.md; the writer is `ledger_v1.py`, the format
docs/soloctl-ledger-v1.md §1).

Reads `library/ledger/YYYY-MM.jsonl` in file-name order and each file in
append order: the order the writer recorded, which is the history. Entries
are never re-sorted by timestamp. Only the v1 ledger is read; the frozen
`events.jsonl` import lines and the `ucc.event` stream are separate files.

Every line must be a v1 entry. One that isn't (a torn write, a hand edit)
is refused with its file and line number (`LedgerReadError`), never
skipped: an audit view that drops lines quietly would misreport the
history. Reading writes nothing and needs no actor ID.

Contract-free: stdlib plus soloctl's library and error modules.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .config import SoloctlConfig
from .errors import InvalidFilterError, LedgerReadError, UnknownArtifactError
from .ledger_v1 import SCHEMA_VERSION, VALID_STATUS
from .library.paths import LibraryPaths
from .library.refs import REF_RX, parse_artifact_arg, require_library

__all__ = ["LogFilters", "LogEntry", "LogResult", "STATUSES", "parse_bound",
           "check_filters", "parse_line", "entry_refs", "entry_matches",
           "read_ledger", "read_log"]

STATUSES: tuple[str, ...] = tuple(sorted(VALID_STATUS))
_FILE_RX = re.compile(r"^\d{4}-\d{2}\.jsonl$")
_DATE_RX = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STATE_PATH_RX = re.compile(
    r"^artifacts/(?:drafts|approved|revoked|superseded)/(.+)$")


@dataclass(frozen=True)
class LogFilters:
    action: str | None = None       # exact, or a dotted prefix: `lib.tag`
    artifact: str | None = None     # a <kind>/<filename> ref
    target: str | None = None       # an exact `target` value
    status: str | None = None
    since: date | datetime | None = None   # inclusive
    until: date | datetime | None = None   # inclusive


@dataclass(frozen=True)
class LogEntry:
    file: str                       # e.g. "2026-11.jsonl"
    line: int                       # 1-based
    entry: dict[str, Any]


@dataclass(frozen=True)
class LogResult:
    entries: tuple[LogEntry, ...]   # the shown entries, oldest first
    matched: int                    # entries that matched before --limit

    def as_dict(self) -> dict[str, Any]:
        return {"entries": [e.entry for e in self.entries], "matched": self.matched}


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------
def parse_bound(what: str, value: str) -> date | datetime:
    """A `--since`/`--until` value: `YYYY-MM-DD` (compared with the date the
    entry's own `ts` carries) or an ISO timestamp with a UTC offset."""
    if _DATE_RX.match(value):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise InvalidFilterError(f"bad --{what} date {value!r}: {exc}") from exc
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidFilterError(
            f"bad --{what} value {value!r}: give YYYY-MM-DD or an ISO timestamp "
            f"with an offset, e.g. 2026-11-30T14:00:00+01:00") from exc
    if moment.tzinfo is None:
        raise InvalidFilterError(
            f"--{what} {value!r} has no UTC offset, so it's ambiguous; add one "
            f"(e.g. +01:00 or Z) or give a date")
    return moment


def check_filters(filters: LogFilters) -> LogFilters:
    if filters.status is not None and filters.status not in STATUSES:
        raise InvalidFilterError(
            f"unknown status {filters.status!r}: use one of {', '.join(STATUSES)}")
    for what, value in (("action", filters.action), ("target", filters.target)):
        if value is not None and not value.strip():
            raise InvalidFilterError(f"empty --{what} value")
    if filters.artifact is not None and not REF_RX.match(filters.artifact):
        raise InvalidFilterError(f"--artifact {filters.artifact!r} isn't a <kind>/<filename> ref")
    s, u = filters.since, filters.until
    if s is not None and u is not None and type(s) is type(u) and s > u:   # type: ignore[operator]
        raise InvalidFilterError("--since is after --until, so nothing can match")
    return filters


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def _bad(file: Path, line: int, why: str) -> LedgerReadError:
    return LedgerReadError(
        f"{file}:{line}: not a v1 ledger entry ({why}). The ledger is "
        f"append-only and nothing was skipped; inspect that line by hand")


def parse_line(file: Path, line: int, text: str) -> dict[str, Any]:
    """One ledger line as a checked v1 entry."""
    try:
        entry = json.loads(text)
    except ValueError as exc:
        raise _bad(file, line, f"not JSON: {exc}") from exc
    if not isinstance(entry, dict):
        raise _bad(file, line, "not a JSON object")
    if entry.get("v") != SCHEMA_VERSION:
        raise _bad(file, line, f"v is {entry.get('v')!r}, this soloctl reads v1")
    for key in ("id", "ts", "actor", "action", "target", "status"):
        if not isinstance(entry.get(key), str) or not entry[key]:
            raise _bad(file, line, f"`{key}` must be a non-empty string")
    if entry["status"] not in VALID_STATUS:
        raise _bad(file, line, f"unknown status {entry['status']!r}")
    try:
        ts = datetime.fromisoformat(entry["ts"])
    except ValueError as exc:
        raise _bad(file, line, f"`ts` isn't an ISO timestamp: {exc}") from exc
    if ts.tzinfo is None:
        raise _bad(file, line, "`ts` has no UTC offset")
    artifacts = entry.get("artifacts", [])
    if not isinstance(artifacts, list) or not all(isinstance(a, str) for a in artifacts):
        raise _bad(file, line, "`artifacts` must be a list of strings")
    if "exit" in entry and (not isinstance(entry["exit"], int)
                            or isinstance(entry["exit"], bool)):
        raise _bad(file, line, "`exit` must be an integer")
    return entry


def read_ledger(paths: LibraryPaths) -> Iterator[LogEntry]:
    """Every entry, in file-name then line order. Files not named
    `YYYY-MM.jsonl` aren't ledger files and are ignored."""
    folder = paths.ledger_dir
    if not folder.is_dir():
        return
    for file in sorted(p for p in folder.iterdir() if _FILE_RX.match(p.name)):
        try:
            text = file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerReadError(f"cannot read {file}: {exc}") from exc
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()                  # the final newline
        for n, line in enumerate(lines, start=1):
            yield LogEntry(file.name, n, parse_line(file, n, line))


def entry_refs(entry: dict[str, Any]) -> set[str]:
    """The artifact refs an entry names: its `artifact:` target and its
    `artifacts` list (refs, or library paths under a state folder, which
    compile writes)."""
    refs: set[str] = set()
    target = entry["target"]
    if target.startswith("artifact:"):
        refs.add(target.removeprefix("artifact:"))
    for item in entry.get("artifacts", []):
        m = _STATE_PATH_RX.match(item)
        ref = m.group(1) if m else item
        if REF_RX.match(ref):
            refs.add(ref)
    return refs


def _within(entry: dict[str, Any], since: Any, until: Any) -> bool:
    ts = datetime.fromisoformat(entry["ts"])
    for bound, after in ((since, True), (until, False)):
        if bound is None:
            continue
        if isinstance(bound, datetime):
            ok = ts >= bound if after else ts <= bound
        else:
            day = date.fromisoformat(entry["ts"][:10])
            ok = day >= bound if after else day <= bound
        if not ok:
            return False
    return True


def entry_matches(entry: dict[str, Any], f: LogFilters) -> bool:
    action = entry["action"]
    if f.action is not None and not (action == f.action or action.startswith(f.action + ".")):
        return False
    if f.status is not None and entry["status"] != f.status:
        return False
    if f.target is not None and entry["target"] != f.target:
        return False
    if f.artifact is not None and f.artifact not in entry_refs(entry):
        return False
    return _within(entry, f.since, f.until)


def read_log(config: SoloctlConfig, filters: LogFilters = LogFilters(), *,
             limit: int | None = None, artifact_arg: str | None = None) -> LogResult:
    """The matching entries, oldest first; with `limit`, only the most
    recent `limit` of them. `artifact_arg` is a user-typed artifact (ref or
    library path), normalized into `filters.artifact`."""
    if limit is not None and limit < 0:
        raise InvalidFilterError("--limit must be 0 (all) or more")
    paths = LibraryPaths(config.library_root)
    if artifact_arg is not None:
        try:
            ref = parse_artifact_arg(paths, artifact_arg)
        except UnknownArtifactError as exc:    # a bad form; the file needn't exist
            raise InvalidFilterError(str(exc)) from exc
        filters = LogFilters(filters.action, ref, filters.target, filters.status,
                             filters.since, filters.until)
    check_filters(filters)
    require_library(paths)
    matched = [e for e in read_ledger(paths) if entry_matches(e.entry, filters)]
    shown: Sequence[LogEntry] = matched[-limit:] if limit else matched
    return LogResult(tuple(shown), len(matched))
