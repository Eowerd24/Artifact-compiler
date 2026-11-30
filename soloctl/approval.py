"""WP5b edge: approval, manual confirmation, revocation and supersession
through the S2-1 records (roadmap step 20).

The S2-1 canonical records under `canonical/artifact-compiler/` are the
approval authority (operator-locked 2026-11-29). `approved/<kind>/`,
`revoked/<kind>/` and `superseded/<kind>/` are projections of them, written
here after the records. This is the only module outside the port itself
that imports `artifact_port`/`artifact_store`; the compile core, tags,
collections and `soloctl verify` stay contract-free.

    soloctl lib approve <draft> [--supersedes <approved>]
      gates (nothing written on refusal):
        operator_actor_id configured · scripts/ only · a draft · the
        `verify-with:` line filled in · a `soloctl verify` result current
        for the file's sha256, stamp and plan
      records (through ArtifactPort unless noted):
        create_script_revision (content = the verified draft bytes)
        artifact_store.record_verification (edge; the port has no such
          method): passed -> passed, failed -> failed, inconclusive -> pending
        refuse here unless passed (records stay; exit 7 in the CLI)
        approve_revision(approved)
        with --supersedes: approve_revision(revoked) on the old revision,
          and withdraw_publication if it was published
      projections: approved/<kind>/<name> = revision content with only the
        `review:` line rewritten; the draft is removed; with --supersedes the
        old file moves to superseded/<kind>/<name>

    soloctl lib confirm <approved>   manual verification
      artifact_store.record_verification(passed, evidence scope "manual"),
      then publish_revision(execution) for a runnable language (WP5c), then
      the projection's review line says approved-verified

    soloctl lib revoke <approved> --reason TEXT
      approve_revision(revoked) + withdraw_publication if published; the file
      moves to revoked/<kind>/<name>

    soloctl lib publish <approved> | --all [--dry-run]
      publish_revision(execution) for approved runnable scripts the current
      policy says are published but aren't (docs/soloctl-publish.md: after
      manual_verification_required changes from true to false, scripts
      approved before the change were never published). Records only; no
      projection changes. There is deliberately no `lib unpublish`: the
      store never re-publishes a withdrawn revision, and `revoke` stops one.

  WP5c (docs/soloctl-manifest-v1.md): with manual_verification_required =
  false, `lib approve` publishes a runnable language instead of `confirm`.
  Runnable languages are bash, python and powershell; SQL is never
  published. After every successful approve/confirm/revoke the library
  manifest is rebuilt (`soloctl/catalog.py`); `approved_revisions` below is
  the read-only record view it is built from.

How soloctl's labels map onto the records (no state is invented):

    approved-unverified  latest approval `approved`, latest verification
                         `passed` with evidence.soloctl.scope == "automatic"
    approved-verified    latest approval `approved`, latest verification
                         `passed` with evidence.soloctl.scope == "manual"
    revoked              latest approval `revoked`
    superseded           latest approval `revoked`, and a later revision of
                         the same `art_` artifact has an `approved` approval

ucc.verification has no automatic/manual distinction, so the scope lives in
the free-form `evidence` object; a reader that doesn't know soloctl's
convention sees two `passed` records (flagged in HANDOFF_NOTES.md).

A projection names its revision in its review line. Every command that
reads one re-derives the expected bytes from the records (the revision's
hash-checked content with the review line those records imply) and refuses
on any difference, so a hand-edited or copied file never acts as authority.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, TypeVar

from ucc_contracts.ports import PortResult, RefusalCode
from ucc_contracts.schema import SchemaValidationError

from .artifact_port import SoloctlArtifactPort
from .artifact_store import ArtifactRecordStore, ArtifactStoreRefusal
from .config import SoloctlConfig
from .emitters.base import DRAFT_REVIEW_LINE, PLACEHOLDER
from .errors import (
    ApprovalStateError, LibraryError, MissingOperatorActorError,
    ProjectionMismatchError, RecordRefusedError, RecordStateError,
    UnknownArtifactError, UnsupportedApprovalKindError,
    VerificationNotCurrentError, VerificationNotPassedError,
    VerifyWithPlaceholderError,
)
from .library.atomic import atomic_write_bytes
from .library.headers import parse_header
from .library.manifest import (
    RUNNABLE_LANGUAGES, PublicationInfo, RecordedArtifact, RecordInfo, language_of,
)
from .library.paths import (
    APPROVED, ARTIFACT_KINDS, ARTIFACT_STATES, DRAFTS, REVOKED, SUPERSEDED, LibraryPaths,
)
from .library.refs import (
    REF_RX, load_json_doc, locate, locate_retired, parse_artifact_arg,
    read_compiled_stamp,
)
from .verification.service import RECORD_SCHEMA, candidate_for, plan_for, record_path

if TYPE_CHECKING:
    from .catalog import ManifestRebuild

__all__ = [
    "APPROVABLE_KIND", "MEDIA_TYPES", "EXIT_NOT_PASSED", "Label",
    "ApprovalOutcome", "ConfirmOutcome", "RevokeOutcome", "StatusOutcome",
    "approve_artifact", "confirm_artifact", "revoke_artifact", "artifact_status",
    "review_value", "render_projection", "approved_revisions", "publishes_to_execution",
    "EXECUTION_CHANNEL", "ReprojectStep", "ReprojectOutcome", "reproject_library",
    "PUBLISH_SKIP_REASONS", "PublishItem", "PublishOutcome", "publish_artifacts",
    "skip_hint",
]

# The one ucc.publication channel the vendored contract allows.
EXECUTION_CHANNEL = "execution"

# The only kind the vendored ucc.artifact (v0.3.0, artifact_type "script")
# can hold. Prompts and runbooks stay drafts (operator-locked 2026-11-29).
APPROVABLE_KIND = "scripts"

# Content-manifest media types by extension. Every scripts/ extension a
# built-in emitter produces must be here (tests check it).
MEDIA_TYPES = {
    ".sh": "text/x-shellscript",
    ".py": "text/x-python",
    ".ps1": "text/x-powershell",
    ".sql": "application/sql",
}

# CLI exit code when `lib approve` recorded a failed/pending verification and
# refused to approve. 1 stays "refused, nothing written".
EXIT_NOT_PASSED = 7

Label = Literal["approved-unverified", "approved-verified", "revoked", "superseded"]
_APPROVED_LABELS = ("approved-unverified", "approved-verified")
_VERDICT_TO_STATE = {"passed": "passed", "failed": "failed", "inconclusive": "pending"}
_REASON_MAX = 4096       # ucc.approval / ucc.verification `reason` maxLength
_HEADER_SCAN_LINES = 40

# Receives each ucc.event the port emits during a command (ledger step 23).
EventSink = Callable[[dict[str, Any]], None]
_FIELD_RX = re.compile(r"^(?P<prefix>#|--) (?P<key>[a-z][a-z-]*):[ \t]*(?P<value>.*?)[ \t]*$")
_REV = r"rev_[0-9A-HJKMNP-TV-Z]{26}"
_REVIEW_RX = re.compile(
    rf"^(?:APPROVED (?P<approved>approved-unverified|approved-verified) (?P<a_rev>{_REV})"
    rf"|REVOKED (?P<r_rev>{_REV})"
    rf"|SUPERSEDED (?P<s_rev>{_REV}) by (?P<succ>{_REV}))(?: |$)")

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SupersedeOutcome:
    ref: str
    revision_id: str
    revocation_id: str                      # the `revoked` ucc.approval
    withdrawn_publication_id: str | None
    projection: Path


@dataclass(frozen=True)
class ApprovalOutcome:
    ref: str
    artifact_id: str
    revision_id: str
    verification_id: str
    approval_id: str
    label: Label
    projection: Path
    relative_projection: Path
    executable: bool
    superseded: SupersedeOutcome | None
    # WP5c: the execution publication `approve` made (only with
    # manual_verification_required = false and a runnable language), and the
    # manifest rebuild that followed the change.
    publication_id: str | None = None
    manifest: ManifestRebuild | None = None


@dataclass(frozen=True)
class ConfirmOutcome:
    ref: str
    revision_id: str
    verification_id: str | None             # None when the records already said so
    label: Label
    projection: Path
    recorded: bool
    reprojected: bool
    publication_id: str | None = None       # live execution publication (WP5c)
    manifest: ManifestRebuild | None = None


@dataclass(frozen=True)
class RevokeOutcome:
    ref: str
    revision_id: str
    revocation_id: str
    withdrawn_publication_id: str | None
    projection: Path
    relative_projection: Path
    manifest: ManifestRebuild | None = None


@dataclass(frozen=True)
class StatusOutcome:
    ref: str
    folder: Literal["draft", "approved", "revoked", "superseded"]
    label: Label | None                     # None for a draft (not a record)
    artifact_id: str | None
    revision_id: str | None
    approval_state: str | None
    verification_state: str | None
    verification_scope: str | None
    superseded_by: str | None
    path: Path


@dataclass(frozen=True)
class _Binding:
    """A projection file checked against the records it names."""
    ref: str
    path: Path
    claimed: Label
    successor: str | None
    revision: dict[str, Any]
    artifact: dict[str, Any]
    content: bytes


@dataclass(frozen=True)
class _RecordsView:
    label: Label | None
    approval: dict[str, Any] | None
    verification: dict[str, Any] | None
    successor: str | None


# ---------------------------------------------------------------------------
# Review line: the one header line approval may rewrite
# ---------------------------------------------------------------------------
def review_value(label: Label, revision_id: str, *, successor: str | None = None) -> str:
    """The `review:` value a projection carries for a label. Deterministic
    from the records, so a projection can always be rebuilt and checked."""
    if label == "approved-unverified":
        return (f"APPROVED approved-unverified {revision_id} — automatic checks "
                f"passed; manual verification pending (`soloctl lib confirm`)")
    if label == "approved-verified":
        return f"APPROVED approved-verified {revision_id} — manually confirmed"
    if label == "revoked":
        return f"REVOKED {revision_id} — do not execute"
    if successor is None:
        raise ValueError("a superseded review line needs the successor revision")
    return f"SUPERSEDED {revision_id} by {successor} — do not execute"


def _header_fields(text: str) -> dict[str, list[tuple[int, str, str]]]:
    """`key -> [(line index, comment prefix, value)]` for a script's comment
    header: an optional shebang, then `# key: value` (or `-- key: value`)
    lines up to the first line that isn't one. Body lines never count."""
    fields: dict[str, list[tuple[int, str, str]]] = {}
    lines = text.split("\n")[:_HEADER_SCAN_LINES]
    start = 1 if lines and lines[0].startswith("#!") else 0
    for i in range(start, len(lines)):
        m = _FIELD_RX.match(lines[i])
        if not m:
            break
        fields.setdefault(m.group("key"), []).append((i, m.group("prefix"), m.group("value")))
    return fields


