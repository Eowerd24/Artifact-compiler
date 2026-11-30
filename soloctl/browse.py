"""`soloctl lib list|search|show` (COMPILER_PLAN §4): read-only browsing.

Edge code: it reads the S2-1 records (through `catalog.render_index`,
`catalog.render_manifest` and `approval.artifact_status`), the files and
the tag and collection registries. It never writes anything (no record,
no derived file, no ledger line: docs/soloctl-ledger-v1.md §3 lists
`list` and `show` among the commands that change nothing) and needs no
operator actor ID.

`list` and `search` build the `soloctl.index/1` document in memory each
time instead of reading `library/index.json`, so they always describe
the library as it is now, and filter it with the pure `library/query.py`.
`show` describes one artifact in any folder, revoked and superseded
included, and refuses where `lib status` would (a projection the records
don't explain).
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from .approval import artifact_status
from .catalog import render_index, render_manifest
from .config import SoloctlConfig
from .errors import LibraryError
from .library.collections import list_collections
from .library.headers import header_items, parse_header
from .library.index import INDEX_LANGUAGES
from .library.paths import LibraryPaths
from .library.query import Filters, check_filters, check_terms, select
from .library.tags import tag_registry

__all__ = ["ListResult", "ShowOutcome", "list_artifacts", "search_artifacts",
           "show_artifact"]


@dataclass(frozen=True)
class ListResult:
    entries: tuple[dict[str, Any], ...]   # soloctl.index/1 entries, by ref
    total: int                            # entries in the whole index

    def as_dict(self) -> dict[str, Any]:
        return {"artifacts": [dict(e) for e in self.entries], "total": self.total}


@dataclass(frozen=True)
class ShowOutcome:
    ref: str
    kind: str
    language: str | None
    state: str                    # draft, an approved label, revoked or superseded
    path: str                     # library-relative
    header: tuple[tuple[str, str], ...]   # display text, in header order
    risk_flags: tuple[str, ...]
    tags: tuple[str, ...]         # only while the stored stamp matches
    collections: tuple[str, ...]  # likewise, sorted
    records: dict[str, Any] | None     # None for a draft (not a record)
    execution: dict[str, Any] | None   # the manifest's view; approved scripts only

    def as_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "kind": self.kind, "language": self.language,
                "state": self.state, "path": self.path, "header": dict(self.header),
                "risk_flags": list(self.risk_flags),
                "tags": list(self.tags), "collections": list(self.collections),
                "records": self.records, "execution": self.execution}


def _filtered(config: SoloctlConfig, filters: Filters,
              terms: Sequence[str]) -> ListResult:
    document, _ = render_index(config)
    return ListResult(tuple(select(document, filters, terms)),
                      len(document["artifacts"]))


def list_artifacts(config: SoloctlConfig, filters: Filters = Filters()) -> ListResult:
    """Drafts and approved artifacts (the index's scope), filtered."""
    return _filtered(config, check_filters(filters), ())


def search_artifacts(config: SoloctlConfig, terms: Sequence[str],
                     filters: Filters = Filters()) -> ListResult:
    """Entries where every term matches a metadata field (query.py)."""
    folded = check_terms(terms)
    return _filtered(config, check_filters(filters), folded)


def show_artifact(config: SoloctlConfig, artifact: str) -> ShowOutcome:
    """Everything soloctl knows about one artifact. Read-only."""
    paths = LibraryPaths(config.library_root)
    status = artifact_status(config, artifact)
    try:
        text = status.path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LibraryError(f"cannot read artifact {status.path}: {exc}") from exc
    fields = parse_header(text)
    stamp = fields.compiled
    stored = tag_registry(config).get(status.ref)
    tags = stored[1] if stored and stamp is not None and stored[0] == stamp else ()
    collections = tuple(sorted(
        c.name for c in list_collections(config)
        if any(m.ref == status.ref and m.compiled == stamp for m in c.members)))
    records = None
    if status.label is not None:
        records = {"artifact_id": status.artifact_id, "revision_id": status.revision_id,
                   "approval_state": status.approval_state,
                   "verification_state": status.verification_state,
                   "verification_scope": status.verification_scope,
                   "superseded_by": status.superseded_by}
    execution = None
    if status.folder == "approved":
        document, _ = render_manifest(config)
        found = [a for a in document["artifacts"] if a["ref"] == status.ref]
        if found:
            e = found[0]
            execution = {k: e[k] for k in ("runnable", "not_runnable_reasons",
                                           "launcher", "publication")}
    return ShowOutcome(
        ref=status.ref, kind=status.ref.split("/")[0],
        language=INDEX_LANGUAGES.get(PurePosixPath(status.ref).suffix),
        state=status.label or "draft",
        path=status.path.relative_to(paths.root.resolve()).as_posix(),
        header=header_items(text), risk_flags=fields.risk_flags, tags=tuple(tags), collections=collections,
        records=records, execution=execution)
