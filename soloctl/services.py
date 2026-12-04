"""Audited command services (roadmap step 23, docs/soloctl-ledger-v1.md §3).

Each `perform_*` here wraps one state-changing command's core function and
adds its audit at the edge: one v1 legacy line, plus the command's
`ucc.event` when its catalog row has one. The core functions themselves
(`compile_transcript`, `add_tags`, `verify_artifact`, `build_manifest`, the
approval functions) stay unaudited, so the compile core, tags/collections
and verification remain contract-free; the approval functions only gain an
`on_event` callback, through which the port tells us which `ucc.event`s a
command's record mutations emitted.

Rules applied everywhere (spec §3–§6):
- the actor (and the library's instance ID) are checked **before any work**;
  dry runs and read-only commands skip both and write nothing;
- a command that changes nothing (an idempotent no-op, an unchanged build)
  writes nothing;
- audited refusals are the policy refusals the spec names: a secret refusal
  (`compile`; `import` lives in cli.py) and an approval-gate refusal
  (`lib approve|confirm|publish|revoke|reproject` raising `ApprovalError`), both
  `denied`. Argument and library-state refusals (bad names, unknown
  artifacts, corrupt registries, catalog errors, a missing actor) write
  nothing, like bad arguments;
- an unexpected exception (not a `SoloctlError`) gets an `error` line, and
  is re-raised unchanged;
- a failed append raises `AuditIncompleteError` (exit 10) carrying the
  outcome or the refusal.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar

from .approval import (
    EXIT_NOT_PASSED, ApprovalOutcome, ConfirmOutcome, PublishOutcome, ReprojectOutcome,
    RevokeOutcome, approve_artifact, check_revoke_reason, confirm_artifact,
    publish_artifacts, reproject_library, revoke_artifact,
)
from .audit import (
    SUBJECT_COMPILE, SUBJECT_CURATION, SUBJECT_MAINTENANCE, SUBJECT_VERIFY,
    Auditor, CommandEvent, artifact_target, open_auditor, raise_if_incomplete,
    record_unexpected, secret_params,
)
from .catalog import BuildResult, ManifestRebuild, build_index, build_manifest
from .compiler.compile import CompileOutcome, compile_transcript
from .config import SoloctlConfig
from .errors import (
    ApprovalError, RecordRefusedError, SecretDetected, SoloctlError,
    UnsupportedApprovalKindError, VerificationNotPassedError,
)
from .library import collections as collections_svc
from .library import tags as tags_svc
from .library.paths import LibraryPaths
from .library.refs import parse_artifact_arg
from .verification.engine import DEFAULT_TIMEOUT
from .verification.service import VerifyOutcome, verify_artifact

T = TypeVar("T")

# Exit codes the ledger's `exit` field records (cli.py re-exports them).
EXIT_REFUSED = 1
EXIT_SECRET = 2
VERIFY_EXIT = {"passed": 0, "failed": 5, "inconclusive": 6}
EXIT_MANIFEST_NOT_REBUILT = 8
EXIT_DRIFT = 9
EXIT_AUDIT_INCOMPLETE = 10

_VERIFY_STATUS = {"passed": "ok", "failed": "fail", "inconclusive": "partial"}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def _guarded(auditor: Auditor, action: str, target: str, fn: Callable[[], T]) -> T:
    """Run a core call: domain refusals pass through unaudited; anything
    else gets an `error` line, then propagates unchanged."""
    try:
        return fn()
    except SoloctlError:
        raise
    except Exception as exc:
        record_unexpected(auditor, exc, action=action, target=target)
        raise


def _transcript_target(paths: LibraryPaths, path: Path) -> str:
    try:
        rel: str = path.resolve().relative_to(paths.root.resolve()).as_posix()
    except ValueError:
        rel = str(path)
    return f"transcript:{rel}"


def _ref_of(path: Path) -> str:
    """`artifacts/drafts/scripts/foo.sh` -> `scripts/foo.sh`."""
    return "/".join(path.parts[-2:])


def _event_ids(events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The port's own ucc.events for a record mutation (spec §3: the
    command adds one legacy line whose links name those records)."""
    return {"event_ids": [e["event_id"] for e in events]} if events else {}