def _one_field(text: str, key: str, where: str) -> tuple[int, str, str] | None:
    found = _header_fields(text).get(key, [])
    if len(found) > 1:
        raise ProjectionMismatchError(
            f"{where} has {len(found)} `{key}:` header lines; expected one")
    return found[0] if found else None


def render_projection(content: bytes, value: str, *, where: str = "revision content") -> bytes:
    """`content` (a revision's bytes: the verified draft, whose review line is
    the DRAFT line) with only that review line replaced by `value`."""
    if "\n" in value or "\r" in value:
        raise ValueError("a review value must be one line")
    text = content.decode("utf-8")
    field = _one_field(text, "review", where)
    if field is None or field[2] != DRAFT_REVIEW_LINE:
        raise ProjectionMismatchError(
            f"{where} has no DRAFT `review:` header line to rewrite")
    index, prefix, _ = field
    lines = text.split("\n")
    lines[index] = f"{prefix} {'review:':<13}{value}"
    return "\n".join(lines).encode("utf-8")


def _parse_review(text: str, where: str) -> tuple[Label, str, str | None]:
    field = _one_field(text, "review", where)
    m = _REVIEW_RX.match(field[2]) if field else None
    if m is None:
        raise ProjectionMismatchError(
            f"{where} has no review line naming a revision; it isn't a soloctl "
            f"projection of the S2-1 records")
    if m.group("approved"):
        label: Label = m.group("approved")      # type: ignore[assignment]
        return label, m.group("a_rev"), None
    if m.group("r_rev"):
        return "revoked", m.group("r_rev"), None
    return "superseded", m.group("s_rev"), m.group("succ")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _require_actor(config: SoloctlConfig) -> str:
    if config.operator_actor_id is None:
        raise MissingOperatorActorError(
            "no operator_actor_id in soloctl.toml: record-writing commands need "
            "your canonical actor ID as `created_by`. Add a line like\n"
            '  operator_actor_id = "act_…"   # 26 Crockford base32 characters\n'
            "with the actor ID you were issued; soloctl never generates one. "
            "Nothing was written.")
    return config.operator_actor_id


def _require_script(ref: str) -> None:
    kind = ref.split("/")[0]
    if kind != APPROVABLE_KIND:
        raise UnsupportedApprovalKindError(
            f"{ref} can't be approved: the vendored ucc-contracts v0.3.0 "
            f"`ucc.artifact` allows only `artifact_type: \"script\"`, so only "
            f"{APPROVABLE_KIND}/… can become S2-1 records. {kind}/… stay drafts "
            f"(they can still be verified, tagged and collected) until a "
            f"re-vendored contract adds their type. Nothing was written.")


def _require_library(paths: LibraryPaths) -> None:
    for state in (APPROVED, REVOKED, SUPERSEDED):
        if not paths.kind_dir(state, APPROVABLE_KIND).is_dir():
            raise LibraryError(
                f"no {paths.kind_dir(state, APPROVABLE_KIND)}; run 'soloctl init "
                f"--library {paths.root}' first (it is idempotent and adds the "
                f"per-kind revoked/ and superseded/ directories)")


def _port_value(result: PortResult, what: str) -> dict[str, Any]:
    if not result.ok or result.value is None:
        code = result.refusal_code.value if result.refusal_code else "unknown"
        raise RecordRefusedError(
            f"{what} refused [{code}]: {result.message}",
            refusal_code=code, retryable=result.retryable)
    return result.value


def _store(what: str, fn: Callable[[], T]) -> T:
    """Run a record-store call, turning its typed refusals into ours."""
    try:
        return fn()
    except ArtifactStoreRefusal as exc:
        raise RecordRefusedError(
            f"{what} refused [{exc.code.value}]: {exc}",
            refusal_code=exc.code.value, retryable=exc.retryable) from exc
    except SchemaValidationError as exc:
        raise RecordRefusedError(
            f"{what} refused [{RefusalCode.VALIDATION_ERROR.value}]: a record "
            f"failed schema validation: {exc}",
            refusal_code=RefusalCode.VALIDATION_ERROR.value) from exc


