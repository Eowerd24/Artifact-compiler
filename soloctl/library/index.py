"""`soloctl.index/1`: the search index, pure assembly (WP5c, roadmap step
22). The format is specified in docs/soloctl-index-v1.md.

Like the manifest, the index is derived (roadmap rule 11): it can be
deleted and rebuilt with `soloctl reindex`. Unlike the manifest it is not a
gate: it says nothing about whether anything may run. It lists drafts and
currently approved artifacts so they can be found by ref, kind, language,
state, description, tag, collection or risk flag.

Contract-free: the edge (`soloctl/catalog.py`) supplies each artifact's
text and state (approved states come from the S2-1 records through
`approval.approved_revisions`), and this module assembles the document.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from .collections import Collection
from .headers import parse_header
from .manifest import LANGUAGES

__all__ = ["INDEX_SCHEMA", "INDEX_LANGUAGES", "STATES", "IndexedArtifact",
           "assemble_index"]

INDEX_SCHEMA = "soloctl.index/1"

# The manifest's script languages plus `.md` (prompts and runbooks).
INDEX_LANGUAGES: Mapping[str, str] = {**LANGUAGES, ".md": "markdown"}
STATES = ("draft", "approved-unverified", "approved-verified")


@dataclass(frozen=True)
class IndexedArtifact:
    ref: str          # <kind>/<filename>
    state: str        # one of STATES
    text: str         # the file's text (draft) or the revision content (approved)


def assemble_index(artifacts: Iterable[IndexedArtifact], *,
                   tags: Mapping[str, tuple[str, tuple[str, ...]]],
                   collections: Sequence[Collection]) -> dict[str, Any]:
    """The `soloctl.index/1` document, entries sorted by ref. Tags and
    collection memberships count only while their stored stamp matches
    the artifact's `compiled:` stamp (as in the manifest)."""
    items = sorted(artifacts, key=lambda a: a.ref)
    refs = [a.ref for a in items]
    if len(refs) != len(set(refs)):
        raise ValueError("the same ref was indexed twice")
    memberships: dict[tuple[str, str], list[str]] = {}
    for c in collections:
        for m in c.members:
            memberships.setdefault((m.ref, m.compiled), []).append(c.name)
    entries = []
    for a in items:
        if a.state not in STATES:
            raise ValueError(f"{a.ref}: unknown index state {a.state!r}")
        header = parse_header(a.text)
        language = INDEX_LANGUAGES.get(PurePosixPath(a.ref).suffix)
        if header.compiled is None or language is None:
            raise ValueError(f"{a.ref}: not a compiled soloctl artifact")
        tagged = tags.get(a.ref)
        entries.append({
            "ref": a.ref,
            "kind": a.ref.split("/")[0],
            "language": language,
            "state": a.state,
            "description": header.description,
            "tags": list(tagged[1]) if tagged and tagged[0] == header.compiled else [],
            "collections": sorted(memberships.get((a.ref, header.compiled), [])),
            "risk_flags": list(header.risk_flags),
        })
    return {"schema": INDEX_SCHEMA, "artifacts": entries}
