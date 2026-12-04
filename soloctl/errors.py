"""Domain-specific exceptions. Every message names the failing path/value and
the corrective action, so a raised error is actionable without a traceback."""
from __future__ import annotations


class SoloctlError(Exception):
    """Base class for all soloctl domain errors."""


class ConfigError(SoloctlError):
    """Configuration file is missing, malformed, or fails validation."""


class LibraryError(SoloctlError):
    """The filesystem library is in an unexpected or unusable state."""


class PathEscapesLibraryError(LibraryError):
    """A resolved path fell outside the configured library root."""


class InvalidNameError(LibraryError):
    """A tag or collection name isn't a lower-case slug. Refused, never
    silently rewritten: the message suggests the slug form."""


class UnknownArtifactError(LibraryError):
    """An artifact argument doesn't name a soloctl draft or approved
    artifact (bad form, no such file, or no `compiled:` stamp)."""


class AmbiguousArtifactError(LibraryError):
    """The same `<kind>/<filename>` exists in both drafts/ and approved/ —
    a broken library invariant. Refused rather than picking one."""


class StaleReferenceError(LibraryError):
    """A stored reference's `compiled:` stamp doesn't match the file now at
    that name: the name was reused by a different compile. Never re-attached
    silently; remove the stale entry first."""


class UnknownCollectionError(LibraryError):
    """No `collections/<name>.json` exists."""


class CollectionConflictError(LibraryError):
    """`collection create` named an existing collection with a different
    title or description."""


class RegistryCorruptError(LibraryError):
    """tags.json or a collection file isn't valid soloctl JSON. Refused, and
    never overwritten: fix or remove the file by hand."""


class CatalogError(LibraryError):
    """The manifest or the search index can't be built from the library's
    current state (WP5c), e.g. a file in drafts/ that isn't a compiled
    soloctl artifact. Refused; nothing is written."""


class InvalidFilterError(LibraryError):
    """A `lib list` / `lib search` filter or search term can't match
    anything by construction (an unknown kind, language or state, an
    invalid tag or collection name, an empty term). Refused rather than
    answered with an empty list that looks like "nothing there"."""


class TranscriptError(SoloctlError):
    """Base class for canonical transcript rendering/parsing errors."""


class TranscriptParseError(TranscriptError):
    """Canonical transcript markdown could not be parsed."""


class ImporterError(SoloctlError):
    """Base class for importer/registry errors."""


class ImporterNotFoundError(ImporterError):
    """An explicit --adapter override did not match any registered importer."""


class AmbiguousImporterError(ImporterError):
    """More than one importer reported the same top confidence for an input,
    or more than one conversation within an input matched a selector."""


class UnsupportedInputError(ImporterError):
    """No registered importer recognized the input."""


class ImporterSchemaError(ImporterError):
    """An importer recognized the input format but a mandatory structure
    was missing, the wrong type, or otherwise did not match the schema this
    adapter version understands."""


class ConversationNotFoundError(ImporterError):
    """--conversation named neither an id, an exact title, nor an
    unambiguous title substring present in the input."""


class CompilerError(SoloctlError):
    """Base class for extractor/classifier errors."""


class UnknownLanguageError(CompilerError):
    """`extract(only=...)` named a language the classifier never produces —
    usually an emitter name ("runbook") or a raw fence label ("pwsh") passed
    where a normalized language ("markdown", "powershell") was expected."""

    def __init__(self, unknown: list[str], supported: list[str]) -> None:
        self.unknown = unknown
        self.supported = supported
        super().__init__(
            f"unknown extractor language(s) {unknown}: `only` takes normalized "
            f"language names, one of {supported}"
        )


class EmitterError(SoloctlError):
    """Base class for emitter protocol/registry errors."""


class UnsupportedEmitterError(EmitterError):
    """No enabled emitter supports a candidate (reason code
    `unsupported-emitter`). Not a bug: enable the emitter in soloctl.toml's
    `enabled_emitters`, or accept that the candidate is skipped."""

    reason = "unsupported-emitter"

    def __init__(self, lang: str, artifact_type: str, location: str,
                 detail: str = "") -> None:
        self.lang = lang
        self.artifact_type = artifact_type
        self.location = location
        super().__init__(
            f"{self.reason}: no enabled emitter supports a {artifact_type!r} "
            f"candidate in language {lang!r} at {location}"
            + (f" ({detail})" if detail else "")
            + ". Enable a matching emitter in soloctl.toml `enabled_emitters`."
        )


class EmitterConfigurationError(EmitterError):
    """The emitter set itself is wrong: duplicate names, an unknown emitter
    named in `enabled_emitters`, or more than one emitter claiming the same
    candidate. An internal configuration bug — never resolved by guessing."""


class VerificationError(SoloctlError):
    """Automatic verification couldn't produce a trustworthy result: the
    artifact is unreadable or not UTF-8, it changed while checks ran, no
    built-in emitter produces its kind/extension, or a stored result can't be
    written. Nothing is recorded; the message says what to fix."""