def _reason(text: str) -> str:
    return text if len(text) <= _REASON_MAX else text[:_REASON_MAX - 1] + "…"


def _mode(source_mode: int, *, executable: bool) -> int:
    """Permission bits for a projection: the source file's, with execute
    added wherever read is set (approved and executable), or removed."""
    bits = source_mode & 0o777
    return bits | ((bits & 0o444) >> 2) if executable else bits & ~0o111


def _read_text(path: Path) -> tuple[bytes, str]:
    try:
        data = path.read_bytes()
        return data, data.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LibraryError(f"cannot read artifact {path}: {exc}") from exc


def _move(source: Path, dest: Path, data: bytes, *, mode: int) -> None:
    """Write the projection at `dest` (never over an existing file), then
    remove `source`. A crash in between leaves both, which `locate` refuses
    as ambiguous, so nothing is lost and nothing is silently picked."""
    atomic_write_bytes(dest, data, exist_ok=False, mode=mode)
    source.unlink()


def _require_free(dest: Path) -> None:
    """Checked before any record is written, so an occupied destination
    never leaves records and folders disagreeing."""
    if dest.exists():
        raise ApprovalStateError(
            f"{dest} already exists, so the projection can't be written there; "
            f"a name is never reused. Move that file away by hand. Nothing was "
            f"written.")


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Records: labels and projection binding
# ---------------------------------------------------------------------------
def _records_view(store: ArtifactRecordStore, revision: dict[str, Any]) -> _RecordsView:
    approvals = _store("reading approvals", lambda: store.approvals_for(revision["id"]))
    verifications = _store("reading verifications",
                           lambda: store.verifications_for(revision["id"]))
    approval = approvals[-1] if approvals else None
    verification = verifications[-1] if verifications else None
    if approval is None:
        return _RecordsView(None, None, verification, None)
    if approval["approval_state"] == "approved":
        if verification is None or verification["verification_state"] != "passed":
            state = verification["verification_state"] if verification else "absent"
            raise RecordStateError(
                f"revision {revision['id']} has an active approval but its latest "
                f"verification is {state!r}; soloctl doesn't map that onto "
                f"approved-unverified/approved-verified. Inspect "
                f"canonical/artifact-compiler/ by hand.")
        manual = _scope(verification) == "manual"
        return _RecordsView("approved-verified" if manual else "approved-unverified",
                            approval, verification, None)
    # approval_state == "revoked" (the schema allows nothing else)
    later = [r for r in _store("reading revisions",
                               lambda: store.revisions_of(revision["artifact_id"]))
             if (r["created_at"], r["id"]) > (revision["created_at"], revision["id"])]
    for candidate in later:
        if any(a["approval_state"] == "approved" for a in
               _store("reading approvals", lambda: store.approvals_for(candidate["id"]))):
            return _RecordsView("superseded", approval, verification, candidate["id"])
    return _RecordsView("revoked", approval, verification, None)


def _scope(verification: dict[str, Any] | None) -> str | None:
    if verification is None:
        return None
    soloctl = verification.get("evidence", {}).get("soloctl")
    scope = soloctl.get("scope") if isinstance(soloctl, dict) else None
    return scope if isinstance(scope, str) else None


def _bind(port: SoloctlArtifactPort, ref: str, path: Path) -> _Binding:
    """Check the projection at `path` against the revision its review line
    names: the revision's one content file must be the ref itself
    (`scripts/<filename>`, the content path `lib approve` writes), and the
    file must equal that content with the review line its claimed label
    implies. The artifact's title is the ref of its first approved revision
    and isn't a binding: a superseding revision has its own ref."""
    data, text = _read_text(path)
    claimed, revision_id, successor = _parse_review(text, str(path))
    value = _port_value(port.get_revision({"revision_id": revision_id}),
                        f"reading revision {revision_id}")
    revision, manifest = value["revision"], value["manifest"]
    store = port.records
    artifact = _store("reading the artifact",
                      lambda: store.get_artifact(revision["artifact_id"]))
    entries = [entry["path"] for entry in manifest["entries"]]
    if entries != [ref]:
        raise ProjectionMismatchError(
            f"{path} names {revision_id}, but that revision's content is "
            f"{entries}, not {ref}; the file was copied or renamed by hand. "
            f"The records are the authority.")
    content = _store("reading revision content",
                     lambda: store.read_content(revision_id, ref))
    expected = render_projection(
        content, review_value(claimed, revision_id, successor=successor),
        where=f"revision {revision_id}")
    if data != expected:
        raise ProjectionMismatchError(
            f"{path} differs from revision {revision_id}'s content with its "
            f"review line; only the review line may differ from the records, "
            f"so the file was edited by hand. Nothing was written.")
    return _Binding(ref, path, claimed, successor, revision, artifact, content)


def _bind_approved(port: SoloctlArtifactPort, paths: LibraryPaths, ref: str,
                   command: str) -> _Binding:
    where = locate(paths, ref)
    if where is None:
        retired = locate_retired(paths, ref)
        if retired is not None:
            raise ApprovalStateError(
                f"{ref} is {retired[0]} ({retired[1]}); `soloctl lib {command}` "
                f"acts only on approved artifacts")
        raise UnknownArtifactError(f"no artifact {ref} in the library")
    if where[0] != "approved":
        raise ApprovalStateError(
            f"{ref} is a draft, not approved: drafts aren't S2-1 records, so "
            f"there is nothing to {command}. Approve it first with `soloctl lib "
            f"approve {ref}`.")
    binding = _bind(port, ref, where[1])
    if binding.claimed not in _APPROVED_LABELS:
        raise ProjectionMismatchError(
            f"{where[1]} is in approved/ but its review line says {binding.claimed}")
    return binding


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------
def _gate_verify_with(text: str, path: Path) -> str:
    field = _one_field(text, "verify-with", str(path))
    if field is None:
        raise VerifyWithPlaceholderError(
            f"{path} has no `verify-with:` header line; approval needs it "
            f"(COMPILER_PLAN §2). Nothing was written.")
    value = field[2]
    if not value or value == PLACEHOLDER:
        raise VerifyWithPlaceholderError(
            f"{path}: `verify-with:` is still {PLACEHOLDER!r}. Write how you "
            f"check this script there, re-run `soloctl verify` (editing the "
            f"file changes its sha256), then approve. Nothing was written.")
    return value