def _rebuilt(manifest: ManifestRebuild | None) -> tuple[str, int]:
    """Status and exit code for a change followed by the automatic manifest
    rebuild (spec §4: exit 8 is `partial`)."""
    if manifest is not None and not manifest.written:
        return "partial", EXIT_MANIFEST_NOT_REBUILT
    return "ok", 0


def _target_ref(config: SoloctlConfig, artifact: str) -> str:
    """The audited target for an approval-gate refusal: the parsed ref (a
    gate refusal comes after parsing, so this normally succeeds)."""
    try:
        return artifact_target(parse_artifact_arg(LibraryPaths(config.library_root), artifact))
    except SoloctlError:
        return artifact_target(artifact)


def _refusal_params(exc: ApprovalError) -> dict[str, Any]:
    params: dict[str, Any] = {"refusal": type(exc).__name__}
    if isinstance(exc, RecordRefusedError):
        params["refusal_code"] = exc.refusal_code
    return params


def _audit_gate_refusal(auditor: Auditor, exc: ApprovalError, *, action: str,
                        target: str, events: Sequence[dict[str, Any]],
                        params: dict[str, Any] | None = None) -> None:
    """`denied` (spec §4). `lib approve`'s refusal recorded a failed or
    pending verification exits 7; every other gate refusal exits 1. The
    catalog gives these commands no command ucc.event ("none extra"), so a
    refusal before any record write has the legacy line only."""
    links: dict[str, Any] = dict(_event_ids(events))
    exit_code = EXIT_REFUSED
    merged = {**(params or {}), **_refusal_params(exc)}
    if isinstance(exc, VerificationNotPassedError):
        exit_code = EXIT_NOT_PASSED
        links.update(revision_id=exc.revision_id, verification_id=exc.verification_id)
        merged.update(verdict=exc.verdict, verification_state=exc.verification_state)
    trace = auditor.record(action=action, target=target, status="denied",
                           params=merged, links=links, exit_code=exit_code,
                           note=str(exc))
    raise_if_incomplete(trace, action, refusal=exc)


def _run_lib(auditor: Auditor, action: str, target: str, events: list[dict[str, Any]],
             fn: Callable[[], T], *, params: dict[str, Any] | None = None) -> T:
    """Run an approval-family call: gate refusals are `denied`; a domain
    error that isn't a gate refusal is audited (`error`) only when the
    port already emitted events, i.e. a change began; anything unexpected
    is `error`."""
    try:
        return fn()
    except UnsupportedApprovalKindError:
        raise                          # an argument check (prompts/…), not a gate
    except ApprovalError as exc:
        _audit_gate_refusal(auditor, exc, action=action, target=target,
                            events=events, params=params)
        raise
    except SoloctlError as exc:
        if events:
            record_unexpected(auditor, exc, action=action, target=target,
                               links=_event_ids(events))
        raise
    except Exception as exc:
        record_unexpected(auditor, exc, action=action, target=target,
                           links=_event_ids(events))
        raise