class MissingOperatorActorError(ConfigError):
    """An event-writing command needs `operator_actor_id` in soloctl.toml
    and it isn't set (docs/soloctl-ledger-v1.md §5: import, compile, verify,
    tag/collection changes, `lib *`, `manifest build`, `reindex`). Raised
    before any work; soloctl never generates or guesses an actor ID. Dry runs
    and read-only commands don't need it."""


class MissingInstanceError(LibraryError):
    """The library has no usable `instance.json` (`soloctl.instance/1`), so
    there is no `producer.instance_id` for its `ucc.event`s. Raised before
    any work; `soloctl init` creates the file (it is idempotent and adds it
    to older libraries). soloctl never invents a per-event instance ID."""


class LedgerError(SoloctlError):
    """The v1 ledger writer was given an entry it can't write (an invalid
    `status`, or a field of the wrong type). A programming error at the
    edge; nothing was appended."""


class LedgerWriteError(LedgerError):
    """Appending to `library/ledger/YYYY-MM.jsonl` failed (the directory or
    file couldn't be created or written, or the write was short). Raised,
    never swallowed: docs/soloctl-ledger-v1.md §1 and §6."""


class LedgerReadError(LedgerError):
    """`soloctl log` found a ledger line it can't read as a v1 entry (not
    JSON, not an object, another `v`, or a required field missing or of
    the wrong type). Refused with the file and line, never skipped: an
    audit view that silently drops lines would misreport the history."""


class AuditIncompleteError(SoloctlError):
    """Exit 10 (docs/soloctl-ledger-v1.md §6): the command ran (a change was
    made, or a refusal was decided) but at least one audit trace couldn't be
    appended. Nothing is rolled back. `missing` names each missing trace;
    `outcome` carries the command's result when the change succeeded, and
    `refusal` the original refusal when the command was refused."""

    def __init__(self, message: str, *, missing: tuple[str, ...],
                 outcome: object = None,
                 refusal: BaseException | None = None) -> None:
        self.missing = missing
        self.outcome = outcome
        self.refusal = refusal
        super().__init__(message)


class ApprovalError(SoloctlError):
    """Base class for `soloctl lib approve|confirm|revoke` refusals (WP5b).
    Unless a subclass says otherwise, nothing was written."""


class UnsupportedApprovalKindError(ApprovalError):
    """Only `scripts/…` can be approved: the vendored ucc-contracts v0.3.5
    `ucc.artifact` allows only `artifact_type: "script"` (operator-locked
    2026-11-29). Prompts and runbooks stay drafts; there is no folder-based
    fallback."""


class VerifyWithPlaceholderError(ApprovalError):
    """The draft's `verify-with:` header line is missing or still the
    `(fill in before approve)` placeholder (COMPILER_PLAN §2)."""


class VerificationNotCurrentError(ApprovalError):
    """No `soloctl verify` result describes the draft as it is now: none was
    recorded, the file changed since (sha256 or `compiled:` stamp differ),
    or the result predates the current verification plan."""


class VerificationNotPassedError(ApprovalError):
    """The current verify result is `failed` or `inconclusive`. Unlike the
    other refusals, records *were* written: the revision and a `ucc.verification`
    record (`failed`, or `pending` for inconclusive). No approval was."""

    def __init__(self, message: str, *, verdict: str, verification_state: str,
                 revision_id: str, verification_id: str) -> None:
        self.verdict = verdict
        self.verification_state = verification_state
        self.revision_id = revision_id
        self.verification_id = verification_id
        super().__init__(message)


class ApprovalStateError(ApprovalError):
    """The artifact isn't in a state the command acts on: approving an
    already-approved, revoked or superseded artifact, or confirming/revoking
    one that isn't approved."""


class ProjectionMismatchError(ApprovalError):
    """A file in approved/, revoked/ or superseded/ doesn't match the S2-1
    records it names (its revision's content with the review line the records
    imply). The records are the authority; the file was edited or copied."""


class RecordRefusedError(ApprovalError):
    """The ArtifactPort or record store refused. Carries the typed
    `ucc_contracts` refusal code (`refusal_code`, its string value)."""

    def __init__(self, message: str, *, refusal_code: str,
                 retryable: bool = False) -> None:
        self.refusal_code = refusal_code
        self.retryable = retryable
        super().__init__(message)


class RecordStateError(ApprovalError):
    """The records hold a combination soloctl can't map onto its approval
    labels (e.g. an active approval whose latest verification isn't
    `passed`). Refused rather than guessed."""


class SecretDetected(SoloctlError):
    """Raised the instant a secret pattern matches. Aborts the whole
    operation before anything is written — refusal, not redaction."""

    def __init__(self, label: str, line: int, path: str) -> None:
        self.label = label
        self.line = line
        self.path = path
        super().__init__(
            f"secret [{label}] at {path}:{line} — refusing entire input"
        )


class IdempotencyConflict(SoloctlError):
    """An idempotency_key was reused with a different request body (M-b,
    D2). Carries the typed ucc.problem so callers can surface it directly."""

    def __init__(self, problem: dict) -> None:
        self.problem = problem
        super().__init__(problem["message"])


class OutcomeUnknown(SoloctlError):
    """A prior idempotent dispatch may have run and needs reconciliation."""

    def __init__(self, problem: dict) -> None:
        self.problem = problem
        super().__init__(problem["message"])