def _gate_current_result(paths: LibraryPaths, ref: str, stamp: str, data: bytes,
                         text: str) -> dict[str, Any]:
    """The `soloctl verify` result for exactly these bytes, stamp and plan.
    Its verdict isn't checked here: failed/inconclusive are recorded first."""
    where = record_path(paths, ref)
    doc = load_json_doc(where, RECORD_SCHEMA)
    hint = f"run `soloctl verify {ref}` first. Nothing was written."
    if doc is None:
        raise VerificationNotCurrentError(f"no verify result for {ref}; {hint}")
    if doc.get("ref") != ref or doc.get("compiled") != stamp:
        raise VerificationNotCurrentError(
            f"the verify result at {where} is for {doc.get('ref')!r} compiled "
            f"{doc.get('compiled')!r}, not this file; {hint}")
    if doc.get("sha256") != hashlib.sha256(data).hexdigest():
        raise VerificationNotCurrentError(
            f"{ref} changed since it was verified (sha256 differs); {hint}")
    if doc.get("verdict") not in _VERDICT_TO_STATE:
        raise VerificationNotCurrentError(
            f"the verify result at {where} has no recognized verdict; {hint}")
    _, plan = plan_for(ref, text)
    required_now = sorted(c.name for c in plan.checks if c.required)
    checks = doc.get("checks")
    recorded = sorted(str(c.get("name")) for c in checks if isinstance(c, dict)
                      and c.get("required") is True) if isinstance(checks, list) else None
    complete = doc.get("plan", {}).get("complete") if isinstance(doc.get("plan"), dict) else None
    if recorded != required_now or complete is not plan.complete:
        raise VerificationNotCurrentError(
            f"the verify result for {ref} was made with a different verification "
            f"plan (required checks {recorded}, now {required_now}); {hint}")
    return doc


def _evidence_automatic(ref: str, result: dict[str, Any], result_rel: str) -> dict[str, Any]:
    return {"soloctl": {
        "scope": "automatic",
        "result_schema": RECORD_SCHEMA,
        "result_path": result_rel,
        "ref": ref,
        "compiled": result["compiled"],
        "sha256": "sha256:" + result["sha256"],
        "verdict": result["verdict"],
        "verified_at": result.get("verified_at"),
        "tool_version": result.get("tool_version"),
        "checks": [{"name": c.get("name"), "required": c.get("required"),
                    "status": c.get("status")}
                   for c in result.get("checks", []) if isinstance(c, dict)],
    }}


# ---------------------------------------------------------------------------
# lib approve
# ---------------------------------------------------------------------------
def approve_artifact(config: SoloctlConfig, artifact: str, *,
                     supersedes: str | None = None,
                     on_event: EventSink | None = None) -> ApprovalOutcome:
    """Approve one draft script through the S2-1 records and write its
    approved/ projection. See the module docstring for the order.
    `on_event` receives each ucc.event the port emits (the edge links them
    from the command's v1 ledger line)."""
    paths = LibraryPaths(config.library_root)
    ref = parse_artifact_arg(paths, artifact)
    _require_script(ref)
    actor = _require_actor(config)
    _require_library(paths)

    where = locate(paths, ref)
    if where is None:
        retired = locate_retired(paths, ref)
        if retired is not None:
            raise ApprovalStateError(
                f"{ref} is {retired[0]}; a revoked or superseded name is never "
                f"approved again. Compile the script afresh (it gets a new name).")
        raise UnknownArtifactError(f"no draft {ref} in {paths.drafts}")
    if where[0] == "approved":
        raise ApprovalStateError(f"{ref} is already approved ({where[1]})")
    draft = where[1]
    data, text = _read_text(draft)
    stamp = read_compiled_stamp(draft)
    if stamp is None:
        raise UnknownArtifactError(
            f"{draft} has no `compiled:` header line, so it isn't a "
            f"soloctl-compiled artifact; only compiled drafts can be approved")
    _gate_verify_with(text, draft)
    result = _gate_current_result(paths, ref, stamp, data, text)

    port = SoloctlArtifactPort(paths.root, on_event=on_event)
    old: tuple[_Binding, _RecordsView] | None = None
    if supersedes is not None:
        old_ref = parse_artifact_arg(paths, supersedes)
        _require_script(old_ref)
        if old_ref == ref:
            raise ApprovalStateError(f"{ref} can't supersede itself")
        old_binding = _bind_approved(port, paths, old_ref, "approve --supersedes")
        old = (old_binding, _records_view(port.records, old_binding.revision))
        if old[1].label not in _APPROVED_LABELS:
            raise ApprovalStateError(
                f"{old_ref}: the records say {old[1].label or 'not approved'}, so "
                f"it can't be superseded; finish that change first")

    emitter, candidate = candidate_for(ref, text)
    filename = ref.split("/")[1]
    media_type = MEDIA_TYPES.get(Path(filename).suffix)
    if media_type is None:
        raise UnknownArtifactError(f"no content media type for {ref}")
    dest = paths.kind_dir(APPROVED, APPROVABLE_KIND) / filename
    _require_free(dest)
    if old is not None:
        _require_free(paths.kind_dir(SUPERSEDED, APPROVABLE_KIND)
                      / old[0].ref.split("/")[1])

    # 1. The revision. Its content is the verified draft, byte for byte; the
    #    key is derived from those bytes, so a retry replays it instead of
    #    minting a second artifact/revision for the same draft.
    target = old[0].artifact["id"] if old else None
    request: dict[str, Any] = {
        "created_by": actor,
        "idempotency_key": f"soloctl:lib-approve:revision:{ref}:{result['sha256']}:"
                           f"{target or 'new'}",
        "content": text,
        # The ref itself: binds the revision to `<kind>/<filename>`.
        "content_path": ref,
        "media_type": media_type,
        "source_kind": "operator_input",
        "verification_state": "pending",
        "verification_reason": "revision created by `soloctl lib approve`; the "
                               "`soloctl verify` result is recorded next",
    }
    if target is None:
        request["title"] = ref
        # WP5c: the manifest's `description` comes from the ucc.artifact
        # record, so the draft's header description goes there when the
        # artifact is created. Absent or the placeholder: no description.
        description = parse_header(text).description
        if description is not None:
            request["description"] = _reason(description)
    else:
        request["artifact_id"] = target
    created = _port_value(port.create_script_revision(request), "creating the revision")
    revision, manifest = created["revision"], created["manifest"]
    if [e["sha256"] for e in manifest["entries"]] != [_sha256(data)]:
        raise RecordStateError(
            f"revision {revision['id']}'s content hash doesn't match the verified "
            f"bytes of {ref}; refusing to approve it")

    # 2. The verification record, at the edge (ArtifactPort has no method).
    state = _VERDICT_TO_STATE[result["verdict"]]
    result_rel = record_path(paths, ref).relative_to(paths.root.resolve()).as_posix()
    reasons = "; ".join(str(r) for r in result.get("reasons", []))
    verification = _store("recording the verification", lambda: port.records.record_verification({
        "revision_id": revision["id"],
        "created_by": actor,
        "verification_state": state,
        "evidence": _evidence_automatic(ref, result, result_rel),
        "reason": _reason(f"soloctl verify: {result['verdict']}"
                          + (f" — {reasons}" if reasons else "")),
    }))
    if state != "passed":
        raise VerificationNotPassedError(
            f"{ref} was not approved: its verify result is {result['verdict']}, "
            f"recorded as ucc.verification {verification['id']} "
            f"({state}) on revision {revision['id']}. Fix the cause (for "
            f"inconclusive, install the missing tool), re-run `soloctl verify`, "
            f"then approve again; the same revision is reused.",
            verdict=result["verdict"], verification_state=state,
            revision_id=revision["id"], verification_id=verification["id"])

    # 3. The approval.
    approval = _port_value(port.approve_revision({
        "revision_id": revision["id"],
        "created_by": actor,
        "idempotency_key": f"soloctl:lib-approve:approve:{revision['id']}",
        "approval_state": "approved",
        "reason": f"approved with `soloctl lib approve {ref}`",
    }), "approving the revision")

    # 3b. WP5c: without manual verification, approval is what makes a
    #     runnable script eligible, so it publishes here instead of confirm.
    publication_id = None
    if not config.manual_verification_required and publishes_to_execution(ref):
        publication_id = _publish(port, actor, revision["id"])

    superseded: SupersedeOutcome | None = None
    retire: tuple[_Binding, bytes, int] | None = None
    if old is not None:
        binding = old[0]
        old_rev = binding.revision["id"]
        revocation = _port_value(port.approve_revision({
            "revision_id": old_rev,
            "created_by": actor,
            "idempotency_key": f"soloctl:lib-approve:supersede:{old_rev}:{revision['id']}",
            "approval_state": "revoked",
            "reason": f"superseded by {revision['id']} ({ref})",
        }), "revoking the superseded revision")
        withdrawn = _withdraw(port, actor, old_rev,
                              f"superseded by {revision['id']} ({ref})")
        old_projection = render_projection(
            binding.content, review_value("superseded", old_rev, successor=revision["id"]))
        retire = (binding, old_projection,
                  _mode(binding.path.stat().st_mode, executable=False))
        superseded = SupersedeOutcome(
            ref=binding.ref, revision_id=old_rev, revocation_id=revocation["id"],
            withdrawn_publication_id=withdrawn,
            projection=paths.kind_dir(SUPERSEDED, APPROVABLE_KIND) / binding.ref.split("/")[1])

    # 4. Projections, after the records.
    executable = emitter.executable(candidate)
    projection = render_projection(
        data, review_value("approved-unverified", revision["id"]), where=str(draft))
    _move(draft, dest, projection, mode=_mode(draft.stat().st_mode, executable=executable))
    if retire is not None and superseded is not None:
        _move(retire[0].path, superseded.projection, retire[1], mode=retire[2])

    return ApprovalOutcome(
        ref=ref, artifact_id=revision["artifact_id"], revision_id=revision["id"],
        verification_id=verification["id"], approval_id=approval["id"],
        label="approved-unverified", projection=dest,
        relative_projection=dest.relative_to(paths.root.resolve()),
        executable=executable, superseded=superseded,
        publication_id=publication_id, manifest=_rebuild_manifest(config))


