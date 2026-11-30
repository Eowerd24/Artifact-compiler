"""Shared ucc.event emission for legacy imports and canonical Artifact mutations.

docs/soloctl-ledger-v1.md §2:
- `actor` is `{"kind": "human", "id": operator_actor_id}`. It is required:
  the old fallback that made up a fresh `act_` per event is gone
  (AGENTS.md §1.2), and a missing actor raises `MissingOperatorActorError`.
- `producer.instance_id` is the library's one instance ID from
  `library/instance.json` (created by `soloctl init`), passed in by the
  caller. It replaces the old fresh ID per event.
- `subject` is always given by the caller: a real record (`rev_`, `apr_`,
  `pub_`), or a documented operation placeholder for draft-level commands.
- `causation_id` is left out when absent, never `null`. `producer_sequence`
  is per producer, from the stream's line count (not race-safe).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ucc_contracts import is_valid_id, new_id, validate_document

from .errors import MissingInstanceError, MissingOperatorActorError

MODULE_ID = "artifact-compiler"


def ucc_now_iso() -> str:
    """Return RFC3339 UTC with fractional seconds and a literal Z."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def next_producer_sequence(events_path: Path) -> int:
    """Return the next sequence for this single-process local producer."""
    if not events_path.exists():
        return 0
    with events_path.open("r", encoding="utf-8") as handle:
        return sum(1 for line in handle if line.strip())


def build_event(
    *,
    event_type: str,
    payload: dict[str, Any],
    producer_sequence: int,
    actor_id: str | None,
    instance_id: str | None,
    subject: dict[str, str],
    operation_id: str | None = None,
    request_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Build and validate one `ucc.event`. Never invents the actor or the
    producer instance: both must be real `act_` IDs."""
    if not isinstance(actor_id, str) or not is_valid_id(actor_id, expected_prefix="act"):
        raise MissingOperatorActorError(
            f"a ucc.event needs the operator's canonical actor ID "
            f"(operator_actor_id in soloctl.toml), got {actor_id!r}; soloctl "
            f"never generates one")
    if not isinstance(instance_id, str) or not is_valid_id(instance_id, expected_prefix="act"):
        raise MissingInstanceError(
            f"a ucc.event needs the library's producer instance ID "
            f"(library/instance.json, created by `soloctl init`), got {instance_id!r}")
    operation_id = operation_id or new_id("op")
    request_id = request_id or new_id("req")
    correlation_id = correlation_id or new_id("corr")
    now = ucc_now_iso()
    event = {
        "schema": "ucc.event",
        "schema_version": 1,
        "event_id": new_id("evt"),
        "event_type": event_type,
        "occurred_at": now,
        "recorded_at": now,
        "producer": {
            "module_id": MODULE_ID,
            "instance_id": instance_id,
        },
        "actor": {"kind": "human", "id": actor_id},
        "subject": subject,
        "operation_id": operation_id,
        "request_id": request_id,
        "correlation_id": correlation_id,
        "producer_sequence": producer_sequence,
        "payload": payload,
    }
    validate_document("event", event)
    return event


def append_event(events_path: Path, event: dict[str, Any]) -> None:
    """Append one built event as a JSONL line (one `write()` on an
    O_APPEND descriptor). Raises `OSError` on failure."""
    events_path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(events_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
    try:
        written = os.write(fd, data)
        if written != len(data):
            raise OSError(f"short write to {events_path}: {written} of {len(data)} bytes")
    finally:
        os.close(fd)


def emit_event(
    events_path: Path,
    *,
    event_type: str,
    payload: dict[str, Any],
    actor_id: str | None,
    instance_id: str | None,
    subject: dict[str, str],
    operation_id: str | None = None,
    request_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Validate and append one event; optional identifiers preserve real causality."""
    event = build_event(
        event_type=event_type,
        payload=payload,
        producer_sequence=next_producer_sequence(events_path),
        actor_id=actor_id,
        instance_id=instance_id,
        subject=subject,
        operation_id=operation_id,
        request_id=request_id,
        correlation_id=correlation_id,
    )
    append_event(events_path, event)
    return event
