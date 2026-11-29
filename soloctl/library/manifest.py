"""`soloctl.manifest/1`: pure assembly and serialization (WP5c, roadmap
step 21). The format is specified in docs/soloctl-manifest-v1.md, which is
authoritative; this module implements it and decides nothing new.

Contract-free, like the compile core: it takes plain data that the edge
(`soloctl/approval.py`'s `approved_revisions`) read from the S2-1 records,
plus the contract-free tag and collection registries, and returns the
document. It reads no files and writes none. `soloctl/catalog.py` writes
the result with `library/atomic.py`.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from .collections import Collection
from .headers import parse_header

__all__ = [
    "MANIFEST_SCHEMA", "RUNNABLE_LANGUAGES", "LANGUAGES", "LAUNCHERS",
    "ARTIFACT_TOKEN", "REASON_CODES", "RecordInfo", "PublicationInfo",
    "RecordedArtifact", "language_of", "not_runnable_reasons",
    "assemble_manifest", "serialize",
]

MANIFEST_SCHEMA = "soloctl.manifest/1"

# Extension -> language for the scripts the records can hold.
LANGUAGES: Mapping[str, str] = {".sh": "bash", ".py": "python",
                                ".ps1": "powershell", ".sql": "sql"}
RUNNABLE_LANGUAGES: tuple[str, ...] = ("bash", "powershell", "python")   # sorted

# A whole argv element; a consumer substitutes an absolute path for it,
# never by string formatting.
ARTIFACT_TOKEN = "{artifact}"
LAUNCHERS: Mapping[str, tuple[str, ...] | None] = {
    "bash": ("bash", ARTIFACT_TOKEN),
    "python": ("python3", ARTIFACT_TOKEN),
    "powershell": ("pwsh", "-NoProfile", "-NonInteractive", "-File", ARTIFACT_TOKEN),
    "sql": None,
}

# The spec's `not_runnable_reasons` codes (sorted when emitted).
REASON_CODES = ("language-not-runnable", "manual-verification-required",
                "not-published", "projection-mismatch")


@dataclass(frozen=True)
class RecordInfo:
    id: str
    created_at: str


@dataclass(frozen=True)
class PublicationInfo:
    id: str
    channel: str
    created_at: str


@dataclass(frozen=True)
class RecordedArtifact:
    """One currently approved revision, as the edge read it from the
    records. Nothing here is derived from a folder except `disk_sha256`,
    the sha256 of whatever file is at `path` now (None when absent)."""
    ref: str                          # the revision's content path, <kind>/<filename>
    path: str                         # library-relative approved projection
    artifact_id: str
    revision_id: str
    title: str
    description: str | None           # None when the ucc.artifact has none
    label: str                        # approved-unverified | approved-verified
    approval: RecordInfo
    verification: RecordInfo
    verification_state: str
    verification_scope: str | None    # evidence.soloctl.scope as recorded
    publication: PublicationInfo | None   # live `published` on `execution`
    content_hash: str
    entry_sha256: str
    file_sha256: str                  # the projection as the records imply it
    disk_sha256: str | None
    content: str                      # the revision content (for its header)


def language_of(ref: str) -> str | None:
    return LANGUAGES.get(PurePosixPath(ref).suffix)


def not_runnable_reasons(item: RecordedArtifact, *,
                         manual_verification_required: bool) -> list[str]:
    """The spec's `runnable` rule: every failing condition's code, sorted.
    `runnable` is true exactly when this is empty."""
    reasons = []
    if language_of(item.ref) not in RUNNABLE_LANGUAGES:
        reasons.append("language-not-runnable")
    if manual_verification_required and item.label != "approved-verified":
        reasons.append("manual-verification-required")
    if item.publication is None or item.publication.channel != "execution":
        reasons.append("not-published")
    if item.disk_sha256 is None or item.disk_sha256 != item.file_sha256:
        reasons.append("projection-mismatch")
    return sorted(reasons)


def _entry(item: RecordedArtifact, *, manual_verification_required: bool,
           tags: Mapping[str, tuple[str, tuple[str, ...]]],
           memberships: Mapping[tuple[str, str], list[str]]) -> dict[str, Any]:
    header = parse_header(item.content)
    language = language_of(item.ref)
    if language is None:
        raise ValueError(f"{item.ref}: no manifest language for its extension")
    reasons = not_runnable_reasons(
        item, manual_verification_required=manual_verification_required)
    launcher = LAUNCHERS[language]
    tagged = tags.get(item.ref)
    stamp = header.compiled
    return {
        "ref": item.ref,
        "language": language,
        "path": item.path,
        "artifact_id": item.artifact_id,
        "revision_id": item.revision_id,
        "title": item.title,
        "description": item.description,
        "label": item.label,
        "approval": {"id": item.approval.id, "created_at": item.approval.created_at},
        "verification": {"id": item.verification.id, "state": item.verification_state,
                         "scope": item.verification_scope,
                         "created_at": item.verification.created_at},
        "publication": (None if item.publication is None else {
            "id": item.publication.id, "channel": item.publication.channel,
            "created_at": item.publication.created_at}),
        "content_hash": item.content_hash,
        "entry_sha256": item.entry_sha256,
        "file_sha256": item.file_sha256,
        "risk_flags": list(header.risk_flags),
        "launcher": list(launcher) if launcher is not None else None,
        "runnable": not reasons,
        "not_runnable_reasons": reasons,
        # Stale entries (another compile under the same name) are left out.
        "tags": (list(tagged[1]) if tagged is not None and stamp is not None
                 and tagged[0] == stamp else []),
        "collections": sorted(memberships.get((item.ref, stamp or ""), [])),
    }


def assemble_manifest(artifacts: Iterable[RecordedArtifact], *,
                      manual_verification_required: bool,
                      tags: Mapping[str, tuple[str, tuple[str, ...]]],
                      collections: Sequence[Collection]) -> dict[str, Any]:
    """The `soloctl.manifest/1` document. `tags` maps a ref to its stored
    (compiled stamp, tags); `collections` are the parsed collection files.
    A tag or collection membership counts only while its stamp matches the
    `compiled:` stamp in the revision content."""
    items = sorted(artifacts, key=lambda a: a.ref)
    refs = [a.ref for a in items]
    if len(refs) != len(set(refs)):
        raise ValueError("two approved revisions claim the same ref")
    stamps = {a.ref: parse_header(a.content).compiled for a in items}
    memberships: dict[tuple[str, str], list[str]] = {}
    for c in collections:
        for m in c.members:
            memberships.setdefault((m.ref, m.compiled), []).append(c.name)
    listed = {(ref, stamp) for ref, stamp in stamps.items() if stamp is not None}
    return {
        "schema": MANIFEST_SCHEMA,
        "policy": {
            "manual_verification_required": manual_verification_required,
            "runnable_languages": list(RUNNABLE_LANGUAGES),
        },
        "artifacts": [_entry(a, manual_verification_required=manual_verification_required,
                             tags=tags, memberships=memberships) for a in items],
        "collections": [
            {"name": c.name, "title": c.title, "description": c.description,
             "members": [m.ref for m in c.members if (m.ref, m.compiled) in listed]}
            for c in sorted(collections, key=lambda c: c.name)
        ],
    }


def serialize(document: Mapping[str, Any]) -> bytes:
    """Deterministic bytes: sorted keys, 2-space indent, trailing newline
    (the same form as tags.json and the collection files)."""
    return (json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n").encode("utf-8")