def _withdraw(port: SoloctlArtifactPort, actor: str, revision_id: str,
              reason: str) -> str | None:
    """Withdraw the revision's execution publication, if it has a live one
    (WP5c: `lib confirm`, or `lib approve` without manual verification,
    publishes runnable languages)."""
    publication = _store("reading publications",
                         lambda: port.records.publication_for(revision_id, "execution"))
    if publication is None or publication["publication_state"] != "published":
        return None
    withdrawn = _port_value(port.withdraw_publication({
        "publication_id": publication["id"],
        "created_by": actor,
        "idempotency_key": f"soloctl:lib-withdraw:{publication['id']}",
        "reason": reason,
    }), "withdrawing the publication")
    return str(withdrawn["id"])


def publishes_to_execution(ref: str) -> bool:
    """Whether approving/confirming `ref` publishes it: only the manifest's
    runnable languages (bash, python, powershell). SQL never is."""
    return language_of(ref) in RUNNABLE_LANGUAGES


def _publish(port: SoloctlArtifactPort, actor: str, revision_id: str) -> str:
    """Publish the revision to `execution` through the port. One key per
    revision, so `approve` and `confirm` (and any re-run) share one record;
    the store also returns an existing live publication as is."""
    published = _port_value(port.publish_revision({
        "revision_id": revision_id,
        "created_by": actor,
        "channel": EXECUTION_CHANNEL,
        "idempotency_key": f"soloctl:lib-publish:{revision_id}",
    }), "publishing the revision to execution")
    return str(published["id"])


def _rebuild_manifest(config: SoloctlConfig) -> ManifestRebuild:
    """Rebuild library/manifest.json after a successful change (COMPILER_PLAN
    S6). Imported here, not at the top: catalog imports this module for
    `approved_revisions`."""
    from .catalog import rebuild_after_change
    return rebuild_after_change(config)


# ---------------------------------------------------------------------------
# lib confirm (manual verification)
# ---------------------------------------------------------------------------
def confirm_artifact(config: SoloctlConfig, artifact: str, *,
                     note: str | None = None,
                     on_event: EventSink | None = None) -> ConfirmOutcome:
    """Record the operator's manual verification of an approved script
    (approved-unverified -> approved-verified, roadmap rules 10-13)."""
    paths = LibraryPaths(config.library_root)
    ref = parse_artifact_arg(paths, artifact)
    _require_script(ref)
    actor = _require_actor(config)
    _require_library(paths)
    port = SoloctlArtifactPort(paths.root, on_event=on_event)
    binding = _bind_approved(port, paths, ref, "confirm")
    view = _records_view(port.records, binding.revision)
    rev = binding.revision["id"]

    verification_id: str | None = None
    recorded = False
    if view.label == "approved-unverified":
        verification = _store("recording the manual verification",
                              lambda: port.records.record_verification({
            "revision_id": rev,
            "created_by": actor,
            "verification_state": "passed",
            "evidence": {"soloctl": {
                "scope": "manual",
                "ref": ref,
                "sha256": _sha256(binding.content),
                "approval_id": view.approval["id"] if view.approval else None,
                "note": note,
            }},
            "reason": _reason(note or "manually verified by the operator "
                                      "(`soloctl lib confirm`)"),
        }))
        verification_id, recorded = verification["id"], True
    elif view.label != "approved-verified":
        raise ApprovalStateError(
            f"{ref}: the records say {view.label or 'not approved'}, so there is "
            f"nothing to confirm (the file in approved/ is stale; `soloctl lib "
            f"revoke` finishes an interrupted revocation)")

    # WP5c: manual verification is what makes a runnable script eligible
    # (docs/soloctl-manifest-v1.md). Records first, then the projection; a
    # re-run replays the publication through its key.
    publication_id = _publish(port, actor, rev) if publishes_to_execution(ref) else None

    reprojected = binding.claimed != "approved-verified"
    if reprojected:
        atomic_write_bytes(
            binding.path,
            render_projection(binding.content, review_value("approved-verified", rev)),
            mode=binding.path.stat().st_mode & 0o777)
    return ConfirmOutcome(ref=ref, revision_id=rev, verification_id=verification_id,
                          label="approved-verified", projection=binding.path,
                          recorded=recorded, reprojected=reprojected,
                          publication_id=publication_id, manifest=_rebuild_manifest(config))


# ---------------------------------------------------------------------------
# lib publish (docs/soloctl-publish.md)
# ---------------------------------------------------------------------------
# Why an approved script isn't published by `lib publish`, as stable codes
# (the first two are also manifest `not_runnable_reasons` codes).
PUBLISH_SKIP_REASONS = ("language-not-runnable", "manual-verification-required",
                        "projection-mismatch", "publication-withdrawn")
_SKIP_HINTS = {
    "language-not-runnable": "SQL is never published to execution "
                             "(docs/soloctl-manifest-v1.md)",
    "manual-verification-required": "manual_verification_required = true and it is "
                                    "approved-unverified; `soloctl lib confirm` it "
                                    "instead (confirm publishes it)",
    "projection-mismatch": "its approved/ file doesn't match the records; run "
                           "`soloctl lib reproject` first",
    "publication-withdrawn": "its execution publication was withdrawn, and the record "
                             "store never publishes a withdrawn revision again; "
                             "revoke it and approve a fresh compile instead",
}