# ---------------------------------------------------------------------------
# compile
# ---------------------------------------------------------------------------
def perform_compile(config: SoloctlConfig, path: Path, *, dry_run: bool = False,
                    include_user: bool = False,
                    compiled_at: str | None = None) -> CompileOutcome:
    """`soloctl compile`: `lib.compile`, `artifact.drafts_compiled` /
    `artifact.compile_refused`, subject `artifact_compile_operation`."""
    if dry_run:
        return compile_transcript(config, path, dry_run=True, include_user=include_user,
                                  compiled_at=compiled_at)
    auditor = open_auditor(config)
    operation = auditor.operation()
    target = _transcript_target(auditor.paths, path)
    action = "lib.compile"
    try:
        outcome = _guarded(auditor, action, target, lambda: compile_transcript(
            config, path, include_user=include_user, compiled_at=compiled_at))
    except SecretDetected as exc:
        trace = auditor.record(
            action=action, target=target, status="denied", exit_code=EXIT_SECRET,
            params={**secret_params(exc.label, exc.line), "include_user": include_user},
            event=CommandEvent("artifact.compile_refused", SUBJECT_COMPILE, operation, {
                "result": "refused",
                "transcript": target.removeprefix("transcript:"),
                "secret": {"label": exc.label, "line": exc.line},
            }))
        raise_if_incomplete(trace, action, refusal=exc)
        raise
    if not outcome.written:
        return outcome                 # no fences compiled: nothing changed
    written = [d.relative_path.as_posix() for d in outcome.written]
    trace = auditor.record(
        action=action, target=target, status="ok",
        params={**outcome.accounting, "include_user": include_user},
        artifacts=written,
        event=CommandEvent("artifact.drafts_compiled", SUBJECT_COMPILE, operation, {
            "result": "ok",
            "transcript": target.removeprefix("transcript:"),
            "drafts": [_ref_of(d.relative_path) for d in outcome.written],
            "accounting": outcome.accounting,
        }))
    raise_if_incomplete(trace, action, outcome=outcome)
    return outcome


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------
def perform_verify(config: SoloctlConfig, artifact: str, *,
                   timeout: float = DEFAULT_TIMEOUT) -> VerifyOutcome:
    """`soloctl verify`: `lib.verify`, `artifact.draft_verified`, subject
    `artifact_verify_operation`. Every run is a change (the latest result
    is rewritten), so every run is audited; the history lives in the ledger
    (spec §7: verification records are latest-only)."""
    auditor = open_auditor(config)
    operation = auditor.operation()
    action = "lib.verify"
    outcome = _guarded(auditor, action, artifact_target(artifact),
                       lambda: verify_artifact(config, artifact, timeout=timeout))
    report = outcome.report
    checks = dict(sorted(Counter(c.status for c in report.checks).items()))
    record = outcome.relative_record_path.as_posix()
    trace = auditor.record(
        action=action, target=artifact_target(outcome.ref),
        status=_VERIFY_STATUS[report.verdict], exit_code=VERIFY_EXIT[report.verdict],
        params={"verdict": report.verdict, "state": outcome.state,
                "emitter": report.emitter, "checks": checks,
                "plan_complete": report.plan_complete},
        artifacts=[outcome.ref, record],
        event=CommandEvent("artifact.draft_verified", SUBJECT_VERIFY, operation, {
            "ref": outcome.ref, "verdict": report.verdict, "state": outcome.state,
            "compiled": outcome.compiled, "verified_at": outcome.verified_at,
            "sha256": report.sha256, "record": record, "checks": checks,
        }))
    raise_if_incomplete(trace, action, outcome=outcome)
    return outcome


# ---------------------------------------------------------------------------
# tags and collections
# ---------------------------------------------------------------------------
def perform_tag_change(config: SoloctlConfig, verb: str, artifact: str,
                       tags: Sequence[str]) -> tags_svc.TagChange:
    """`soloctl tag add|remove`: `lib.tag.add|remove`, `artifact.tags_changed`."""
    fn = {"add": tags_svc.add_tags, "remove": tags_svc.remove_tags}[verb]
    auditor = open_auditor(config)
    action = f"lib.tag.{verb}"
    change = _guarded(auditor, action, artifact_target(artifact),
                      lambda: fn(config, artifact, tags))
    if not change.written:
        return change                  # idempotent no-op
    trace = auditor.record(
        action=action, target=artifact_target(change.ref), status="ok",
        params={"tags": list(change.changed), "unchanged": list(change.unchanged)},
        artifacts=[change.ref],
        event=CommandEvent("artifact.tags_changed", SUBJECT_CURATION, auditor.operation(), {
            "ref": change.ref, "change": verb, "tags": list(change.changed),
            "tags_after": list(change.tags),
        }))
    raise_if_incomplete(trace, action, outcome=change)
    return change


