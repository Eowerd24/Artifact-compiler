# AGENTS.md

Guidance for any coding agent (Codex, Claude Code, etc.) working in this repository.
This is one of three UCC Stage-1 repos: **`nodectl`**, **`Artifact-compiler`**, **`VM-Factory`**.
This copy is trimmed to Artifact-compiler's own block — see the shared `/UCC/AGENTS.md` template
(one directory up from the three repo clones) for the other two repos' blocks and for what to
re-sync here if the shared core changes.

> **M-c note:** this repo had no `AGENTS.md`/`CLAUDE.md` before this change — only
> `HANDOFF_NOTES.md` (WP1/WP2 handoff record for the extractor/importer feature work, predates
> and is orthogonal to the UCC conformance work below — reviewed for contradictions with the
> locked baseline and found to have none; it's accurate as historical record and doesn't touch
> ports/fences/envelopes at all). Both files added fresh, not reconciled from a stale prior
> version, unlike nodectl's.

---

## 0. What this repo is

A standalone-usable Artifact Compiler on the post-fork Stage 2 line. S2-1 additively introduces this owner’s canonical Artifact records and real in-process `ArtifactPort`; it does not turn this repo into the UCC product. Contract baseline: immutable tag `ucc-contracts` `v0.3.5` (tag on `31e3019`), vendored as the exact D8 export set under `third_party/ucc-contracts/` (git tree `a9f92582a89c94ab699f3d6e1fb7701b67b7f4a7`) and declared in `pyproject.toml`. `main` vendored `v0.3.0` until 2026-12-04. On 2026-12-04, at the operator's direction, the UCC Stage 3 line (`ucc-stage3-base`: S3-1 installable package, S3-2a typed `OUTCOME_UNKNOWN` for a retained `unknown` idempotency row, the v0.3.4 then v0.3.5 re-vendor) was merged into `main`, together with every other branch, so `main` is the only branch. That line's history is kept in `main`; it also continues in the UCC repository `Eowerd24/ucc` under `packages/artifact-compiler/` (decision D16; tag `ucc-standalone-final`). `docs/roadmap/STAGE-3-UCC-SCOPE.md` is kept as its historical scope record; it doesn't govern `main`.

Two documents outrank this file and each other in this order — read them before non-trivial work:

1. `docs/roadmap/UCC-Shared-Roadmap-To-Fork.md` — the plan, gates, and the path to fork (§8).
2. `docs/reference/UCC-Standards-and-Layout-Reference.md` — the conventions everything conforms to.

**If this file disagrees with those, they win.** If the vendored `ucc-contracts` disagrees with
any prose, the code wins. Do not re-litigate decisions already locked in the roadmap's decisions
table (D1–D6) or its conflict-resolution table.

---

## 1. Stage 2 guardrails — non-negotiable rules

1. **Stage 2 scope is NARROW.** This repo may implement AC-owned canonical records and its real in-process `ArtifactPort`. Do **not** build the UCC product here, merge repos, add a broker/network service/server database, or write another owner’s canonical root.
2. **Fail closed over fabricate.** If you lack a real ID, hash, token, publication state, or
   record, refuse with a typed `ucc.problem` — never invent one. This is the same principle
   behind the vault and dry-run fixes; apply it everywhere, especially in port methods.
3. **No trusted-path arbitrary shell. No cross-module canonical writes.** Legacy raw-command and
   direct-infra paths survive only as **fenced, standalone-only diagnostics** and must never be
   reachable from a port. See §3 below for the exact fenced symbols.
4. **Fences are enforced by AST call-site tests, not substrings.** Mentioning a fenced symbol in a
   docstring is fine; adding a real call to it will (correctly) fail the guard. **Never "fix" a
   failing fence test by weakening it to text matching** — that regression already happened once
   and was reverted. If a fence test fails, you added a real forbidden call; remove it.
5. **`ucc-contracts` is vendored and pinned.** Never hand-edit schemas, ID rules, lifecycle
   tables, or refusal codes locally. If the contract needs to change, it changes upstream first. A pre-release dependent branch may pin an exact upstream development commit; released branches advance only by a deliberate immutable tag and re-vendor.