PublishAction = Literal["publish", "already-published", "skip"]


@dataclass(frozen=True)
class PublishItem:
    ref: str
    revision_id: str
    label: Label
    action: PublishAction
    # The live publication: the existing one (already-published) or the one
    # just made (publish). None for a skip, and for `publish` in a dry run.
    publication_id: str | None
    reason: str | None                      # a PUBLISH_SKIP_REASONS code for a skip


@dataclass(frozen=True)
class PublishOutcome:
    items: tuple[PublishItem, ...]
    dry_run: bool
    manifest: ManifestRebuild | None = None   # rebuilt only after a publication

    @property
    def published(self) -> tuple[PublishItem, ...]:
        return tuple(i for i in self.items if i.action == "publish")


def _publish_plan(config: SoloctlConfig, store: ArtifactRecordStore, ref: str,
                  revision_id: str, label: Label, *, matches: bool) -> PublishItem:
    """What `lib publish` does with one approved revision. Read-only."""
    def skip(reason: str) -> PublishItem:
        return PublishItem(ref, revision_id, label, "skip", None, reason)
    if not publishes_to_execution(ref):
        return skip("language-not-runnable")
    if config.manual_verification_required and label != "approved-verified":
        return skip("manual-verification-required")
    publication = _store("reading publications",
                         lambda: store.publication_for(revision_id, EXECUTION_CHANNEL))
    if publication is not None:
        if publication["publication_state"] == "published":
            return PublishItem(ref, revision_id, label, "already-published",
                               str(publication["id"]), None)
        return skip("publication-withdrawn")
    if not matches:
        return skip("projection-mismatch")
    return PublishItem(ref, revision_id, label, "publish", None, None)


def publish_artifacts(config: SoloctlConfig, artifact: str | None, *,
                      dry_run: bool = False,
                      on_event: EventSink | None = None) -> PublishOutcome:
    """Publish approved runnable scripts that the current policy makes
    eligible but that have no execution publication: one named artifact, or
    every approved revision when `artifact` is None (`--all`).

    A named artifact that can't be published is refused (ApprovalStateError,
    nothing written); `--all` reports those as skips instead. Everything is
    planned (read-only) before the first publication. A dry run writes
    nothing and needs no actor ID. The manifest is rebuilt only when
    something was published."""
    paths = LibraryPaths(config.library_root)
    ref = None if artifact is None else parse_artifact_arg(paths, artifact)
    if ref is not None:
        _require_script(ref)
    actor = None if dry_run else _require_actor(config)
    _require_library(paths)
    port = SoloctlArtifactPort(paths.root, on_event=on_event)

    if ref is not None:
        binding = _bind_approved(port, paths, ref, "publish")
        view = _records_view(port.records, binding.revision)
        if view.label not in _APPROVED_LABELS:
            raise ApprovalStateError(
                f"{ref}: the records say {view.label or 'not approved'}, so there is "
                f"nothing to publish (the file in approved/ is stale; `soloctl lib "
                f"reproject` rebuilds it from the records)")
        # _bind checked the file's bytes against the label it claims; the
        # records may say otherwise after an interrupted confirm.
        item = _publish_plan(config, port.records, ref, binding.revision["id"],
                             view.label, matches=binding.claimed == view.label)
        if item.action == "skip":
            assert item.reason is not None
            raise ApprovalStateError(
                f"{ref} can't be published: {_SKIP_HINTS[item.reason]}. Nothing "
                f"was written.")
        plan = [item]
    else:
        plan = [_publish_plan(config, port.records, rec.ref, rec.revision_id, rec.label,
                              matches=rec.disk_sha256 == rec.file_sha256)
                for rec in approved_revisions(config)]

    if dry_run or not any(i.action == "publish" for i in plan):
        return PublishOutcome(tuple(plan), dry_run)
    assert actor is not None
    done = tuple(
        replace(i, publication_id=_publish(port, actor, i.revision_id))
        if i.action == "publish" else i
        for i in plan)
    return PublishOutcome(done, False, manifest=_rebuild_manifest(config))


def skip_hint(reason: str) -> str:
    """The operator-facing explanation of a PUBLISH_SKIP_REASONS code."""
    return _SKIP_HINTS[reason]


# ---------------------------------------------------------------------------
# lib revoke
# ---------------------------------------------------------------------------
def check_revoke_reason(reason: str) -> None:
    """A revocation needs a one-line reason (an argument check, made before
    the actor check and before anything is read)."""
    if not reason.strip() or "\n" in reason:
        raise ApprovalStateError("revocation needs a one-line --reason")


def revoke_artifact(config: SoloctlConfig, artifact: str, *, reason: str,
                    on_event: EventSink | None = None) -> RevokeOutcome:
    """Revoke an approved script: a `revoked` ucc.approval (and a withdrawn
    publication, if any), then the file moves to revoked/<kind>/."""
    paths = LibraryPaths(config.library_root)
    ref = parse_artifact_arg(paths, artifact)
    _require_script(ref)
    check_revoke_reason(reason)
    actor = _require_actor(config)
    _require_library(paths)
    port = SoloctlArtifactPort(paths.root, on_event=on_event)
    # Revoking is the safe direction, so the records' current label isn't a
    # gate (an odd verification state never blocks a revocation); the file
    # must still be a faithful approved projection.
    binding = _bind_approved(port, paths, ref, "revoke")
    rev = binding.revision["id"]
    dest = paths.kind_dir(REVOKED, APPROVABLE_KIND) / ref.split("/")[1]
    _require_free(dest)
    # The records may already say revoked (an interrupted earlier revoke):
    # the same key and reason replay that record instead of adding another.
    revocation = _port_value(port.approve_revision({
        "revision_id": rev,
        "created_by": actor,
        "idempotency_key": f"soloctl:lib-revoke:{rev}",
        "approval_state": "revoked",
        "reason": _reason(reason),
    }), "revoking the approval")
    withdrawn = _withdraw(port, actor, rev, reason)
    _move(binding.path, dest,
          render_projection(binding.content, review_value("revoked", rev)),
          mode=_mode(binding.path.stat().st_mode, executable=False))
    return RevokeOutcome(ref=ref, revision_id=rev, revocation_id=revocation["id"],
                         withdrawn_publication_id=withdrawn, projection=dest,
                         relative_projection=dest.relative_to(paths.root.resolve()),
                         manifest=_rebuild_manifest(config))