def perform_collection_create(config: SoloctlConfig, name: str, *,
                              title: str | None = None,
                              description: str | None = None
                              ) -> collections_svc.CollectionChange:
    """`soloctl collection create`: `lib.collection.create`,
    `artifact.collection_changed`. Re-creating unchanged is a no-op."""
    auditor = open_auditor(config)
    action = "lib.collection.create"
    target = f"collection:{name}"
    change = _guarded(auditor, action, target, lambda: collections_svc.create_collection(
        config, name, title=title, description=description))
    if not change.created:
        return change
    c = change.collection
    trace = auditor.record(
        action=action, target=f"collection:{c.name}", status="ok",
        params={"title": c.title, "description": c.description},
        event=CommandEvent("artifact.collection_changed", SUBJECT_CURATION,
                           auditor.operation(),
                           {"collection": c.name, "change": "create", "refs": [],
                            "members": len(c.members)}))
    raise_if_incomplete(trace, action, outcome=change)
    return change


def perform_member_change(config: SoloctlConfig, verb: str, name: str,
                          artifacts: Sequence[str]) -> collections_svc.MemberChange:
    """`soloctl collection add|remove`: `lib.collection.add|remove`,
    `artifact.collection_changed`."""
    fn = {"add": collections_svc.add_members,
          "remove": collections_svc.remove_members}[verb]
    auditor = open_auditor(config)
    action = f"lib.collection.{verb}"
    change = _guarded(auditor, action, f"collection:{name}",
                      lambda: fn(config, name, artifacts))
    if not change.written:
        return change
    c = change.collection
    trace = auditor.record(
        action=action, target=f"collection:{c.name}", status="ok",
        params={"refs": list(change.changed), "unchanged": list(change.unchanged),
                "members": len(c.members)},
        artifacts=list(change.changed),
        event=CommandEvent("artifact.collection_changed", SUBJECT_CURATION,
                           auditor.operation(),
                           {"collection": c.name, "change": verb,
                            "refs": list(change.changed), "members": len(c.members)}))
    raise_if_incomplete(trace, action, outcome=change)
    return change


# ---------------------------------------------------------------------------
# lib approve | confirm | publish | revoke | reproject
# ---------------------------------------------------------------------------
def perform_approve(config: SoloctlConfig, artifact: str, *,
                    supersedes: str | None = None) -> ApprovalOutcome:
    """`soloctl lib approve`: `lib.approve`. No command ucc.event: the
    port's events cover it, and the line links them."""
    auditor = open_auditor(config)
    action = "lib.approve"
    events: list[dict[str, Any]] = []
    target = _target_ref(config, artifact)
    outcome = _run_lib(auditor, action, target, events, lambda: approve_artifact(
        config, artifact, supersedes=supersedes, on_event=events.append),
        params={"supersedes": supersedes})
    status, exit_code = _rebuilt(outcome.manifest)
    links: dict[str, Any] = {"revision_id": outcome.revision_id,
                             "verification_id": outcome.verification_id,
                             "approval_id": outcome.approval_id}
    artifacts = [outcome.ref]
    if outcome.publication_id:
        links["publication_id"] = outcome.publication_id
    old = outcome.superseded
    if old is not None:
        links.update(superseded_revision_id=old.revision_id,
                     revocation_id=old.revocation_id)
        if old.withdrawn_publication_id:
            links["withdrawn_publication_id"] = old.withdrawn_publication_id
        artifacts.append(old.ref)
    links.update(_event_ids(events))
    trace = auditor.record(
        action=action, target=artifact_target(outcome.ref), status=status,
        exit_code=exit_code,
        params={"supersedes": old.ref if old else None,
                "published": outcome.publication_id is not None,
                "manifest_rebuilt": outcome.manifest is not None and outcome.manifest.written},
        artifacts=artifacts, links=links,
        note=(outcome.manifest.error or "") if outcome.manifest else "")
    raise_if_incomplete(trace, action, outcome=outcome)
    return outcome