6. **Standalone stays usable.** Every change is additive or a fenced relocation. Never remove this
   repo's independent CLI/run path or its existing tests.
7. **Six-field format for every change**, in the PR/patch description:
   current evidence / target contract / smallest conforming change / compatibility impact /
   tests / migration or fallback.
8. **Delivery is via reviewed branches.** Keep upstream contracts and dependent repo changes in separate commits/PRs; pin the dependency SHA exactly; never move a release tag.
9. **Keep the docs in lockstep.** If you change the schema set or a gate's state, update the
   roadmap (§2/§8) and standards reference (§17) in the same change.

### Event / envelope conventions

- Each repo **dual-writes**: the legacy ledger/audit line **and** a schema-conformant `ucc.event`,
  never one instead of the other. The legacy writer stays byte-for-byte as-is.
- `ucc.event.causation_id` is **omitted when absent, never `null`** (unlike `ucc.request`, the event
  schema's `causation_id` is not nullable).
- `producer_sequence` is per-producer, not globally ordered; it is not race-safe under concurrent
  writers (matches the legacy ledgers — do not claim otherwise).
- S2-1 Artifact records and their mutation events use real canonical ULIDs. Legacy transcript-import event subjects remain documented operation placeholders until the later S2-5 cutover; do not treat those as Artifact IDs.

---

## 2. Making a change here

- Start from the current HEAD; run the full suite **before** touching anything and report the count.
- Make the smallest conforming change. Prefer additive files (new test, new module) over edits to
  load-bearing or vendored code — and verify a "this is vendored, don't touch it" comment is
  actually still true before trusting it.
- Re-run the full suite in an **independent fresh clone** before delivering — not just the working
  copy you edited.
- Write the six-field description. State compatibility impact honestly (operational changes count,
  e.g. "connecting to an un-pinned host now hard-fails").

---

## 3. This repo — Artifact-compiler

- **Shape:** package `soloctl` + Typer CLI; thin service layer; transcript IR / importers /
  extractor. Vendored `third_party/ucc-contracts/`. See `HANDOFF_NOTES.md` for the WP1/WP2 feature
  history (extractor, ChatGPT/Claude importers) — that work is independent of, and unaffected by,
  everything below.
- **Dry-run invariant (never regress):** a dry run performs **no** canonical mutation and appends
  **no** event — including the secret-refusal path (the `_log_import_event` call stays behind
  `if not dry_run:`). A real (non-dry) refusal must still audit.
- **Ports (S2-1):** `soloctl/artifact_port.py` implements all 7 methods over `soloctl/artifact_store.py`. Mutations require canonical actor IDs plus idempotency keys; reads return real records; eligibility refuses typed for unpublished/withdrawn/hash/verification/approval/entrypoint failures. Never fabricate an ID, hash, or state.
- **Approval edge (WP5b):** `soloctl/approval.py` (`soloctl lib approve|confirm|revoke|status`) is the only module outside `artifact_port.py` that imports `artifact_port`/`artifact_store` (AST-tested in `tests/test_approval.py`). It mutates records through `ArtifactPort`, except `artifact_store.record_verification` (the port has no verification method). The compile core, tags, collections, `soloctl/verification/` and `config.py` stay contract-free. `approved/`, `revoked/<kind>/` and `superseded/<kind>/` are projections; see HANDOFF_NOTES.md "Work Package 5b".
- **Manifest, publication, index (WP5c):** `lib confirm` (or `lib approve` with `manual_verification_required = false`) publishes runnable languages through `ArtifactPort.publish_revision`. `library/manifest.json` (`soloctl.manifest/1`, `docs/soloctl-manifest-v1.md`) and `library/index.json` (`soloctl.index/1`, `docs/soloctl-index-v1.md`) are derived and rebuildable. `soloctl/catalog.py` builds both and reads records only through `approval.approved_revisions` (it imports neither the port nor the store). The assembly modules `library/manifest.py`, `library/index.py` and `library/headers.py` are contract-free. Building never writes a record. See HANDOFF_NOTES.md "Work Package 5c".
- **`lib reproject`:** rebuilds `approved/`, `revoked/<kind>/` and `superseded/<kind>/` from the records (`approval.reproject_library`). It replaces or removes only files it can prove are soloctl's copy of the same revision; anything else refuses the run with nothing written. Its one record write is a withdrawal an interrupted revoke or supersede still owed, made through the port. See HANDOFF_NOTES.md "lib reproject".
- **Events:** dual-write via `soloctl/ucc_events.py`, alongside `_log_import_event`.
- **Ledger (roadmap step 23, `docs/soloctl-ledger-v1.md`):** every command that changes something or is refused writes one v1 line (`soloctl/ledger_v1.py`, `library/ledger/YYYY-MM.jsonl`) and one `ucc.event`, at the edge only: `soloctl/services.py` (audited `perform_*` wrappers) and `cli.perform_import`, through `soloctl/audit.py`. Port mutations reach the edge through the port's injected `on_event` callback. `operator_actor_id` is required for every audited command (dry runs and reads exempt); `producer.instance_id` comes from `library/instance.json` (created by `init`). Never invent either. A failed append exits 10; the writer raises, never swallows. The compile core, tags/collections and verification never import the audit modules (tested in `tests/test_ledger.py`).
- **Idempotency (M-b, D2, done):** `soloctl/idempotent_import.py` wraps `perform_import` — opt in via
  `import --idempotency-key <key>`. Builds+validates `ucc.request`/`ucc.result`; replay returns the
  stored result verbatim (no re-import); same key + different inputs refuses with `IdempotencyConflict`
  (CLI exit `3`). Store: `library/idempotency.db` (`soloctl/idempotency_store.py`). It commits
  `unknown` before dispatch; success replaces it, definite refusal removes it, and ambiguity retains
  it so retry exits `4` with `outcome_unknown` until reconciliation. No auto-expiry. `--dry-run`
  bypasses the wrapper entirely (dry-run needs no dedup guarantee).
- **Atomic writes (M-c, done):** `soloctl/library/atomic.py` — fsyncs the file, then `os.replace`, then
  fsyncs the containing directory (the rename's directory-entry update is only durable once the
  directory recording it is flushed too — `tests/test_atomic.py` spies on `os.fsync` to confirm both
  calls actually happen, not just proximity-tested).
- **`soloctl/ledger.py` provenance:** its own header says it's adapted from an older, separately-
  vendored `soloctl-0.1.0` archive's ledger module (see `HANDOFF_NOTES.md`'s WP1 section) — a
  historical claim about where the scrub-policy code originated, not a live "keep this in sync with
  another repo" contract. Distinct from nodectl's now-corrected `backend/ledger.py`, whose header
  used to (falsely) claim exactly that kind of live sync with this file.
- **Tests:** `pytest`.
- **Pending:** this repo's S2-1 side is merged (PRs #1 and #2); whether S2-C is complete is unverified from this repo. `v0.3.5` is vendored (merged from the Stage 3 line, 2026-12-04); a later re-vendor is a deliberate decision, and an existing tag is never moved. Done from Stage 3: S3-1 (installable, contracts declared in `pyproject.toml`) and S3-2a (`SoloctlArtifactPort._mutation` refuses a retained `unknown` row with typed `OUTCOME_UNKNOWN` and never re-enters the action; `tests/test_artifact_port_in_flight.py`). Not claimed: an atomic record/event commit, or a reconciler for unknown rows. Also merged 2026-12-04 from `archive/stage2-ac-27e0d37` (AC-1/AC-2): `ucc.review` records, `require_review` in eligibility, and `revoke_approval` on the port and store; no soloctl command calls them yet.

---

## 4. Out of scope (do not do here)

Canonical records owned by another module; schemas outside the active S2 step; projection builder; UCC application services; broker / network API / server DB; repo merges; multi-operator auth; any general remote terminal in a trusted path; frontend or deployment-topology decisions. These belong to later Stage 2 steps or later roadmaps. If a task seems to require one, stop and flag it against the roadmap.
