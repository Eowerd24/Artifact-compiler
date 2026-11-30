"""WP5c edge: build, check and write the derived library files (roadmap
steps 21 and 22).

    soloctl manifest build    library/manifest.json  (soloctl.manifest/1,
                              docs/soloctl-manifest-v1.md)
    soloctl manifest check    rebuild in memory; non-zero if the file differs
    soloctl reindex [--check] library/index.json     (soloctl.index/1,
                              docs/soloctl-index-v1.md)

Both files are derived (roadmap rule 11): built from the S2-1 records (read
through `approval.approved_revisions`, the records edge), the draft files,
`tags.json` and `collections/`. This module never writes a record and never
imports the port or the store itself. The assembly is pure and
contract-free (`library/manifest.py`, `library/index.py`); this module only
gathers inputs and writes the bytes atomically. A build that refuses
writes nothing.

`lib approve`, `lib confirm` and `lib revoke` call `rebuild_after_change`
when their change succeeded. If the manifest can't be rebuilt then, the
file on disk is known to be stale (it may still list a just-revoked script
as runnable), so it is removed and the error reported: no manifest means
nothing is runnable, which is the fail-closed direction.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .approval import approved_revisions
from .config import SoloctlConfig
from .errors import AmbiguousArtifactError, CatalogError, LibraryError, SoloctlError
from .library import index as index_mod
from .library import manifest as manifest_mod
from .library.atomic import atomic_write_bytes
from .library.collections import list_collections
from .library.headers import parse_header
from .library.paths import ARTIFACT_KINDS, DRAFTS, LibraryPaths
from .library.refs import REF_RX
from .library.tags import tag_registry

__all__ = [
    "BuildResult", "CheckResult", "ManifestRebuild", "render_manifest",
    "build_manifest", "check_manifest", "rebuild_after_change", "render_index",
    "build_index", "check_index",
]


@dataclass(frozen=True)
class BuildResult:
    path: Path
    relative_path: Path
    document: dict[str, Any]
    changed: bool                 # the bytes on disk were different (or absent)


@dataclass(frozen=True)
class CheckResult:
    path: Path
    relative_path: Path
    present: bool
    up_to_date: bool


@dataclass(frozen=True)
class ManifestRebuild:
    """What happened to library/manifest.json after a `lib` change."""
    written: bool                 # the file now matches the records
    error: str | None             # why it couldn't be rebuilt
    removed_stale: bool           # the old (stale) file was removed
    entries: int
    runnable: int


def _counts(document: dict[str, Any]) -> tuple[int, int]:
    artifacts = document["artifacts"]
    return len(artifacts), sum(1 for a in artifacts if a.get("runnable") is True)


def _assembled(what: str, build: Any) -> tuple[dict[str, Any], bytes]:
    try:
        document = build()
    except ValueError as exc:
        raise CatalogError(f"the {what} can't be built: {exc}. Nothing was written.") from exc
    return document, manifest_mod.serialize(document)


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------
def render_manifest(config: SoloctlConfig) -> tuple[dict[str, Any], bytes]:
    """The manifest document and its exact bytes for the library's current
    state. Reads only; refuses (SoloctlError) as the spec says."""
    artifacts = approved_revisions(config)
    tags = tag_registry(config)
    collections = list_collections(config)
    return _assembled("manifest", lambda: manifest_mod.assemble_manifest(
        artifacts, manual_verification_required=config.manual_verification_required,
        tags=tags, collections=collections))


def _write(path: Path, root: Path, data: bytes, document: dict[str, Any]) -> BuildResult:
    changed = not path.is_file() or path.read_bytes() != data
    if changed:
        atomic_write_bytes(path, data)
    return BuildResult(path, path.relative_to(root.resolve()), document, changed)


def _check(path: Path, root: Path, data: bytes) -> CheckResult:
    present = path.is_file()
    return CheckResult(path, path.relative_to(root.resolve()), present,
                       present and path.read_bytes() == data)


def build_manifest(config: SoloctlConfig) -> BuildResult:
    """Write library/manifest.json atomically (only if its bytes change)."""
    paths = LibraryPaths(config.library_root)
    document, data = render_manifest(config)
    return _write(paths.manifest_file, paths.root, data, document)


def check_manifest(config: SoloctlConfig) -> CheckResult:
    """Rebuild in memory and compare with the file on disk. Writes nothing."""
    paths = LibraryPaths(config.library_root)
    _, data = render_manifest(config)
    return _check(paths.manifest_file, paths.root, data)


def rebuild_after_change(config: SoloctlConfig) -> ManifestRebuild:
    """Called by `lib approve|confirm|revoke` after their change succeeded."""
    paths = LibraryPaths(config.library_root)
    try:
        result = build_manifest(config)
    except SoloctlError as exc:
        stale = paths.manifest_file
        existed = stale.is_file()
        if existed:
            stale.unlink()
        return ManifestRebuild(written=False, error=str(exc), removed_stale=existed,
                               entries=0, runnable=0)
    entries, runnable = _counts(result.document)
    return ManifestRebuild(written=True, error=None, removed_stale=False,
                           entries=entries, runnable=runnable)


# ---------------------------------------------------------------------------
# Search index
# ---------------------------------------------------------------------------
def _drafts(paths: LibraryPaths, approved: set[str]) -> list[index_mod.IndexedArtifact]:
    items = []
    for kind in ARTIFACT_KINDS:
        folder = paths.kind_dir(DRAFTS, kind)
        if not folder.is_dir():
            raise LibraryError(
                f"no {folder}; run 'soloctl init --library {paths.root}' first")
        for item in sorted(folder.iterdir()):
            if item.name.startswith("."):
                continue        # an atomic-write temp file, never an artifact
            ref = f"{kind}/{item.name}"
            if not item.is_file() or not REF_RX.match(ref):
                raise CatalogError(
                    f"{item} isn't a soloctl draft (not a file named like "
                    f"<kind>/<name>.<ext>); move it out of drafts/. Nothing was written.")
            if ref in approved:
                raise AmbiguousArtifactError(
                    f"{ref} is both a draft ({item}) and approved in the records; "
                    f"the library allows one of each name. Check it with `soloctl "
                    f"lib status` and remove the stale copy by hand.")
            try:
                text = item.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise LibraryError(f"cannot read artifact {item}: {exc}") from exc
            if parse_header(text).compiled is None:
                raise CatalogError(
                    f"{item} has no `compiled:` header line, so it isn't a "
                    f"soloctl-compiled artifact; move it out of drafts/. Nothing "
                    f"was written.")
            items.append(index_mod.IndexedArtifact(ref, "draft", text))
    return items


def render_index(config: SoloctlConfig) -> tuple[dict[str, Any], bytes]:
    paths = LibraryPaths(config.library_root)
    approved = approved_revisions(config)
    items = [index_mod.IndexedArtifact(a.ref, a.label, a.content) for a in approved]
    items += _drafts(paths, {a.ref for a in approved})
    tags = tag_registry(config)
    collections = list_collections(config)
    return _assembled("index", lambda: index_mod.assemble_index(
        items, tags=tags, collections=collections))


def build_index(config: SoloctlConfig) -> BuildResult:
    """Write library/index.json atomically (only if its bytes change)."""
    paths = LibraryPaths(config.library_root)
    document, data = render_index(config)
    return _write(paths.index_file, paths.root, data, document)


def check_index(config: SoloctlConfig) -> CheckResult:
    paths = LibraryPaths(config.library_root)
    _, data = render_index(config)
    return _check(paths.index_file, paths.root, data)