def perform_confirm(config: SoloctlConfig, artifact: str, *,
                    note: str | None = None) -> ConfirmOutcome:
    """`soloctl lib confirm`: `lib.confirm` (port events, incl. publish).
    A re-run that records, re-projects and publishes nothing is a no-op."""
    auditor = open_auditor(config)
    action = "lib.confirm"
    events: list[dict[str, Any]] = []
    target = _target_ref(config, artifact)
    outcome = _run_lib(auditor, action, target, events, lambda: confirm_artifact(
        config, artifact, note=note, on_event=events.append))
    status, exit_code = _rebuilt(outcome.manifest)
    if not (outcome.recorded or outcome.reprojected or events) and status == "ok":
        return outcome
    links: dict[str, Any] = {"revision_id": outcome.revision_id}
    if outcome.verification_id:
        links["verification_id"] = outcome.verification_id
    if outcome.publication_id:
        links["publication_id"] = outcome.publication_id
    links.update(_event_ids(events))
    trace = auditor.record(
        action=action, target=artifact_target(outcome.ref), status=status,
        exit_code=exit_code,
        params={"recorded": outcome.recorded, "reprojected": outcome.reprojected,
                "published": outcome.publication_id is not None,
                "manifest_rebuilt": outcome.manifest is not None and outcome.manifest.written},
        artifacts=[outcome.ref], links=links, note=note or "")
    raise_if_incomplete(trace, action, outcome=outcome)
    return outcome


def perform_publish(config: SoloctlConfig, artifact: str | None, *,
                    dry_run: bool = False) -> PublishOutcome:
    """`soloctl lib publish <artifact> | --all`: `lib.publish`. No command
    ucc.event: the port's `artifact.revision_published` events cover it,
    and the line links them. A run that publishes nothing is a no-op; a dry
    run writes nothing and needs no actor."""
    if dry_run:
        return publish_artifacts(config, artifact, dry_run=True)
    auditor = open_auditor(config)
    action = "lib.publish"
    events: list[dict[str, Any]] = []
    target = "library" if artifact is None else _target_ref(config, artifact)
    outcome = _run_lib(auditor, action, target, events, lambda: publish_artifacts(
        config, artifact, on_event=events.append), params={"all": artifact is None})
    status, exit_code = _rebuilt(outcome.manifest)
    published = outcome.published
    if not published and status == "ok":
        return outcome
    links: dict[str, Any] = {}
    if artifact is not None:
        (item,) = published
        links.update(revision_id=item.revision_id, publication_id=item.publication_id)
    else:
        links["publication_ids"] = [i.publication_id for i in published]
    links.update(_event_ids(events))
    skipped = Counter(i.reason for i in outcome.items if i.action == "skip")
    trace = auditor.record(
        action=action, target=target, status=status, exit_code=exit_code,
        params={"all": artifact is None, "published": len(published),
                "already_published": sum(1 for i in outcome.items
                                         if i.action == "already-published"),
                "skipped": dict(sorted(skipped.items())),
                "manifest_rebuilt": outcome.manifest is not None and outcome.manifest.written},
        artifacts=[i.ref for i in published], links=links,
        note=(outcome.manifest.error or "") if outcome.manifest else "")
    raise_if_incomplete(trace, action, outcome=outcome)
    return outcome


def perform_revoke(config: SoloctlConfig, artifact: str, *, reason: str) -> RevokeOutcome:
    """`soloctl lib revoke`: `lib.revoke` (port events)."""
    check_revoke_reason(reason)        # bad arguments write nothing (spec §4)
    auditor = open_auditor(config)
    action = "lib.revoke"
    events: list[dict[str, Any]] = []
    target = _target_ref(config, artifact)
    outcome = _run_lib(auditor, action, target, events, lambda: revoke_artifact(
        config, artifact, reason=reason, on_event=events.append))
    status, exit_code = _rebuilt(outcome.manifest)
    links: dict[str, Any] = {"revision_id": outcome.revision_id,
                             "approval_id": outcome.revocation_id}
    if outcome.withdrawn_publication_id:
        links["withdrawn_publication_id"] = outcome.withdrawn_publication_id
    links.update(_event_ids(events))
    trace = auditor.record(
        action=action, target=artifact_target(outcome.ref), status=status,
        exit_code=exit_code,
        params={"withdrawn": outcome.withdrawn_publication_id is not None,
                "manifest_rebuilt": outcome.manifest is not None and outcome.manifest.written},
        artifacts=[outcome.ref, outcome.relative_projection.as_posix()],
        links=links, note=reason)
    raise_if_incomplete(trace, action, outcome=outcome)
    return outcome