# ---------------------------------------------------------------------------
# lib status
# ---------------------------------------------------------------------------
def artifact_status(config: SoloctlConfig, artifact: str) -> StatusOutcome:
    """What the records say about an artifact, checked against its
    projection. Read-only; needs no actor ID."""
    paths = LibraryPaths(config.library_root)
    ref = parse_artifact_arg(paths, artifact)
    where: tuple[Any, Path] | None = locate(paths, ref) or locate_retired(paths, ref)
    if where is None:
        raise UnknownArtifactError(f"no artifact {ref} in the library")
    folder, path = where
    if folder == "draft":
        return StatusOutcome(ref, "draft", None, None, None, None, None, None, None, path)
    _require_script(ref)
    port = SoloctlArtifactPort(paths.root)
    binding = _bind(port, ref, path)
    view = _records_view(port.records, binding.revision)
    expected = {"approved": _APPROVED_LABELS, "revoked": ("revoked",),
                "superseded": ("superseded",)}[folder]
    if view.label != binding.claimed or binding.claimed not in expected or (
            view.successor != binding.successor):
        raise ProjectionMismatchError(
            f"{path} says {binding.claimed} but the records say "
            f"{view.label or 'not approved'}; the records are the authority "
            f"(an interrupted command can leave this; re-run it, or run "
            f"`soloctl lib reproject`)")
    return StatusOutcome(
        ref=ref, folder=folder, label=view.label,
        artifact_id=binding.artifact["id"], revision_id=binding.revision["id"],
        approval_state=view.approval["approval_state"] if view.approval else None,
        verification_state=(view.verification["verification_state"]
                            if view.verification else None),
        verification_scope=_scope(view.verification),
        superseded_by=view.successor, path=path)



# ---------------------------------------------------------------------------
# The record view the manifest and index are built from (WP5c)
# ---------------------------------------------------------------------------
def _revisions(port: SoloctlArtifactPort) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """(id, revision, content manifest) for every stored revision, in id
    order, each hash-checked by the port. `_store` turns a record failing
    schema validation into a typed refusal."""
    store = port.records
    rev_files = sorted(store.revisions.glob("rev_*/revision.json")) if (
        store.revisions.is_dir()) else []
    found = []
    for rev_file in rev_files:
        rev_id = rev_file.parent.name
        value = _port_value(_store(f"reading revision {rev_id}",
                                   lambda: port.get_revision({"revision_id": rev_id})),
                            f"reading revision {rev_id}")
        found.append((rev_id, value["revision"], value["manifest"]))
    return found


def _revision_ref(rev_id: str, manifest: dict[str, Any], state: str, where: str) -> str:
    """The revision's one content path, which `lib approve` makes the ref
    (`scripts/<filename>`); anything else can't be placed in the library."""
    entries = [entry["path"] for entry in manifest["entries"]]
    ref = entries[0] if len(entries) == 1 else ""
    if (not REF_RX.match(ref) or ref.split("/")[0] != APPROVABLE_KIND
            or language_of(ref) is None):
        raise RecordStateError(
            f"revision {rev_id} {state} but its content is {entries}, not "
            f"one {APPROVABLE_KIND}/<filename> script; soloctl can't place it "
            f"{where}. Inspect canonical/artifact-compiler/ by hand.")
    return ref


def approved_revisions(config: SoloctlConfig) -> tuple[RecordedArtifact, ...]:
    """Every currently approved revision (approved-unverified or
    approved-verified), read from the S2-1 records only, as plain data for
    the contract-free manifest assembly. Read-only; needs no actor ID.

    Refuses (writing nothing) when a record fails validation, when an
    approved revision isn't a single `scripts/<filename>` content file, when
    two approved revisions claim the same ref, or when a file in
    `approved/<kind>/` isn't the projection of any approved revision (the
    records can't explain it). A listed revision whose projection is absent
    or differs only gets `disk_sha256` set to what is there (or None); the
    manifest marks that `projection-mismatch`.
    """
    paths = LibraryPaths(config.library_root)
    _require_library(paths)
    port = SoloctlArtifactPort(paths.root)
    store = port.records
    listed: dict[str, RecordedArtifact] = {}
    for rev_id, revision, manifest in _revisions(port):
        view = _records_view(store, revision)
        if view.label not in _APPROVED_LABELS:
            continue
        assert view.approval is not None and view.verification is not None
        ref = _revision_ref(rev_id, manifest, "is approved", "in the manifest")
        if ref in listed:
            raise RecordStateError(
                f"revisions {listed[ref].revision_id} and {rev_id} are both "
                f"approved for {ref}; a name is never approved twice. Revoke one "
                f"by hand before building the manifest.")
        artifact = _store("reading the artifact",
                          lambda: store.get_artifact(revision["artifact_id"]))
        content = _store("reading revision content", lambda: store.read_content(rev_id, ref))
        expected = render_projection(content, review_value(view.label, rev_id),
                                     where=f"revision {rev_id}")
        publication = _store("reading publications",
                             lambda: store.publication_for(rev_id, EXECUTION_CHANNEL))
        live = publication if (publication is not None
                               and publication["publication_state"] == "published") else None
        dest = paths.kind_dir(APPROVED, APPROVABLE_KIND) / ref.split("/")[1]
        disk = _sha256(dest.read_bytes()) if dest.is_file() else None
        entry = manifest["entries"][0]
        listed[ref] = RecordedArtifact(
            ref=ref,
            path=dest.relative_to(paths.root.resolve()).as_posix(),
            artifact_id=artifact["id"], revision_id=rev_id,
            title=artifact["title"], description=artifact.get("description"),
            label=view.label,
            approval=RecordInfo(view.approval["id"], view.approval["created_at"]),
            verification=RecordInfo(view.verification["id"],
                                    view.verification["created_at"]),
            verification_state=view.verification["verification_state"],
            verification_scope=_scope(view.verification),
            publication=(None if live is None else PublicationInfo(
                live["id"], live["channel"], live["created_at"])),
            content_hash=revision["content_hash"], entry_sha256=entry["sha256"],
            file_sha256=_sha256(expected), disk_sha256=disk,
            content=content.decode("utf-8"))
    for kind in ARTIFACT_KINDS:
        folder = paths.kind_dir(APPROVED, kind)
        if not folder.is_dir():
            continue
        for item in sorted(folder.iterdir()):
            if item.name.startswith("."):
                continue        # an atomic-write temp file, never a projection
            if f"{kind}/{item.name}" not in listed:
                raise ProjectionMismatchError(
                    f"{item} is in approved/ but no approved revision in the "
                    f"records has that ref; the records can't explain it (an "
                    f"interrupted command, or a file put there by hand). Check "
                    f"it with `soloctl lib status`. Nothing was written.")
    return tuple(listed[ref] for ref in sorted(listed))


# ---------------------------------------------------------------------------
# lib reproject: rebuild approved/, revoked/ and superseded/ from the records
# ---------------------------------------------------------------------------
_FOLDER_OF_LABEL: dict[str, str] = {
    "approved-unverified": APPROVED, "approved-verified": APPROVED,
    "revoked": REVOKED, "superseded": SUPERSEDED,
}
# With no file left to inherit from: what compile's atomic write gives a
# draft (mkstemp's 0o600), so `approve` would have produced the same mode.
_DEFAULT_MODE = 0o600


@dataclass(frozen=True)
class ReprojectStep:
    """One change `lib reproject` makes (or, with --dry-run, would make)."""
    action: Literal["withdraw", "write", "rewrite", "chmod", "remove"]
    ref: str
    revision_id: str
    target: str               # library-relative path, or the publication ID
    detail: str


@dataclass(frozen=True)
class ReprojectOutcome:
    dry_run: bool
    revisions: int            # revisions with an approval, i.e. with a projection
    steps: tuple[ReprojectStep, ...]
    manifest: ManifestRebuild | None = None


@dataclass(frozen=True)
class _Target:
    ref: str
    revision_id: str
    label: Label
    successor: str | None
    approval: dict[str, Any]
    content: bytes
    data: bytes
    folder: str
    executable: bool


