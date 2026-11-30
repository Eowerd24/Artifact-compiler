"""Dual-write audit at the edge (roadmap step 23, docs/soloctl-ledger-v1.md).

Every soloctl command run that changes something or is refused leaves two
traces, written **after** the change once the outcome is known (§6):

1. the command's `ucc.event` (if its catalog row has one) is built and
   validated first, so the legacy line can link its `event_id`;
2. one v1 legacy line is appended to `library/ledger/YYYY-MM.jsonl`;
3. the `ucc.event` is appended to `library/events/artifact-compiler.jsonl`.

If an append fails, the others are still attempted and the trace says which
is missing; the caller raises `AuditIncompleteError` (exit 10). Nothing is
rolled back, and nothing is swallowed.

This module is edge-only: the compile core, tags/collections and
verification never import it (tests check that).
"""
from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ucc_contracts import new_id

from .config import SoloctlConfig
from .errors import AuditIncompleteError, LedgerWriteError, MissingOperatorActorError
from .ledger import load_scrub_patterns
from .ledger_v1 import LedgerWriter, Patterns
from .library.instance import load_instance_id
from .library.paths import LibraryPaths
from .ucc_events import append_event, build_event, next_producer_sequence

SCRUB_PATTERNS_FILENAME = "scrub-patterns.toml"

# docs/soloctl-ledger-v1.md §2: operation placeholders for draft-level
# commands. They are not artifact IDs; the S2-5 cutover can replace them.
SUBJECT_COMPILE = "artifact_compile_operation"
SUBJECT_VERIFY = "artifact_verify_operation"
SUBJECT_CURATION = "artifact_curation_operation"
SUBJECT_MAINTENANCE = "library_maintenance_operation"
SUBJECT_IMPORT = "transcript_import_operation"

LEGACY_TRACE = "the v1 ledger line"
EVENT_TRACE = "the ucc.event"
EVENTS_JSONL_TRACE = "the events.jsonl line"


def require_actor(config: SoloctlConfig) -> str:
    """`operator_actor_id`, or `MissingOperatorActorError` (exit 1) before
    any work (docs/soloctl-ledger-v1.md §5)."""
    if config.operator_actor_id is None:
        raise MissingOperatorActorError(
            "no operator_actor_id in soloctl.toml: this command writes audit "
            "events (a ledger line and a ucc.event), and those name you as the "
            "actor. Add a line like\n"
            '  operator_actor_id = "act_…"   # 26 Crockford base32 characters\n'
            "with the actor ID you were issued; soloctl never generates one. "
            "Dry runs and read-only commands don't need it. Nothing was written.")
    return config.operator_actor_id


@dataclass(frozen=True)
class CommandEvent:
    """The command's own `ucc.event` (its catalog row in spec §3)."""
    event_type: str
    subject_kind: str
    operation_id: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class AuditTrace:
    entry_id: str | None                 # None if the legacy append failed
    event_id: str | None                 # the command's ucc.event, if any
    missing: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.missing


@dataclass(frozen=True)
class Auditor:
    """Everything one command needs to audit: who, which library, which
    producer instance, which scrub patterns. Built before any work, so a
    missing actor or instance refuses with nothing written."""
    paths: LibraryPaths
    actor_id: str
    instance_id: str
    patterns: Patterns
    started: float = field(default_factory=time.monotonic)

    @property
    def ledger_actor(self) -> str:
        return f"human:{self.actor_id}"

    def operation(self) -> str:
        """A fresh `op_` for this command run (the canonical owner minting
        its own operation ID)."""
        return new_id("op")

    def record(self, *, action: str, target: str, status: str,
               params: Mapping[str, Any] | None = None,
               artifacts: Iterable[str] = (),
               links: Mapping[str, Any] | None = None,
               exit_code: int | None = None,
               note: str = "",
               event: CommandEvent | None = None,
               missing: Iterable[str] = ()) -> AuditTrace:
        """Write the traces in spec §6's order. `missing` carries traces the
        caller already failed to write (import's events.jsonl line)."""
        gaps = list(missing)
        all_links: dict[str, Any] = dict(links or {})
        built: dict[str, Any] | None = None
        if event is not None:
            built = build_event(
                event_type=event.event_type, payload=event.payload,
                producer_sequence=next_producer_sequence(self.paths.ucc_events_file),
                actor_id=self.actor_id, instance_id=self.instance_id,
                subject={"kind": event.subject_kind, "id": event.operation_id},
                operation_id=event.operation_id)
            all_links["event_id"] = built["event_id"]
            all_links.setdefault("operation_id", event.operation_id)

        entry_id: str | None = None
        writer = LedgerWriter(self.paths.ledger_dir, self.patterns)
        try:
            entry_id = writer.write(
                actor=self.ledger_actor, action=action, target=target, status=status,
                params=params, exit_code=exit_code or None,
                duration_s=time.monotonic() - self.started,
                artifacts=artifacts, links=all_links, note=note)
        except LedgerWriteError as exc:
            gaps.append(f"{LEGACY_TRACE} ({exc})")

        if built is not None:
            try:
                append_event(self.paths.ucc_events_file, built)
            except OSError as exc:
                gaps.append(f"{EVENT_TRACE} {built['event_id']} "
                            f"({self.paths.ucc_events_file}: {exc})")
        return AuditTrace(entry_id=entry_id,
                          event_id=built["event_id"] if built else None,
                          missing=tuple(gaps))


def open_auditor(config: SoloctlConfig) -> Auditor:
    """Refuse before any work without an actor (exit 1) or an instance ID
    (run `soloctl init`)."""
    actor = require_actor(config)
    paths = LibraryPaths(config.library_root)
    instance_id = load_instance_id(paths)
    patterns = load_scrub_patterns(paths.root / SCRUB_PATTERNS_FILENAME)
    return Auditor(paths=paths, actor_id=actor, instance_id=instance_id,
                   patterns=patterns)


def raise_if_incomplete(trace: AuditTrace, action: str, *, outcome: object = None,
                        refusal: BaseException | None = None) -> None:
    """Exit 10 (spec §6): the change was made (or the refusal decided), but
    an audit trace is missing."""
    if trace.complete:
        return
    what = "the refusal was decided" if refusal is not None else "the change was made"
    raise AuditIncompleteError(
        f"{action}: {what}, but the audit is incomplete — missing "
        f"{'; '.join(trace.missing)}. Nothing was rolled back. Fix the cause "
        f"(disk space, permissions); the missing trace isn't re-written "
        f"automatically.",
        missing=trace.missing, outcome=outcome, refusal=refusal)


def record_unexpected(auditor: Auditor, exc: BaseException, *, action: str,
                      target: str, links: Mapping[str, Any] | None = None) -> None:
    """Spec §4 `error`: an unexpected error after the command began. The
    line is written and the caller re-raises the original exception
    unchanged; if the line itself can't be written, that is added to the
    exception as a note rather than replacing it."""
    trace = auditor.record(action=action, target=target, status="error",
                           links=links, note=f"{type(exc).__name__}: {exc}")
    if not trace.complete:
        exc.add_note(f"audit incomplete: missing {'; '.join(trace.missing)}")


def artifact_target(ref: str) -> str:
    return f"artifact:{ref}"


def secret_params(label: str, line: int) -> dict[str, Any]:
    """A real secret refusal records the pattern label and the location
    only, never the content (spec §4)."""
    return {"secret": {"label": label, "line": line}}