def perform_reproject(config: SoloctlConfig, *, dry_run: bool = False) -> ReprojectOutcome:
    """`soloctl lib reproject`: `lib.reproject`, `artifact.projections_rebuilt`
    (plus the port's event for any owed withdrawal). A run with no steps is a
    no-op; a dry run writes nothing and needs no actor."""
    if dry_run:
        return reproject_library(config, dry_run=True)
    auditor = open_auditor(config)
    action = "lib.reproject"
    events: list[dict[str, Any]] = []
    outcome = _run_lib(auditor, action, "library", events, lambda: reproject_library(
        config, on_event=events.append))
    status, exit_code = _rebuilt(outcome.manifest)
    if not outcome.steps and status == "ok":
        return outcome
    actions = dict(sorted(Counter(s.action for s in outcome.steps).items()))
    links: dict[str, Any] = dict(_event_ids(events))
    withdrawn = [s.target for s in outcome.steps if s.action == "withdraw"]
    if withdrawn:
        links["withdrawn_publication_ids"] = withdrawn
    trace = auditor.record(
        action=action, target="library", status=status, exit_code=exit_code,
        params={"revisions": outcome.revisions, "steps": len(outcome.steps),
                "actions": actions,
                "manifest_rebuilt": outcome.manifest is not None and outcome.manifest.written},
        artifacts=[s.target for s in outcome.steps if s.action != "withdraw"],
        links=links,
        event=CommandEvent("artifact.projections_rebuilt", SUBJECT_MAINTENANCE,
                           auditor.operation(), {
            "revisions": outcome.revisions, "actions": actions,
            "steps": [{"action": s.action, "ref": s.ref, "revision_id": s.revision_id,
                       "target": s.target} for s in outcome.steps],
        }))
    raise_if_incomplete(trace, action, outcome=outcome)
    return outcome


# ---------------------------------------------------------------------------
# manifest build, reindex
# ---------------------------------------------------------------------------
def _perform_build(config: SoloctlConfig, *, action: str, event_type: str,
                   build: Callable[[SoloctlConfig], BuildResult]) -> BuildResult:
    auditor = open_auditor(config)
    result = _guarded(auditor, action, "library", lambda: build(config))
    if not result.changed:
        return result                  # the bytes on disk already matched
    artifacts = result.document["artifacts"]
    params: dict[str, Any] = {"entries": len(artifacts)}
    if "policy" in result.document:
        params["runnable"] = sum(1 for a in artifacts if a["runnable"])
    rel = result.relative_path.as_posix()
    trace = auditor.record(
        action=action, target="library", status="ok", params=params, artifacts=[rel],
        event=CommandEvent(event_type, SUBJECT_MAINTENANCE, auditor.operation(),
                           {"path": rel, **params}))
    raise_if_incomplete(trace, action, outcome=result)
    return result


def perform_manifest_build(config: SoloctlConfig) -> BuildResult:
    """`soloctl manifest build`: `lib.manifest.build`, `artifact.manifest_built`."""
    return _perform_build(config, action="lib.manifest.build",
                          event_type="artifact.manifest_built", build=build_manifest)


def perform_reindex(config: SoloctlConfig) -> BuildResult:
    """`soloctl reindex`: `lib.reindex`, `artifact.index_built`."""
    return _perform_build(config, action="lib.reindex",
                          event_type="artifact.index_built", build=build_index)
