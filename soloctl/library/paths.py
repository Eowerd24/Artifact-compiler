"""Safe path resolution under a library root.

Every path a caller wants to read or write is resolved through here so that
no combination of configuration or user input can produce a path outside the
configured library root.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..errors import PathEscapesLibraryError

TRANSCRIPTS = "transcripts"
ARTIFACTS = "artifacts"
DRAFTS = "drafts"
APPROVED = "approved"
REVOKED = "revoked"
SUPERSEDED = "superseded"
COLLECTIONS = "collections"
VERIFICATION = "verification"
EVENTS_FILE = "events.jsonl"
TAGS_FILE = "tags.json"
UCC_EVENTS_DIR = "events"
UCC_EVENTS_FILE = "artifact-compiler.jsonl"
IDEMPOTENCY_DB = "idempotency.db"
MANIFEST_FILE = "manifest.json"
INDEX_FILE = "index.json"
INSTANCE_FILE = "instance.json"
LEDGER_DIR = "ledger"

# Artifact-type subdirectories under every state directory. Emitters land in
# WP3/4; the directories exist from WP1 so init produces the full layout.
ARTIFACT_KINDS = ("scripts", "prompts", "runbooks")

# State directories under artifacts/, each split per kind. revoked/ and
# superseded/ became per-kind in WP5b (operator-locked 2026-11-29) so that
# `prompts/foo.md` and `runbooks/foo.md` can't collide there. approved/,
# revoked/ and superseded/ are projections of the S2-1 records.
ARTIFACT_STATES = (DRAFTS, APPROVED, REVOKED, SUPERSEDED)


@dataclass(frozen=True)
class LibraryPaths:
    root: Path

    def resolve(self, *parts: str) -> Path:
        """Resolve root/*parts and guarantee the result stays under root."""
        root_resolved = self.root.resolve()
        candidate = (root_resolved / Path(*parts)).resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError:
            raise PathEscapesLibraryError(
                f"resolved path {candidate} escapes library root {root_resolved}; "
                f"refusing to touch it"
            ) from None
        return candidate

    @property
    def transcripts(self) -> Path:
        return self.resolve(TRANSCRIPTS)

    def transcript_month_dir(self, year: str, month: str) -> Path:
        return self.resolve(TRANSCRIPTS, year, month)

    @property
    def artifacts(self) -> Path:
        return self.resolve(ARTIFACTS)

    @property
    def drafts(self) -> Path:
        return self.resolve(ARTIFACTS, DRAFTS)

    @property
    def approved(self) -> Path:
        return self.resolve(ARTIFACTS, APPROVED)

    @property
    def revoked(self) -> Path:
        return self.resolve(ARTIFACTS, REVOKED)

    @property
    def superseded(self) -> Path:
        return self.resolve(ARTIFACTS, SUPERSEDED)

    @property
    def collections(self) -> Path:
        return self.resolve(COLLECTIONS)

    def collection_file(self, name: str) -> Path:
        """`collections/<name>.json`; callers validate `name` first, and
        resolve() still refuses anything that lands outside the root."""
        return self.resolve(COLLECTIONS, f"{name}.json")

    @property
    def tags_file(self) -> Path:
        """Operator-curated tag registry (WP4 item 5). Absent means no tags;
        `init` does not create it."""
        return self.resolve(TAGS_FILE)

    @property
    def manifest_file(self) -> Path:
        """`soloctl.manifest/1` (WP5c): derived from the S2-1 records and
        rebuildable; `init` does not create it."""
        return self.resolve(MANIFEST_FILE)

    @property
    def index_file(self) -> Path:
        """`soloctl.index/1` search index (WP5c): derived and rebuildable."""
        return self.resolve(INDEX_FILE)

    @property
    def verification(self) -> Path:
        return self.resolve(VERIFICATION)

    @property
    def events_file(self) -> Path:
        return self.resolve(EVENTS_FILE)

    @property
    def ucc_events_file(self) -> Path:
        """Shared ucc.event stream (UCC-Standards §7: per-producer JSONL),
        dual-written alongside the legacy events_file during the transition
        (roadmap §4B "Shared IDs/envelopes")."""
        return self.resolve(UCC_EVENTS_DIR, UCC_EVENTS_FILE)

    @property
    def instance_file(self) -> Path:
        """`soloctl.instance/1`: this library's one `producer.instance_id`,
        created once by `init` (docs/soloctl-ledger-v1.md §2)."""
        return self.resolve(INSTANCE_FILE)

    @property
    def ledger_dir(self) -> Path:
        """v1 legacy ledger, `ledger/YYYY-MM.jsonl` (docs/soloctl-ledger-v1.md §1)."""
        return self.resolve(LEDGER_DIR)

    @property
    def idempotency_db(self) -> Path:
        """Idempotency/result store (M-b, D2) — canonical evidence, sibling
        to events_file, not a disposable projection."""
        return self.resolve(IDEMPOTENCY_DB)

    def kind_dir(self, state: str, kind: str) -> Path:
        """`artifacts/<state>/<kind>/`, e.g. `artifacts/revoked/scripts`."""
        return self.resolve(ARTIFACTS, state, kind)

    def required_directories(self) -> tuple[Path, ...]:
        dirs = [self.transcripts, self.artifacts]
        for state in ARTIFACT_STATES:
            dirs.append(self.resolve(ARTIFACTS, state))
            for kind in ARTIFACT_KINDS:
                dirs.append(self.kind_dir(state, kind))
        dirs += [self.collections, self.verification]
        return tuple(dirs)
