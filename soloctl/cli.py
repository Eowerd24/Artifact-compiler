"""soloctl CLI.

Command functions here are thin: parse arguments, call a service function,
render its result model. All business logic lives in the service functions
(perform_init, perform_import) so it is unit-testable without Typer or a
terminal in the loop.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar

import typer

from . import __version__
from . import services
from .audit import (
    EVENTS_JSONL_TRACE, SUBJECT_IMPORT, Auditor, AuditTrace, CommandEvent, open_auditor,
    raise_if_incomplete, record_unexpected, secret_params,
)
from .compiler.compile import CompileOutcome
from .config import SoloctlConfig, load_config
from .errors import (
    AuditIncompleteError, IdempotencyConflict, OutcomeUnknown, RecordRefusedError,
    SecretDetected, SoloctlError, VerificationNotPassedError,
)
from .importers import build_default_registry
from .importers.base import ConversationSummary
from .importers.registry import ImporterRegistry
from .ledger import EVENT_SCHEMA_VERSION, append_event, load_scrub_patterns, now_iso, scan_text_for_secret
from .library import collections as collections_svc
from .library import tags as tags_svc
from .library.paths import LibraryPaths
from .library.repository import InitResult, init_library
from .transcript.models import Transcript
from .transcript.render import render_transcript
from .transcript.storage import SavedTranscript, preview_transcript_destination, save_transcript
from .verification.engine import DEFAULT_TIMEOUT
from .verification.service import VerifyOutcome

if TYPE_CHECKING:
    from .approval import (
        ApprovalOutcome, ConfirmOutcome, PublishOutcome, ReprojectOutcome, RevokeOutcome,
        StatusOutcome,
    )
    from .catalog import BuildResult, CheckResult, ManifestRebuild

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="Local-first artifact compiler CLI.")
tag_app = typer.Typer(no_args_is_help=True, help="Tag compiled artifacts.")
collection_app = typer.Typer(no_args_is_help=True,
                             help="Group compiled artifacts into named collections.")
lib_app = typer.Typer(
    no_args_is_help=True,
    help="Approve, manually confirm, revoke and inspect scripts through the "
         "S2-1 records (approved/, revoked/ and superseded/ are projections).")
app.add_typer(tag_app, name="tag")
app.add_typer(collection_app, name="collection")
manifest_app = typer.Typer(
    no_args_is_help=True,
    help="Build or check library/manifest.json (soloctl.manifest/1), derived "
         "from the S2-1 records.")
app.add_typer(lib_app, name="lib")
app.add_typer(manifest_app, name="manifest")

SCRUB_PATTERNS_FILENAME = "scrub-patterns.toml"
T = TypeVar("T")

# `soloctl verify` exit codes beyond 0 (passed) and 1 (refused: nothing ran
# or was recorded). Distinct from import's 2-4 so scripts can tell them apart.
VERIFY_EXIT = services.VERIFY_EXIT
# WP5c. `lib approve|confirm|revoke`: the change was made but the manifest
# couldn't be rebuilt (the stale file was removed). `manifest check` and
# `reindex --check`: the file on disk differs from a fresh build, or is absent.
EXIT_MANIFEST_NOT_REBUILT = services.EXIT_MANIFEST_NOT_REBUILT
EXIT_DRIFT = services.EXIT_DRIFT
# Step 23 (docs/soloctl-ledger-v1.md §6): the change was made (or the
# refusal decided) but an audit trace couldn't be appended.
EXIT_AUDIT_INCOMPLETE = services.EXIT_AUDIT_INCOMPLETE


# ---------------------------------------------------------------------------
# Service layer — importable, side-effect-explicit, no printing.
# ---------------------------------------------------------------------------
def perform_init(config: SoloctlConfig) -> InitResult:
    return init_library(config)


@dataclass(frozen=True)
class ImportOutcome:
    dry_run: bool
    written: SavedTranscript | None
    proposed_destination: Path | None
    title: str
    source: str
    adapter: str
    turn_count: int


def perform_list(config: SoloctlConfig, path: Path, *,
                  adapter: str | None = None,
                  registry: ImporterRegistry | None = None) -> tuple[ConversationSummary, ...]:
    registry = registry or build_default_registry()
    importer = registry.resolve(path, adapter=adapter)
    return importer.list_conversations(path)


def _log_import_event(paths: LibraryPaths, source_path: Path, transcript: Transcript, *,
                       result: str, detail: str, dry_run: bool, auditor: Auditor,
                       saved: Path | None = None,
                       secret: tuple[str, int] | None = None) -> AuditTrace:
    """Three traces (docs/soloctl-ledger-v1.md §3): the frozen events.jsonl
    line, byte-for-byte as before (AGENTS.md: the legacy writer stays as it
    is); a v1 ledger line; and the unchanged `transcript.import_*` ucc.event.
    A failed append is reported in the trace, never swallowed."""
    payload = {
        "result": result,
        "detail": detail,
        "source_path": str(source_path),
        "adapter": transcript.adapter,
        "conversation_id": transcript.conversation_id,
        "turns": len(transcript.turns),
        "dry_run": dry_run,
    }
    missing: list[str] = []
    try:
        append_event(paths.events_file, {
            "schema": EVENT_SCHEMA_VERSION,
            "event": "transcript.import",
            "ts": now_iso(),
            **payload,
        })
    except OSError as exc:
        missing.append(f"{EVENTS_JSONL_TRACE} ({paths.events_file}: {exc})")
    # Dual-write (roadmap §4B "Shared IDs/envelopes"): the events.jsonl line
    # above stays for compatibility; the v1 ledger is complete on its own.
    event_type = "transcript.import_completed" if result == "ok" else "transcript.import_refused"
    params: dict[str, Any] = {"adapter": transcript.adapter,
                              "conversation_id": transcript.conversation_id,
                              "turns": len(transcript.turns),
                              "source": str(source_path)}
    if secret is not None:
        params.update(secret_params(*secret))
    target = f"transcript:{saved.as_posix()}" if saved is not None else "library"
    return auditor.record(
        action="transcript.import", target=target,
        status="ok" if result == "ok" else "denied",
        exit_code=None if result == "ok" else services.EXIT_SECRET,
        params=params, artifacts=[saved.as_posix()] if saved is not None else [],
        event=CommandEvent(event_type, SUBJECT_IMPORT, auditor.operation(), payload),
        missing=missing)


def perform_import(config: SoloctlConfig, path: Path, *,
                    adapter: str | None = None,
                    conversation_id: str | None = None,
                    title: str | None = None,
                    dry_run: bool = False,
                    registry: ImporterRegistry | None = None) -> ImportOutcome:
    # operator_actor_id and the instance ID, before any work (dry runs are
    # exempt: they write nothing). docs/soloctl-ledger-v1.md §5.
    auditor = None if dry_run else open_auditor(config)
    registry = registry or build_default_registry()
    importer = registry.resolve(path, adapter=adapter)
    transcript = importer.parse(path, conversation_id)
    if title is not None:
        transcript = replace(transcript, title=title)

    rendered = render_transcript(transcript)
    paths = LibraryPaths(config.library_root)
    scrub_patterns = load_scrub_patterns(config.library_root / SCRUB_PATTERNS_FILENAME)
    hit = scan_text_for_secret(rendered, scrub_patterns)
    if hit:
        label, line = hit
        # Dry run performs no canonical mutation and appends no canonical audit
        # event (locked Decision 1-of-2 §1.24; SPEC-001 §C.7). The refusal is
        # still surfaced to the caller via SecretDetected below.
        # `line` is an offset into the rendered canonical transcript (front
        # matter shifts it), not the original file — SecretDetected.path
        # says so explicitly rather than implying a false-precision match
        # against the source file's own line numbers.
        refusal = SecretDetected(label, line, f"rendered transcript of {path}")
        if not dry_run:
            assert auditor is not None
            trace = _log_import_event(paths, path, transcript, result="refused",
                                      detail=f"secret:{label}", dry_run=dry_run,
                                      auditor=auditor, secret=(label, line))
            raise_if_incomplete(trace, "transcript.import", refusal=refusal)
        raise refusal

    if dry_run:
        proposed = preview_transcript_destination(paths, transcript)
        return ImportOutcome(
            dry_run=True, written=None, proposed_destination=proposed,
            title=transcript.title, source=transcript.source,
            adapter=transcript.adapter, turn_count=len(transcript.turns))

    assert auditor is not None
    try:
        saved = save_transcript(paths, transcript)
    except SoloctlError:
        raise
    except Exception as exc:
        record_unexpected(auditor, exc, action="transcript.import", target="library")
        raise
    trace = _log_import_event(paths, path, transcript, result="ok",
                              detail=str(saved.relative_path), dry_run=dry_run,
                              auditor=auditor, saved=saved.relative_path)
    outcome = ImportOutcome(
        dry_run=False, written=saved, proposed_destination=None,
        title=transcript.title, source=transcript.source,
        adapter=transcript.adapter, turn_count=len(transcript.turns))
    raise_if_incomplete(trace, "transcript.import", outcome=outcome)
    return outcome


def _resolve_config(library: Path | None) -> SoloctlConfig:
    config = load_config()
    if library is not None:
        config = replace(config, library_root=library.resolve())
    return config


# ---------------------------------------------------------------------------
# Rendering — human-readable output, no business logic.
# ---------------------------------------------------------------------------
def _render_init(result: InitResult) -> None:
    if result.already_initialized and not result.created_directories and not result.created_files:
        print(f"soloctl init — library already initialized at {result.library_root}")
        return
    print(f"soloctl init — library at {result.library_root}")
    if result.created_directories:
        print(f"  created {len(result.created_directories)} director"
              f"{'y' if len(result.created_directories) == 1 else 'ies'}")
    if result.created_files:
        for f in result.created_files:
            print(f"  created {f.relative_to(result.library_root)}")
    if not result.created_directories and not result.created_files:
        print("  nothing to do (already up to date)")


def _render_list(path: Path, summaries: tuple[ConversationSummary, ...]) -> None:
    print(f"soloctl import — conversations in {path}:")
    if not summaries:
        print("  (none)")
        return
    for s in summaries:
        exported = s.exported_at or "-"
        print(f"  {s.conversation_id:<24} {s.turn_count:>3} turns  "
              f"{exported:<26} {s.title}")


def _render_import(outcome: ImportOutcome) -> None:
    if outcome.dry_run:
        print(f"soloctl import — dry run: {outcome.title!r} "
              f"({outcome.turn_count} turn{'s' if outcome.turn_count != 1 else ''})")
        print(f"  source:      {outcome.source}")
        print(f"  adapter:     {outcome.adapter}")
        print(f"  would write: {outcome.proposed_destination}")
        print("  nothing written (--dry-run)")
        return
    assert outcome.written is not None
    print(f"soloctl import — saved {outcome.title!r} "
          f"({outcome.turn_count} turn{'s' if outcome.turn_count != 1 else ''})")
    print(f"  source:  {outcome.source}")
    print(f"  adapter: {outcome.adapter}")
    print(f"  wrote:   {outcome.written.relative_path}")


def _render_import_result(result: dict) -> None:
    """Renders the ucc.result dict returned by perform_import_idempotent's
    real (non-dry, non-replay-passthrough) path — same information as
    _render_import, different (envelope) source shape."""
    print(f"soloctl import — {result['disposition']} (result {result['result_id']})")
    print(f"  request:     {result['request_id']}")
    print(f"  operation:   {result['operation_id']}")
    print(f"  correlation: {result['correlation_id']}")


def _render_compile(outcome: CompileOutcome) -> None:
    acc = outcome.accounting
    verb = "would write" if outcome.dry_run else "wrote"
    print(f"soloctl compile — {'dry run: ' if outcome.dry_run else ''}"
          f"{outcome.title!r} ({outcome.transcript_path})")
    for d in outcome.drafts:
        note = f"  (renamed from {d.proposed_filename})" if d.renamed else ""
        print(f"  {verb}: {d.relative_path}  [{d.emitter}]{note}")
    for s in outcome.skipped + outcome.unsupported:
        detail = f" — {s.detail}" if s.detail else ""
        print(f"  skipped {s.reason}: {s.lang or '(unlabeled)'} at "
              f"{s.src.path}:{s.src.line_start}{detail}")
    print(f"  fences: {acc['fences_seen']} = {acc['drafts']} "
          f"{'planned' if outcome.dry_run else 'written'} + {acc['skipped']} "
          f"skipped + {acc['unsupported']} unsupported")
    if outcome.dry_run:
        print("  nothing written (--dry-run)")


def _render_verify(outcome: VerifyOutcome) -> None:
    report = outcome.report
    print(f"soloctl verify — {outcome.ref} ({outcome.state}, {report.emitter})")
    for c in report.checks:
        role = "required" if c.required else "advisory"
        print(f"  {c.status:<8} {c.name} [{role}, {c.kind}] — {c.detail}")
    for note in report.plan_notes:
        print(f"  note: {note}")
    print(f"  verdict: {report.verdict.upper()}")
    for reason in report.reasons:
        print(f"    - {reason}")
    print(f"  recorded: {outcome.relative_record_path}")
    print("  automatic verification only; manual verification is separate")


def _render_approve(outcome: ApprovalOutcome) -> None:
    print(f"soloctl lib approve — {outcome.ref}: {outcome.label}")
    print(f"  artifact:     {outcome.artifact_id}")
    print(f"  revision:     {outcome.revision_id}")
    print(f"  verification: {outcome.verification_id} (passed)")
    print(f"  approval:     {outcome.approval_id} (approved)")
    print(f"  projection:   {outcome.relative_projection}"
          f"{'  (executable)' if outcome.executable else ''}")
    if outcome.superseded is not None:
        old = outcome.superseded
        print(f"  superseded:   {old.ref} ({old.revision_id}, approval {old.revocation_id} "
              f"revoked) -> {old.projection.name} in superseded/scripts/")
        if old.withdrawn_publication_id:
            print(f"  withdrawn:    publication {old.withdrawn_publication_id}")
    if outcome.publication_id:
        print(f"  published:    {outcome.publication_id} (execution; "
              f"manual_verification_required = false)")
    print("  manual verification is separate: `soloctl lib confirm "
          f"{outcome.ref}` once you have checked it")
    _render_manifest_rebuild(outcome.manifest)


def _render_confirm(outcome: ConfirmOutcome) -> None:
    print(f"soloctl lib confirm — {outcome.ref}: {outcome.label}")
    print(f"  revision:     {outcome.revision_id}")
    if outcome.recorded:
        print(f"  verification: {outcome.verification_id} (passed, manual)")
    else:
        print("  the records already held a manual verification")
    if outcome.reprojected:
        print(f"  projection:   review line updated in {outcome.projection.name}")
    if outcome.publication_id:
        print(f"  published:    {outcome.publication_id} (execution)")
    if not outcome.recorded and not outcome.reprojected:
        print("  records and projection were already up to date")
    _render_manifest_rebuild(outcome.manifest)


def _render_publish(outcome: PublishOutcome) -> None:
    from .approval import skip_hint
    note = " (dry run: nothing written)" if outcome.dry_run else ""
    count = len(outcome.published)
    verb = "would publish" if outcome.dry_run else "published"
    print(f"soloctl lib publish — {verb} {count}{note}")
    for item in outcome.items:
        if item.action == "publish":
            pid = f" -> {item.publication_id}" if item.publication_id else ""
            print(f"  {verb}: {item.ref} ({item.revision_id}, {item.label}){pid}")
        elif item.action == "already-published":
            print(f"  already published: {item.ref} ({item.publication_id})")
        else:
            assert item.reason is not None
            print(f"  skipped: {item.ref} — {item.reason}: {skip_hint(item.reason)}")
    if not outcome.items:
        print("  no approved scripts")
    elif not count:
        print("  nothing to publish")
    _render_manifest_rebuild(outcome.manifest)


def _render_revoke(outcome: RevokeOutcome) -> None:
    print(f"soloctl lib revoke — {outcome.ref}: revoked")
    print(f"  revision:     {outcome.revision_id}")
    print(f"  approval:     {outcome.revocation_id} (revoked)")
    if outcome.withdrawn_publication_id:
        print(f"  withdrawn:    publication {outcome.withdrawn_publication_id}")
    print(f"  projection:   {outcome.relative_projection}")
    _render_manifest_rebuild(outcome.manifest)


def _render_reproject(outcome: ReprojectOutcome) -> None:
    note = " (dry run: nothing written)" if outcome.dry_run else ""
    print(f"soloctl lib reproject — {outcome.revisions} revision(s) with a projection, "
          f"{len(outcome.steps)} change(s){note}")
    for step in outcome.steps:
        print(f"  {step.action:<8} {step.target}  ({step.ref}, {step.revision_id}: {step.detail})")
    if not outcome.steps:
        print("  the folders already match the records")
    _render_manifest_rebuild(outcome.manifest)


def _render_manifest_rebuild(rebuild: ManifestRebuild | None) -> None:
    if rebuild is None:
        return
    if rebuild.written:
        print(f"  manifest:     rebuilt ({rebuild.entries} listed, "
              f"{rebuild.runnable} runnable)")
        return
    removed = " The stale manifest.json was removed." if rebuild.removed_stale else ""
    typer.secho(f"WARNING: the change above was made, but the manifest could not "
                f"be rebuilt: {rebuild.error}.{removed} Fix the cause, then run "
                f"`soloctl manifest build`.", fg=typer.colors.YELLOW, err=True)


def _exit_if_not_rebuilt(rebuild: ManifestRebuild | None) -> None:
    if rebuild is not None and not rebuild.written:
        raise typer.Exit(EXIT_MANIFEST_NOT_REBUILT)


def _render_build(command: str, result: BuildResult) -> None:
    artifacts = result.document["artifacts"]
    state = "written" if result.changed else "unchanged"
    print(f"soloctl {command} — {result.relative_path} {state} "
          f"({len(artifacts)} entries)")
    if "policy" in result.document:
        runnable = [a["ref"] for a in artifacts if a["runnable"]]
        print(f"  runnable: {', '.join(runnable) or '(none)'}")
        for a in artifacts:
            if not a["runnable"]:
                print(f"  not runnable: {a['ref']} — {', '.join(a['not_runnable_reasons'])}")


def _render_check(command: str, result: CheckResult) -> None:
    if result.up_to_date:
        print(f"soloctl {command} — {result.relative_path} is up to date")
    elif not result.present:
        typer.secho(f"soloctl {command} — {result.relative_path} is missing; rebuild it",
                    fg=typer.colors.RED, err=True)
    else:
        typer.secho(f"soloctl {command} — {result.relative_path} differs from a fresh "
                    f"build (drift or a hand edit); rebuild it",
                    fg=typer.colors.RED, err=True)


def _render_lib_status(outcome: StatusOutcome) -> None:
    if outcome.label is None:
        print(f"{outcome.ref}: draft (not an S2-1 record)")
        return
    print(f"{outcome.ref}: {outcome.label}")
    print(f"  artifact:     {outcome.artifact_id}")
    print(f"  revision:     {outcome.revision_id}")
    print(f"  approval:     {outcome.approval_state}")
    scope = f", {outcome.verification_scope}" if outcome.verification_scope else ""
    print(f"  verification: {outcome.verification_state}{scope}")
    if outcome.superseded_by:
        print(f"  superseded by {outcome.superseded_by}")


def _refusal_written(dry_run: bool, what: str) -> str:
    """What a secret refusal left behind: nothing on a dry run; on a real
    run, no {what}, only the refusal's audit (step 23: label and line, never
    the content)."""
    if dry_run:
        return "Nothing was written."
    return (f"Nothing was written except the audit of this refusal (no {what}; "
            f"the ledger records the pattern label and line, never the content).")


def _audit_incomplete(exc: AuditIncompleteError,
                      render: Callable[[Any], None] | None = None) -> NoReturn:
    """Exit 10 (docs/soloctl-ledger-v1.md §6): show what was done (or what
    was refused), then name the missing audit trace."""
    if exc.outcome is not None and render is not None:
        render(exc.outcome)
    elif exc.refusal is not None:
        typer.secho(f"REFUSED: {exc.refusal}", fg=typer.colors.RED, err=True)
    typer.secho(f"AUDIT INCOMPLETE: {exc}", fg=typer.colors.RED, err=True)
    raise typer.Exit(EXIT_AUDIT_INCOMPLETE)


def _run_lib_op(fn: Callable[[], T], render: Callable[[Any], None] | None = None) -> T:
    """Run a `lib` service call. Exit 1 for a refusal (with the typed
    refusal code when the records refused), EXIT_NOT_PASSED when `approve`
    recorded a failed/pending verification and stopped, 10 when an audit
    trace couldn't be appended."""
    from .approval import EXIT_NOT_PASSED
    try:
        return fn()
    except AuditIncompleteError as exc:
        _audit_incomplete(exc, render)
    except VerificationNotPassedError as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_NOT_PASSED)
    except RecordRefusedError as exc:
        typer.secho(f"REFUSED [{exc.refusal_code}]: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    except SoloctlError as exc:
        typer.secho(f"ERROR: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


def _status(status: str) -> str:
    return "" if status in ("draft", "approved") else f"  ({status.upper()})"


def _render_tag_change(verb: str, change: tags_svc.TagChange) -> None:
    print(f"soloctl tag {verb} — {change.ref}")
    if change.changed:
        print(f"  {verb + ('ed' if verb == 'add' else 'd')}: {', '.join(change.changed)}")
    if change.unchanged:
        already = "already tagged" if verb == "add" else "not tagged"
        print(f"  {already}: {', '.join(change.unchanged)}")
    print(f"  tags: {', '.join(change.tags) or '(none)'}")
    if not change.written:
        print("  nothing to do")


def _render_member_change(verb: str, change: collections_svc.MemberChange) -> None:
    print(f"soloctl collection {verb} — {change.collection.name}")
    for ref in change.changed:
        print(f"  {verb + ('ed' if verb == 'add' else 'd')}: {ref}")
    for ref in change.unchanged:
        print(f"  {'already a member' if verb == 'add' else 'not a member'}: {ref}")
    print(f"  members: {len(change.collection.members)}")
    if not change.written:
        print("  nothing to do")


def _run_library_op(fn: Callable[[], T], render: Callable[[Any], None] | None = None) -> T:
    """Run a tag/collection service call; every domain refusal exits 1, a
    missing audit trace 10."""
    try:
        return fn()
    except AuditIncompleteError as exc:
        _audit_incomplete(exc, render)
    except SoloctlError as exc:
        typer.secho(f"ERROR: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
@app.command()
def init(
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Initialize the filesystem library."""
    config = _resolve_config(library)
    try:
        result = perform_init(config)
    except SoloctlError as exc:
        typer.secho(f"ERROR: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    _render_init(result)


@app.command(name="import")
def import_(
    path: Path = typer.Argument(..., help="Markdown file or chat export to import"),
    adapter: str = typer.Option(None, "--adapter", help="Explicit importer override, e.g. chatgpt-v1"),
    conversation: str = typer.Option(
        None, "--conversation", "--conv",
        help="Select a conversation by id, exact title, or unambiguous title substring"),
    title: str = typer.Option(None, "--title", help="Override the transcript title"),
    list_only: bool = typer.Option(False, "--list", help="List conversations found in path and exit"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be imported without writing"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
    idempotency_key: str = typer.Option(
        None, "--idempotency-key",
        help="Opt in to idempotent replay: repeating the same key+inputs returns the "
             "stored result instead of re-importing; reusing the key with different "
             "inputs refuses (exit 3). Omit for today's exactly-once-per-invocation behavior."),
) -> None:
    """Import a transcript into the library as canonical markdown."""
    config = _resolve_config(library)
    try:
        if list_only:
            summaries = perform_list(config, path, adapter=adapter)
            _render_list(path, summaries)
            return
        if idempotency_key:
            from .idempotent_import import perform_import_idempotent
            outcome = perform_import_idempotent(
                config, path, idempotency_key=idempotency_key, adapter=adapter,
                title=title, conversation_id=conversation, dry_run=dry_run)
        else:
            outcome = perform_import(config, path, adapter=adapter, title=title,
                                     conversation_id=conversation, dry_run=dry_run)
    except AuditIncompleteError as exc:
        _audit_incomplete(exc, lambda o: _render_import_result(o) if isinstance(o, dict)
                          else _render_import(o))
    except SecretDetected as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED, err=True)
        typer.secho(f"{_refusal_written(dry_run, 'transcript')} Remove the "
                    f"credential from the source and re-run.", err=True)
        raise typer.Exit(2)
    except IdempotencyConflict as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED, err=True)
        typer.secho("This --idempotency-key was already used with different "
                    "inputs. Use a new key, or repeat the exact same inputs.", err=True)
        raise typer.Exit(3)
    except OutcomeUnknown as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED, err=True)
        typer.secho("Reconcile the prior import outcome before retrying this key.", err=True)
        raise typer.Exit(4)
    except SoloctlError as exc:
        typer.secho(f"ERROR: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if isinstance(outcome, dict):
        _render_import_result(outcome)
    else:
        _render_import(outcome)


@app.command(name="compile")
def compile_(
    path: Path = typer.Argument(..., help="Canonical transcript to compile"),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Show the drafts that would be written without writing"),
    include_user: bool = typer.Option(False, "--include-user",
                                      help="Also compile fences from user turns"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Compile a canonical transcript into draft artifacts under artifacts/drafts/."""
    config = _resolve_config(library)
    try:
        outcome = services.perform_compile(config, path, dry_run=dry_run,
                                           include_user=include_user)
    except AuditIncompleteError as exc:
        _audit_incomplete(exc, _render_compile)
    except SecretDetected as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED, err=True)
        typer.secho(f"{_refusal_written(dry_run, 'draft')} Remove the "
                    f"credential from the transcript and re-run.", err=True)
        raise typer.Exit(2)
    except SoloctlError as exc:
        typer.secho(f"ERROR: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    _render_compile(outcome)


@app.command(name="verify")
def verify(
    artifact: str = typer.Argument(..., help="scripts/foo.sh, or the path compile printed"),
    timeout: float = typer.Option(DEFAULT_TIMEOUT, "--timeout", min=0.1,
                                  help="Seconds allowed per external check"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Run an artifact's automatic verification plan and record the result
    under verification/. Exit 0 passed, 5 failed, 6 inconclusive, 1 refused."""
    config = _resolve_config(library)
    try:
        outcome = services.perform_verify(config, artifact, timeout=timeout)
    except AuditIncompleteError as exc:
        _audit_incomplete(exc, _render_verify)
    except SoloctlError as exc:
        typer.secho(f"ERROR: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    _render_verify(outcome)
    raise typer.Exit(VERIFY_EXIT[outcome.report.verdict])


# --------------------------------------------------------------------------- lib
@lib_app.command("approve")
def lib_approve(
    artifact: str = typer.Argument(..., help="scripts/foo.sh, or the path compile printed"),
    supersedes: str = typer.Option(
        None, "--supersedes",
        help="An approved script this one replaces: its approval is revoked and "
             "its file moves to superseded/scripts/"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Approve a draft script through the S2-1 records (approved-unverified).
    Needs operator_actor_id, a filled-in verify-with line and a current
    passing `soloctl verify`. Exit 0 approved, 7 verification recorded as
    failed/pending and not approved, 1 refused."""
    config = _resolve_config(library)
    outcome = _run_lib_op(lambda: services.perform_approve(config, artifact,
                                                           supersedes=supersedes),
                          _render_approve)
    _render_approve(outcome)
    _exit_if_not_rebuilt(outcome.manifest)


@lib_app.command("confirm")
def lib_confirm(
    artifact: str = typer.Argument(..., help="An approved script, e.g. scripts/foo.sh"),
    note: str = typer.Option(None, "--note", help="What you checked (kept as the reason)"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Record your manual verification of an approved script
    (approved-unverified -> approved-verified)."""
    config = _resolve_config(library)
    outcome = _run_lib_op(lambda: services.perform_confirm(config, artifact, note=note),
                          _render_confirm)
    _render_confirm(outcome)
    _exit_if_not_rebuilt(outcome.manifest)


@lib_app.command("publish")
def lib_publish(
    artifact: str = typer.Argument(None, help="An approved script, e.g. scripts/foo.sh"),
    all_: bool = typer.Option(False, "--all", help="Every approved script that should be "
                              "published and isn't"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be published, "
                                 "write nothing"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Publish approved runnable scripts to execution that the current
    policy makes eligible but that were never published (e.g. after
    manual_verification_required changed from true to false). Exit 0 done
    (or nothing to do), 8 published but the manifest couldn't be rebuilt,
    1 refused."""
    if (artifact is None) == (not all_):
        typer.secho("ERROR: name one approved script, or give --all (not both)",
                    fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    config = _resolve_config(library)
    outcome = _run_lib_op(lambda: services.perform_publish(
        config, None if all_ else artifact, dry_run=dry_run), _render_publish)
    _render_publish(outcome)
    _exit_if_not_rebuilt(outcome.manifest)


@lib_app.command("revoke")
def lib_revoke(
    artifact: str = typer.Argument(..., help="An approved script, e.g. scripts/foo.sh"),
    reason: str = typer.Option(..., "--reason", help="Why it is revoked (one line)"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Revoke an approved script through the records; the file moves to
    revoked/scripts/ and its name is never reused."""
    config = _resolve_config(library)
    outcome = _run_lib_op(lambda: services.perform_revoke(config, artifact, reason=reason),
                          _render_revoke)
    _render_revoke(outcome)
    _exit_if_not_rebuilt(outcome.manifest)


@lib_app.command("reproject")
def lib_reproject(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the changes, write nothing"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Rebuild approved/, revoked/ and superseded/ from the S2-1 records,
    finishing what an interrupted approve/confirm/revoke/supersede left.
    Only replaces or removes soloctl's own copies of the same revision; any
    other file refuses the run with nothing written. Exit 0 done, 8 done but
    the manifest couldn't be rebuilt, 1 refused."""
    config = _resolve_config(library)
    outcome = _run_lib_op(lambda: services.perform_reproject(config, dry_run=dry_run),
                          _render_reproject)
    _render_reproject(outcome)
    _exit_if_not_rebuilt(outcome.manifest)


@lib_app.command("status")
def lib_status(
    artifact: str = typer.Argument(..., help="scripts/foo.sh, or a path in the library"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Show what the S2-1 records say about an artifact (read-only)."""
    from .approval import artifact_status
    config = _resolve_config(library)
    _render_lib_status(_run_lib_op(lambda: artifact_status(config, artifact)))


# ------------------------------------------------------------ lib list|search|show
_KIND_OPT = typer.Option(None, "--kind", help="scripts, prompts or runbooks")
_LANGUAGE_OPT = typer.Option(None, "--language",
                             help="bash, markdown, powershell, python or sql")
_STATE_OPT = typer.Option(None, "--state", help="draft, approved (either approved "
                          "label), approved-unverified or approved-verified")
_TAG_OPT = typer.Option(None, "--tag", help="Only artifacts with this tag")
_COLLECTION_OPT = typer.Option(None, "--collection",
                               help="Only members of this collection")
_RISK_OPT = typer.Option(None, "--risk", help="Only artifacts with this risk flag")
_JSON_OPT = typer.Option(False, "--json", help="Print JSON instead of text")


def _print_json(doc: Any) -> None:
    import json
    print(json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False))


def _render_entries(command: str, result: Any, *, descriptions: bool) -> None:
    n = len(result.entries)
    print(f"soloctl {command} — {n} of {result.total} artifact"
          f"{'s' if result.total != 1 else ''}")
    if not result.entries:
        print("  (no matches)")
        return
    width = max(len(e["ref"]) for e in result.entries)
    for e in result.entries:
        extra = []
        if e["tags"]:
            extra.append(f"tags: {', '.join(e['tags'])}")
        if e["risk_flags"]:
            extra.append(f"risk: {', '.join(e['risk_flags'])}")
        tail = f"  {'; '.join(extra)}" if extra else ""
        print(f"  {e['ref']:<{width}}  {e['state']:<19}  {e['language']:<10}{tail}".rstrip())
        if descriptions and e["description"]:
            print(f"      {e['description']}")


def _render_show(outcome: Any) -> None:
    print(f"{outcome.ref}: {outcome.state}")
    print(f"  path:         {outcome.path}")
    print(f"  language:     {outcome.language or '(unknown)'}")
    print(f"  tags:         {', '.join(outcome.tags) or '(none)'}")
    print(f"  collections:  {', '.join(outcome.collections) or '(none)'}")
    if outcome.records is not None:
        r = outcome.records
        scope = f", {r['verification_scope']}" if r["verification_scope"] else ""
        print(f"  artifact:     {r['artifact_id']}")
        print(f"  revision:     {r['revision_id']}")
        print(f"  approval:     {r['approval_state']}")
        print(f"  verification: {r['verification_state']}{scope}")
        if r["superseded_by"]:
            print(f"  superseded by {r['superseded_by']}")
    else:
        print("  records:      none (a draft is not an S2-1 record)")
    if outcome.execution is not None:
        x = outcome.execution
        if x["runnable"]:
            print("  runnable:     yes")
        else:
            print(f"  runnable:     no — {', '.join(x['not_runnable_reasons'])}")
        pub = x["publication"]
        print(f"  publication:  {pub['id'] + ' (' + pub['channel'] + ')' if pub else '(none)'}")
    if outcome.header:
        print("  header:")
        width = max(len(k) for k, _ in outcome.header) + 1
        for key, value in outcome.header:
            print(f"    {key + ':':<{width}} {value}")


@lib_app.command("list")
def lib_list(
    kind: str = _KIND_OPT, language: str = _LANGUAGE_OPT, state: str = _STATE_OPT,
    tag: str = _TAG_OPT, collection: str = _COLLECTION_OPT, risk: str = _RISK_OPT,
    as_json: bool = _JSON_OPT,
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """List drafts and approved artifacts, optionally filtered (read-only;
    built from the library as it is now, not from index.json)."""
    from .browse import list_artifacts
    from .library.query import Filters
    config = _resolve_config(library)
    filters = Filters(kind, language, state, tag, collection, risk)
    result = _run_lib_op(lambda: list_artifacts(config, filters))
    if as_json:
        _print_json(result.as_dict())
    else:
        _render_entries("lib list", result, descriptions=False)


@lib_app.command("search")
def lib_search(
    terms: list[str] = typer.Argument(..., help="Words that must all match "
                                      "(ref, description, tags, collections, risk "
                                      "flags, language, kind or state)"),
    kind: str = _KIND_OPT, language: str = _LANGUAGE_OPT, state: str = _STATE_OPT,
    tag: str = _TAG_OPT, collection: str = _COLLECTION_OPT, risk: str = _RISK_OPT,
    as_json: bool = _JSON_OPT,
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Find drafts and approved artifacts by their metadata (read-only;
    case-insensitive; not full-text: grep the library for that)."""
    from .browse import search_artifacts
    from .library.query import Filters
    config = _resolve_config(library)
    filters = Filters(kind, language, state, tag, collection, risk)
    result = _run_lib_op(lambda: search_artifacts(config, terms, filters))
    if as_json:
        _print_json(result.as_dict())
    else:
        _render_entries("lib search", result, descriptions=True)


@lib_app.command("show")
def lib_show(
    artifact: str = typer.Argument(..., help="scripts/foo.sh, or a path in the library"),
    as_json: bool = _JSON_OPT,
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Show one artifact in any state: header, tags, collections, the S2-1
    records and whether the manifest lets it run (read-only)."""
    from .browse import show_artifact
    config = _resolve_config(library)
    outcome = _run_lib_op(lambda: show_artifact(config, artifact))
    if as_json:
        _print_json(outcome.as_dict())
    else:
        _render_show(outcome)


# ---------------------------------------------------------------------- manifest
@manifest_app.command("build")
def manifest_build(
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Write library/manifest.json from the S2-1 records (atomic,
    deterministic). Exit 0 written or unchanged, 1 refused (nothing written)."""
    config = _resolve_config(library)

    def render(result: BuildResult) -> None:
        _render_build("manifest build", result)
    render(_run_lib_op(lambda: services.perform_manifest_build(config), render))


@manifest_app.command("check")
def manifest_check(
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Rebuild the manifest in memory and compare it with the file. Exit 0
    up to date, 9 differs or missing, 1 refused. Writes nothing."""
    from .catalog import check_manifest
    config = _resolve_config(library)
    result = _run_lib_op(lambda: check_manifest(config))
    _render_check("manifest check", result)
    if not result.up_to_date:
        raise typer.Exit(EXIT_DRIFT)


def _render_log(result: Any, *, details: bool) -> None:
    shown, matched = len(result.entries), result.matched
    more = f" (the last {shown} of {matched} matching)" if shown < matched else ""
    print(f"soloctl log — {matched} entr{'y' if matched == 1 else 'ies'}{more}")
    if not result.entries:
        print("  (no matching entries)")
        return
    width = max(len(e.entry["action"]) for e in result.entries)
    for item in result.entries:
        e = item.entry
        when = f"{e['ts'][:10]} {e['ts'][11:19]}"
        code = f"  exit {e['exit']}" if "exit" in e else ""
        print(f"  {when}  {e['status']:<7}  {e['action']:<{width}}  {e['target']}{code}")
        if e.get("note"):
            print(f"      note: {e['note']}")
        if details:
            import json
            for key in ("params", "links", "artifacts"):
                if e.get(key):
                    print(f"      {key}: {json.dumps(e[key], ensure_ascii=False, sort_keys=True)}")
            print(f"      id: {e['id']}  actor: {e['actor']}  ({item.file}:{item.line})")


@app.command("log")
def log(
    action: str = typer.Option(None, "--action",
                               help="An action, or a dotted prefix (lib.tag matches "
                                    "lib.tag.add and lib.tag.remove)"),
    artifact: str = typer.Option(None, "--artifact",
                                 help="scripts/foo.sh: entries that name this artifact"),
    target: str = typer.Option(None, "--target",
                               help="An exact target, e.g. collection:kit or library"),
    status: str = typer.Option(None, "--status", help="ok, fail, denied, error or partial"),
    since: str = typer.Option(None, "--since",
                              help="YYYY-MM-DD, or an ISO timestamp with an offset"),
    until: str = typer.Option(None, "--until",
                              help="YYYY-MM-DD, or an ISO timestamp with an offset"),
    limit: int = typer.Option(50, "--limit", help="Show the most recent N (0 = all)"),
    details: bool = typer.Option(False, "--details",
                                 help="Also print params, links, artifacts and ids"),
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Show the v1 ledger, oldest first (read-only; no actor needed)."""
    from .ledger_log import LogFilters, parse_bound, read_log
    config = _resolve_config(library)

    def run() -> Any:
        filters = LogFilters(
            action=action, target=target, status=status,
            since=parse_bound("since", since) if since is not None else None,
            until=parse_bound("until", until) if until is not None else None)
        return read_log(config, filters, limit=limit, artifact_arg=artifact)
    result = _run_lib_op(run)
    if as_json:
        _print_json(result.as_dict())
    else:
        _render_log(result, details=details)


@app.command("reindex")
def reindex(
    check: bool = typer.Option(False, "--check",
                               help="Compare with a fresh build instead of writing"),
    library: Path = typer.Option(None, "--library", help="Library root directory"),
) -> None:
    """Rebuild library/index.json (soloctl.index/1): drafts and approved
    artifacts for search. Exit 0 done/up to date, 9 (--check) differs or
    missing, 1 refused (nothing written)."""
    from .catalog import check_index
    config = _resolve_config(library)
    if check:
        result = _run_lib_op(lambda: check_index(config))
        _render_check("reindex --check", result)
        if not result.up_to_date:
            raise typer.Exit(EXIT_DRIFT)
        return

    def render(result: BuildResult) -> None:
        _render_build("reindex", result)
    render(_run_lib_op(lambda: services.perform_reindex(config), render))


@app.command("doctor")
def doctor(
    library: Path = typer.Option(None, "--library", help="Library root directory"),
    as_json: bool = _JSON_OPT,
) -> None:
    """Check whether soloctl is ready for live use: config, operator actor,
    library, verification tools, manifest/index, records, publications and
    the ledger. Read-only; needs no actor. Exit 0 ready (warnings allowed),
    1 if any check failed."""
    from .doctor import run_doctor
    report = run_doctor(library=library)
    if as_json:
        _print_json(report.as_dict())
    else:
        origin = f" ({report.config_origin})" if report.config_path else ""
        print(f"soloctl doctor — library {report.library_root or '(unknown)'}")
        print(f"  config: {report.config_path or '(defaults)'}{origin}")
        marks = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
        colors = {"ok": None, "warn": typer.colors.YELLOW, "fail": typer.colors.RED}
        for check in report.checks:
            typer.secho(f"  {marks[check.status]}  {check.area:<12} {check.summary}",
                        fg=colors[check.status])
            if check.hint and check.status != "ok":
                print(f"{'':20}→ {check.hint}")
            elif check.hint:
                print(f"{'':20}  {check.hint}")
        failed, warned = len(report.failed), len(report.warnings)
        verdict = "not ready" if failed else "ready"
        print(f"{verdict}: {failed} failed, {warned} warning(s)")
    if report.failed:
        raise typer.Exit(1)


# --------------------------------------------------------------------------- tag
_LIBRARY_OPT = typer.Option(None, "--library", help="Library root directory")


@tag_app.command("add")
def tag_add(
    artifact: str = typer.Argument(..., help="scripts/foo.sh, or the path compile printed"),
    tags: list[str] = typer.Argument(..., help="One or more tags (a-z, 0-9, '-')"),
    library: Path = _LIBRARY_OPT,
) -> None:
    """Add tags to a compiled artifact (draft or approved)."""
    config = _resolve_config(library)

    def render(change: tags_svc.TagChange) -> None:
        _render_tag_change("add", change)
    render(_run_library_op(
        lambda: services.perform_tag_change(config, "add", artifact, tags), render))


@tag_app.command("remove")
def tag_remove(
    artifact: str = typer.Argument(..., help="scripts/foo.sh, or the path compile printed"),
    tags: list[str] = typer.Argument(..., help="One or more tags"),
    library: Path = _LIBRARY_OPT,
) -> None:
    """Remove tags from an artifact (also works once the file is gone)."""
    config = _resolve_config(library)

    def render(change: tags_svc.TagChange) -> None:
        _render_tag_change("remove", change)
    render(_run_library_op(
        lambda: services.perform_tag_change(config, "remove", artifact, tags), render))


@tag_app.command("list")
def tag_list(
    artifact: str = typer.Argument(None, help="Show this artifact's tags"),
    tag: str = typer.Option(None, "--tag", help="Show the artifacts carrying this tag"),
    library: Path = _LIBRARY_OPT,
) -> None:
    """List all tags, one artifact's tags, or the artifacts with a tag."""
    config = _resolve_config(library)
    if artifact and tag:
        typer.secho("ERROR: give an artifact or --tag, not both", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if artifact:
        one = _run_library_op(lambda: tags_svc.artifact_tags(config, artifact))
        print(f"{one.ref}: {', '.join(one.tags) or '(no tags)'}{_status(one.status)}")
    elif tag:
        hits = _run_library_op(lambda: tags_svc.artifacts_with_tag(config, tag))
        print(f"soloctl tag list — {tag}: {len(hits)} artifact{'s' if len(hits) != 1 else ''}")
        for h in hits:
            print(f"  {h.ref}{_status(h.status)}")
    else:
        index = _run_library_op(lambda: tags_svc.all_tags(config))
        print(f"soloctl tag list — {len(index)} tag{'s' if len(index) != 1 else ''}")
        for name, refs in index.items():
            print(f"  {name:<24} {len(refs)}")


# ------------------------------------------------------------------- collection
@collection_app.command("create")
def collection_create(
    name: str = typer.Argument(..., help="Collection name (a-z, 0-9, '-')"),
    title: str = typer.Option(None, "--title", help="Human-readable title"),
    description: str = typer.Option(None, "--description", help="What the collection is for"),
    library: Path = _LIBRARY_OPT,
) -> None:
    """Create an empty collection (a no-op if it already exists unchanged)."""
    config = _resolve_config(library)

    def render(change: collections_svc.CollectionChange) -> None:
        state = "created" if change.created else "already exists"
        print(f"soloctl collection create — {name}: {state}")
    render(_run_library_op(lambda: services.perform_collection_create(
        config, name, title=title, description=description), render))


@collection_app.command("add")
def collection_add(
    name: str = typer.Argument(..., help="Collection name"),
    artifacts: list[str] = typer.Argument(..., help="Artifacts to append, in order"),
    library: Path = _LIBRARY_OPT,
) -> None:
    """Append artifacts to a collection."""
    config = _resolve_config(library)

    def render(change: collections_svc.MemberChange) -> None:
        _render_member_change("add", change)
    render(_run_library_op(
        lambda: services.perform_member_change(config, "add", name, artifacts), render))


@collection_app.command("remove")
def collection_remove(
    name: str = typer.Argument(..., help="Collection name"),
    artifacts: list[str] = typer.Argument(..., help="Members to remove"),
    library: Path = _LIBRARY_OPT,
) -> None:
    """Remove members from a collection (also works once a file is gone)."""
    config = _resolve_config(library)

    def render(change: collections_svc.MemberChange) -> None:
        _render_member_change("remove", change)
    render(_run_library_op(
        lambda: services.perform_member_change(config, "remove", name, artifacts), render))


@collection_app.command("show")
def collection_show(
    name: str = typer.Argument(..., help="Collection name"),
    library: Path = _LIBRARY_OPT,
) -> None:
    """Show a collection's members and their status."""
    config = _resolve_config(library)
    view = _run_library_op(lambda: collections_svc.show_collection(config, name))
    c = view.collection
    print(f"soloctl collection show — {c.name}" + (f": {c.title}" if c.title else ""))
    if c.description:
        print(f"  {c.description}")
    if not view.members:
        print("  (no members)")
    for i, m in enumerate(view.members, 1):
        print(f"  {i:>3}. {m.ref}{_status(m.status)}")


@collection_app.command("list")
def collection_list(library: Path = _LIBRARY_OPT) -> None:
    """List collections."""
    config = _resolve_config(library)
    found = _run_library_op(lambda: collections_svc.list_collections(config))
    print(f"soloctl collection list — {len(found)} collection{'s' if len(found) != 1 else ''}")
    for c in found:
        print(f"  {c.name:<24} {len(c.members):>3} members  {c.title}")


@app.command()
def version() -> None:
    """Print version."""
    print(f"soloctl {__version__}")


if __name__ == "__main__":
    app()