def _is_copy_of(target: _Target, folder: str, data: bytes) -> bool:
    """Whether `data` is provably soloctl's own copy of this revision: the
    verified draft itself (in drafts/), or a projection whose review line
    names this revision and that matches it byte for byte under the label
    it claims. Only such files may be replaced or removed."""
    if folder == DRAFTS:
        return data == target.content
    try:
        claimed, revision_id, successor = _parse_review(data.decode("utf-8"), "file")
        expected = render_projection(
            target.content, review_value(claimed, revision_id, successor=successor))
    except (UnicodeDecodeError, ProjectionMismatchError, ValueError):
        return False
    return revision_id == target.revision_id and data == expected


def _targets(port: SoloctlArtifactPort) -> dict[str, _Target]:
    store = port.records
    targets: dict[str, _Target] = {}
    for rev_id, revision, manifest in _revisions(port):
        view = _records_view(store, revision)
        if view.label is None:
            continue        # never approved (a refused `approve`): its draft stays a draft
        assert view.approval is not None
        ref = _revision_ref(rev_id, manifest, f"is {view.label}", "in the library")
        if ref in targets:
            raise RecordStateError(
                f"revisions {targets[ref].revision_id} and {rev_id} both have an "
                f"approval for {ref}; a name is never approved twice, so soloctl "
                f"can't tell which one the folders should show. Inspect "
                f"canonical/artifact-compiler/ by hand. Nothing was written.")
        content = _store("reading revision content", lambda: store.read_content(rev_id, ref))
        data = render_projection(
            content, review_value(view.label, rev_id, successor=view.successor),
            where=f"revision {rev_id}")
        folder = _FOLDER_OF_LABEL[view.label]
        executable = False
        if folder == APPROVED:
            emitter, candidate = candidate_for(ref, content.decode("utf-8"))
            executable = emitter.executable(candidate)
        targets[ref] = _Target(ref, rev_id, view.label, view.successor, view.approval,
                               content, data, folder, executable)
    return targets


def reproject_library(config: SoloctlConfig, *, dry_run: bool = False,
                      on_event: EventSink | None = None) -> ReprojectOutcome:
    """Make approved/, revoked/<kind>/ and superseded/<kind>/ say exactly
    what the S2-1 records say (WP5b next step 2). It finishes what an
    interrupted approve, confirm, revoke or supersession left behind.

    Every revision with an approval has one projection: the folder its label
    implies, the revision content with that label's review line, and the
    mode `lib approve` would give it. Files are replaced or removed only
    when they're provably soloctl's own copy of that same revision (a stale
    projection, or the leftover verified draft). Anything else refuses the
    whole run before anything is written: a hand-edited file, a file the
    records don't explain, or two approvals for one ref.

    The only record write is the one an interrupted revoke or supersession
    still owed: a retired revision's live `execution` publication is
    withdrawn through the port, with the same key and reason. That needs
    operator_actor_id; nothing else does. The manifest is rebuilt afterwards.
    """
    paths = LibraryPaths(config.library_root)
    _require_library(paths)
    port = SoloctlArtifactPort(paths.root, on_event=on_event)
    targets = _targets(port)
    root = paths.root.resolve()

    withdrawals: list[tuple[_Target, str, str]] = []     # target, publication id, reason
    writes: list[tuple[ReprojectStep, Path, bytes, int, bool]] = []
    chmods: list[tuple[ReprojectStep, Path, int]] = []
    removals: list[tuple[ReprojectStep, Path]] = []
    for ref, t in sorted(targets.items()):
        kind, name = ref.split("/")
        dest = paths.kind_dir(t.folder, kind) / name
        rel = dest.relative_to(root).as_posix()
        if t.folder != APPROVED:
            publication = _store("reading publications", lambda: port.records.publication_for(
                t.revision_id, EXECUTION_CHANNEL))
            if publication is not None and publication["publication_state"] == "published":
                reason = (f"superseded by {t.successor}" if t.label == "superseded"
                          else str(t.approval.get("reason") or "revoked"))
                withdrawals.append((t, str(publication["id"]), reason))
        base_mode: int | None = None
        dest_ok = False
        for folder in ARTIFACT_STATES:
            path = paths.kind_dir(folder, kind) / name
            if not path.exists() and not path.is_symlink():
                continue
            if path.is_symlink() or not path.is_file():
                raise ProjectionMismatchError(
                    f"{path} isn't a regular file, so it can't be {ref}'s projection; "
                    f"move it away by hand. Nothing was written.")
            data = path.read_bytes()
            mode = path.stat().st_mode & 0o777
            base_mode = mode if base_mode is None else base_mode
            if path == dest and data == t.data:
                dest_ok = True
                want = _mode(mode, executable=t.executable)
                if want != mode:
                    chmods.append((ReprojectStep("chmod", ref, t.revision_id, rel,
                                                 f"mode {mode:o} -> {want:o}"), path, want))
                continue
            if not _is_copy_of(t, folder, data):
                raise ProjectionMismatchError(
                    f"{path} isn't soloctl's copy of revision {t.revision_id} ({t.label}), "
                    f"so `lib reproject` won't replace or remove it: it was edited or "
                    f"put there by hand. Move it away, then run reproject again. "
                    f"Nothing was written.")
            if path == dest:
                dest_ok = True
                writes.append((ReprojectStep("rewrite", ref, t.revision_id, rel,
                                             f"review line for {t.label}"),
                               path, t.data, _mode(mode, executable=t.executable), True))
            else:
                what = "the verified draft" if folder == DRAFTS else "a stale projection"
                removals.append((ReprojectStep(
                    "remove", ref, t.revision_id, path.relative_to(root).as_posix(),
                    f"{what}; the records say {t.label}"), path))
        if not dest_ok:
            mode = _mode(base_mode if base_mode is not None else _DEFAULT_MODE,
                         executable=t.executable)
            writes.append((ReprojectStep("write", ref, t.revision_id, rel,
                                         f"{t.label}, mode {mode:o}"),
                           dest, t.data, mode, False))

    for folder in (APPROVED, REVOKED, SUPERSEDED):
        for kind in ARTIFACT_KINDS:
            directory = paths.kind_dir(folder, kind)
            for item in sorted(directory.iterdir()) if directory.is_dir() else []:
                if item.name.startswith("."):
                    continue        # an atomic-write temp file, never a projection
                if f"{kind}/{item.name}" not in targets:
                    raise ProjectionMismatchError(
                        f"{item} is in {folder}/ but no revision in the records has an "
                        f"approval for that ref; the records can't explain it. Move it "
                        f"away by hand. Nothing was written.")

    steps = tuple(
        [ReprojectStep("withdraw", t.ref, t.revision_id, pub, f"{t.label}: {reason}")
         for t, pub, reason in withdrawals]
        + [w[0] for w in writes] + [c[0] for c in chmods] + [r[0] for r in removals])
    if dry_run:
        return ReprojectOutcome(True, len(targets), steps)

    if withdrawals:
        actor = _require_actor(config)
        for t, _, reason in withdrawals:
            _withdraw(port, actor, t.revision_id, _reason(reason))
    for _, path, data, mode, overwrite in writes:
        atomic_write_bytes(path, data, exist_ok=overwrite, mode=mode)
    for _, path, mode in chmods:
        os.chmod(path, mode)
    for _, path in removals:
        path.unlink()
    return ReprojectOutcome(False, len(targets), steps, manifest=_rebuild_manifest(config))
