# soloctl — Artifact Compiler backend (Work Packages 1-4, 5a, 5b, 5c, ledger, browsing, log, publish, doctor)

Local-first backend that imports chat transcripts, extracts reusable
artifacts, and now stores minimal canonical script Artifact/Revision/Verification/Approval/Publication records with hash-addressed content. Single operator, no database,
no frontend, no network calls.

Work Package 1 delivered: package scaffolding, configuration loading,
filesystem library initialization, the canonical Transcript IR with its
renderer/parser, the importer protocol/registry, a Markdown passthrough
importer, and the stabilized extractor.

Work Package 2 adds: ChatGPT (`chatgpt-v1`) and Claude (`claude-v1`)
import adapters, conversation listing/selection (`--list`,
`--conversation`), and a `transcript.import` ledger event appended to
`library/events.jsonl` on every real import (success or secret refusal).

Work Package 3 adds: a language-neutral extractor (`ArtifactCandidate`
model; Bash, Python, PowerShell, SQL, prompt, and Markdown runbook fence
labels), the emitter protocol and registry, full Bash and Python emitters,
and scaffolded PowerShell/SQL/prompt/runbook emitters.

Work Package 4 (items 1-3) adds: the compilation coordinator
(`soloctl/compiler/compile.py`) and `soloctl compile`, which turns a
canonical transcript into draft artifacts under
`artifacts/drafts/{scripts,prompts,runbooks}/`, with collision resolution
against the library and per-fence accounting.

Work Package 4 (items 4-5) adds: real verification plans for the
PowerShell, SQL, prompt and runbook emitters, language-specific risk flags
(PowerShell, SQL, Python), and tags and collections (`soloctl tag`,
`soloctl collection`).

Work Package 5a adds: the verification engine (`soloctl/verification/`)
and `soloctl verify`, which runs an artifact's verification plan and
records the result under `library/verification/`.

Work Package 5b adds: `soloctl lib approve|confirm|revoke|status`.
Approval, manual verification, revocation and supersession go through the
S2-1 records (the approval authority); `approved/`, `revoked/<kind>/` and
`superseded/<kind>/` are projections of them. Only scripts can be approved
for now. PowerShell's `pwsh-parse` became a required check.

Work Package 5c adds: `library/manifest.json` (`soloctl.manifest/1`, built
from the records; `soloctl manifest build|check`), publication to the
`execution` channel in the lifecycle (`lib confirm`, or `lib approve` when
`manual_verification_required = false`), the search index
`library/index.json` (`soloctl.index/1`; `soloctl reindex`), and an
end-to-end test of the MVP definition of done.

Roadmap step 23 adds: the ledger
([docs/soloctl-ledger-v1.md](docs/soloctl-ledger-v1.md)). Every command
that changes something or is refused writes one line in the
`LEDGER_SCHEMA.md` v1 envelope to `library/ledger/YYYY-MM.jsonl` plus a
`ucc.event`; `operator_actor_id` is now required for every such command
(breaking), and a failed audit append exits `10`. See
[The ledger](#the-ledger-roadmap-step-23).

Browsing adds: `soloctl lib list|search|show`
([docs/soloctl-browse.md](docs/soloctl-browse.md)), read-only views of the
library as it is now. See
[`soloctl lib list | search | show`](#soloctl-lib-list--search--show).

`soloctl log` ([docs/soloctl-log.md](docs/soloctl-log.md)) reads the v1
ledger: filter by action, artifact, target, status and date. See
[The ledger](#the-ledger-roadmap-step-23).

Still **not** implemented: a SQLite index over the ledger, ledger repair
tooling, full-text search, or a rich review workflow.

## Installation

Requires Python 3.11+.

For development:

```bash
pip install -e ".[dev]"
pip install -e third_party/ucc-contracts   # vendored contracts; tests import it
```

For live use, install a pinned release as its own command
([docs/soloctl-live.md](docs/soloctl-live.md)):

```bash
uv tool install "git+https://github.com/Eowerd24/Artifact-compiler.git@v0.2.0"
```

## Live use: configuration and `soloctl doctor`

soloctl reads the first `soloctl.toml` it finds: `$SOLOCTL_CONFIG` (must
exist if set), then `./soloctl.toml`, then the user config
`~/.config/soloctl/soloctl.toml` (`$XDG_CONFIG_HOME` respected), else
defaults. A relative `library_root` is relative to that file. Put the live
library, your `operator_actor_id` and the policy in the user config and
every directory uses them.

```bash
soloctl doctor                 # read-only preflight; exit 1 if anything fails
soloctl doctor --json
```

`doctor` checks the configuration, the operator actor, the library layout
and instance ID, the verification tools each enabled language needs (from
the emitters' own plans; `pwsh` must be 7.4+), whether `manifest.json` and
`index.json` are current, whether the folders match the records, owed or
impossible publications, and that the ledger reads cleanly. Each check is
`ok`, `warn` or `FAIL` with what to do next. It writes nothing and needs no
actor. Full guide, including installing the tools on Ubuntu:
[docs/soloctl-live.md](docs/soloctl-live.md).

## `soloctl init`

Creates the filesystem library layout. Safe to run repeatedly.

```bash
soloctl init --library ./library
```

Creates:

```
library/
├── transcripts/
├── artifacts/
│   ├── drafts/{scripts,prompts,runbooks}/
│   ├── approved/{scripts,prompts,runbooks}/     # projections of the S2-1 records
│   ├── revoked/{scripts,prompts,runbooks}/      #   (WP5b; init adds the kind
│   └── superseded/{scripts,prompts,runbooks}/   #    directories to older libraries)
├── collections/
├── verification/
├── canonical/artifact-compiler/  # authoritative S2-1 records + immutable content
├── events/artifact-compiler.jsonl   # ucc.events
├── ledger/YYYY-MM.jsonl            # v1 ledger (step 23; created on the first audited command)
├── instance.json                   # this library's producer instance ID (step 23)
└── events.jsonl                    # frozen transcript.import lines (compatibility)
```

`instance.json` (`{"schema": "soloctl.instance/1", "instance_id": "act_…"}`)
is created once and never regenerated; every `ucc.event` the library
produces names it as `producer.instance_id`. An older library gains it on
its next `soloctl init`, and audited commands refuse until it has one. A
corrupt file is refused, never replaced.

`--library` defaults to `./library` (or `library_root` from `soloctl.toml`
if present). All writes are constrained to the resolved library root —
resolving a path outside it raises `PathEscapesLibraryError`.

## `soloctl import`

Imports a markdown file, ChatGPT export, or Claude export as a canonical
transcript under `library/transcripts/YYYY/MM/<slug>.md`.

```bash
soloctl import chat.md --library ./library
soloctl import chat.md --library ./library --title "Forge provisioning"
soloctl import chat.md --library ./library --dry-run
soloctl import chat.md --library ./library --adapter markdown-v1

# ChatGPT / Claude exports (a conversations.json file, a directory
# containing one, or a .zip archive containing one)
soloctl import export.zip --library ./library --list
soloctl import export.zip --library ./library --conversation "forge prov"
soloctl import export.zip --library ./library --conversation conv-abc123 --dry-run
```

- Plain markdown becomes one anonymous assistant turn.
- An existing canonical transcript is recognized and re-saved with its
  original `source`/`adapter`/`conversation_id` intact (passthrough).
- ChatGPT exports are tree-shaped (`mapping` + `current_node`): only the
  active conversation path is imported. Edited messages and regenerated
  responses on abandoned branches never appear.
- Claude exports are a flat `chat_messages` list: no branches to resolve.
- `--conversation <id-or-title>` selects one conversation out of an export
  containing several: exact id match, then exact title match, then an
  unambiguous case-insensitive title substring. A tie at any stage is
  rejected rather than guessed.
- `--list` prints every conversation found (id, turn count, exported-at,
  title) and exits without importing anything.
- The rendered transcript is secret-scanned before anything is written; a
  match refuses the entire import (exit code 2), nothing is saved.
- `--dry-run` prints the proposed destination and turn count; it never
  writes, and never appends a ledger event.
- Filenames never collide silently: a second import with the same title
  gets `-2`, `-3`, ... appended.
- Every real (non-dry-run) import attempt appends one `transcript.import`
  event to `library/events.jsonl` — `"result": "ok"` on success,
  `"result": "refused"` if a secret was found. That line is frozen
  (byte-for-byte as before); since step 23 the import also writes a v1
  ledger line and its `transcript.import_*` `ucc.event`.
- A real import needs `operator_actor_id` (step 23); `--dry-run` and
  `--list` don't.

## `soloctl compile`

Compiles one canonical transcript (the output of `soloctl import`) into
draft artifacts.

```bash
soloctl compile library/transcripts/2026/10/forge-provisioning.md --library ./library
soloctl compile library/transcripts/2026/10/forge-provisioning.md --library ./library --dry-run
soloctl compile library/transcripts/2026/10/forge-provisioning.md --library ./library --include-user  # also user-turn fences
```

- Pipeline: parse the canonical transcript → `extract()` every recognized
  language → `EmitterRegistry.assign()` (from `enabled_emitters`) → render
  every draft in memory → atomic writes (`library/atomic.py`). The draft
  directory comes from the artifact type: `script` → `scripts/`, `prompt`
  → `prompts/`, `runbook` → `runbooks/`.
- The whole transcript, then every fence, is secret-scanned (built-ins plus
  `library/scrub-patterns.toml`) before anything is written; a match
  refuses the entire compile (exit code 2), nothing is saved.
- Drafts never overwrite anything. If `<name>` exists in `drafts/<kind>/`,
  `approved/<kind>/`, `revoked/<kind>/` or `superseded/<kind>/`, the draft
  becomes `<name>-2`, `-3`, ... (Python: `_2`), and its header names the
  file it is actually in. A revoked or superseded name is never reused.
- Every fence is accounted for: `fences: N = drafts + skipped +
  unsupported`. A fence whose emitter is disabled in `soloctl.toml` shows
  as `unsupported-emitter`, not as missing.
- `--dry-run` prints the same plan (same names) and writes nothing.
- Drafts are written non-executable (mode `0600`).
- A real compile that writes drafts appends a `lib.compile` ledger line
  and an `artifact.drafts_compiled` event; a real secret refusal appends a
  `denied` line and `artifact.compile_refused` (pattern label and line
  only). A compile that writes nothing, and every dry run, appends nothing.
  A real compile needs `operator_actor_id`.
- No library-level dedup yet: there is no hash index until manifest/index
  lands, so compiling the same transcript twice writes `-2` drafts.

## `soloctl tag` and `soloctl collection`

Tag compiled artifacts and group them into ordered collections. Both work
on drafts and approved artifacts, and never change an artifact file.

```bash
soloctl tag add scripts/disk-audit.sh disk linux --library ./library
soloctl tag add artifacts/drafts/scripts/disk-audit.sh disk --library ./library   # the path compile prints works too
soloctl tag remove scripts/disk-audit.sh linux --library ./library
soloctl tag list --library ./library                          # every tag, with counts
soloctl tag list scripts/disk-audit.sh --library ./library    # one artifact's tags
soloctl tag list --tag disk --library ./library               # artifacts carrying a tag

soloctl collection create disk-kit --title "Disk triage" --description "..." --library ./library
soloctl collection add disk-kit scripts/disk-audit.sh runbooks/disk-full-runbook.md --library ./library
soloctl collection remove disk-kit scripts/disk-audit.sh --library ./library
soloctl collection show disk-kit --library ./library
soloctl collection list --library ./library
```

- An artifact is named `<kind>/<filename>` (`scripts/foo.sh`), the same
  name in `drafts/`, `approved/`, `revoked/` and `superseded/`. A path
  under any of them works too. Approval, revocation and supersession keep
  the name and the `compiled:` stamp, so references stay valid and show
  as `REVOKED`/`SUPERSEDED` once the file moves.
- Tags live in `library/tags.json`; each collection is
  `library/collections/<name>.json`. Both are deterministic JSON written
  atomically. A no-op (tag already there, member already in) writes
  nothing.
- Tag and collection names are lower-case slugs (`a-z`, `0-9`, `-`, up to
  48 characters). Anything else is refused with a suggested slug.
- Each reference also stores the artifact's `compiled:` header value. If a
  name is reused by a later compile (the old file was deleted), the old
  tags and memberships show as `STALE` and are never moved onto the new
  file; `tag add`/`collection add` refuse until you remove them. A file
  that's gone shows as `MISSING`; `remove` still cleans it up.
- A corrupt `tags.json` or collection file is refused and left as it is.
- A change appends a `lib.tag.*` / `lib.collection.*` ledger line and an
  `artifact.tags_changed` / `artifact.collection_changed` event, and needs
  `operator_actor_id`. A no-op (a tag that's already there, re-creating an
  unchanged collection) and the read-only `list`/`show` write nothing.

## `soloctl verify`

Runs an artifact's automatic verification plan (the checks its emitter
describes) and records the result. Works on drafts and approved artifacts,
and never changes the artifact file.

```bash
soloctl verify scripts/disk-audit.sh --library ./library
soloctl verify artifacts/drafts/prompts/summarize-audit.md --library ./library   # same forms as `tag`
soloctl verify scripts/largest-tables.sql --timeout 20 --library ./library        # seconds per external check
```

- Exit codes: `0` passed, `5` failed, `6` inconclusive, `1` refused
  (unknown or uncompiled artifact, uninitialized library, file changed
  mid-run). On a refusal nothing is recorded.
- Verdict (provisional policy): **failed** if any *required* check failed;
  **inconclusive** if nothing required failed but a pass can't be
  established (the plan is incomplete, or a required check's tool isn't
  installed, timed out, or couldn't run); **passed** only if the plan is
  complete and every required check passed. Advisory checks are recorded
  but never change the verdict.
- In-process checks (soloctl runs them itself): `python-ast-parse`,
  `sql-lexical` (a lexical scan, not a parse), the prompt front-matter/body/
  placeholder lint, and the runbook front-matter/title/fence-label lint.
- External tools (`bash`, `shellcheck`, `ruff`, `sqlfluff`, `pwsh`) are
  never soloctl dependencies. They run from an argv list (no shell) with
  stdin closed and a timeout, and the artifact's absolute path is the only
  thing substituted into the argv. Without `shellcheck`, Bash artifacts are
  inconclusive. PowerShell's `pwsh-parse` is required (WP5b), so PowerShell
  artifacts pass or fail with pwsh 7.4+ on PATH and are inconclusive
  without it.
- The result goes to `library/verification/<kind>/<filename>.json`
  (`soloctl.verification/1`, deterministic JSON, atomic write). Only the
  latest run is kept. It records the artifact's `compiled:` stamp and the
  sha256 of the bytes checked, so you can tell whether it still describes
  the file on disk.
- Automatic verification never implies manual verification, and `verify`
  approves nothing. The result file is not an S2-1 `ucc.verification`
  record; `lib approve` turns the current result into one.
- Every run appends a `lib.verify` ledger line (`ok` / `fail` / `partial`
  for passed / failed / inconclusive) and an `artifact.draft_verified`
  event, so the history lives in the ledger while the result file keeps the
  latest run. It needs `operator_actor_id`.

## `soloctl lib approve | confirm | publish | revoke | status | reproject`

The S2-1 records under `canonical/artifact-compiler/` decide whether a
script is approved; the folders follow them. Every record write needs your
canonical actor ID in `soloctl.toml`:

```toml
operator_actor_id = "act_…"   # the actor ID you were issued: act_ + 26 Crockford base32 characters
```

soloctl never generates or guesses it. A malformed value (or the docs'
placeholder `act_01JXXXXXXXXXXXXXXXXXXXXXXX`) is a config error at load
time. Since step 23 a missing one stops every command that writes audit
events (all `lib` commands except `status` and `reproject --dry-run`, and
import, compile, verify, tag/collection changes, `manifest build`,
`reindex`), before it does anything.

```bash
# 1. Fill in the draft's `verify-with:` line (how you check it), then verify.
soloctl verify scripts/disk-audit.sh --library ./library
# 2. Approve: records, then approved/scripts/disk-audit.sh (approved-unverified).
soloctl lib approve scripts/disk-audit.sh --library ./library
# 3. After checking it yourself: approved-verified.
soloctl lib confirm scripts/disk-audit.sh --note "ran in a scratch VM" --library ./library
# Replace it with a newer draft: the old one moves to superseded/scripts/.
soloctl lib approve scripts/disk-audit-2.sh --supersedes scripts/disk-audit.sh --library ./library
# Revoke: the file moves to revoked/scripts/; the name is never reused.
soloctl lib revoke scripts/disk-audit-2.sh --reason "unsafe on ext4" --library ./library
soloctl lib status scripts/disk-audit.sh --library ./library     # read-only, no actor needed
# After an interrupted command: make the folders match the records again.
soloctl lib reproject --dry-run --library ./library
soloctl lib reproject --library ./library
# After setting manual_verification_required = false: publish what that allows.
soloctl lib publish --all --dry-run --library ./library
soloctl lib publish --all --library ./library
```

- **Scripts only.** `prompts/…` and `runbooks/…` are refused with a typed
  error: the vendored `ucc.artifact` (v0.3.5) allows only scripts. They can
  still be verified, tagged and collected as drafts.
- **`approve` gates** (refused with nothing written): actor configured, a
  draft in `drafts/scripts/`, a filled-in `verify-with:` header line (not
  `(fill in before approve)`), and a `soloctl verify` result for exactly
  this file (same sha256 and `compiled:` stamp, made with the current plan).
- **Then the records**: a revision whose content is the verified draft,
  byte for byte, created through `ArtifactPort`; a `ucc.verification`
  written through the store (`passed`→`passed`, `failed`→`failed`,
  `inconclusive`→`pending`, never `passed`); and, only for `passed`, an
  `approved` `ucc.approval` through `ArtifactPort`. A failed/inconclusive
  result exits `7` with the revision and verification recorded; re-verify
  and approve again and the same revision is reused.
- **Then the projection**: `approved/scripts/<name>` is the draft with only
  its `review:` line rewritten (it names the revision), so the name, the
  `compiled:` stamp and every tag/collection reference stay valid. Bash and
  Python become executable. The draft is removed.
- **States** (soloctl labels, mapped onto the records without new states):
  `approved-unverified` (latest verification `passed`, scope automatic),
  `approved-verified` (latest verification `passed`, scope manual — the
  scope is in the record's `evidence`), `revoked` (latest approval
  `revoked`), `superseded` (revoked, and a later revision of the same
  artifact is approved).
- **The records are the authority**: `confirm`, `revoke`, `status` and
  `--supersedes` re-derive the expected file from the revision and refuse
  a hand-edited or copied file in `approved/`, `revoked/` or `superseded/`.
- Exit codes: `0` done, `7` (`approve`) verification recorded but not
  passed, `1` refused (record-store refusals show their `ucc_contracts`
  refusal code, e.g. `[revision_not_found]`).
- **Publication (WP5c)**: `confirm` publishes Bash, Python and PowerShell
  scripts to the `execution` channel through `ArtifactPort`. With
  `manual_verification_required = false` in `soloctl.toml`, `approve`
  publishes instead. SQL is never published. `revoke` and supersession
  withdraw a live publication.
- **`publish`** (docs/soloctl-publish.md) publishes approved runnable
  scripts that the current setting makes eligible but that were never
  published: after `manual_verification_required` changes from true to
  false, scripts approved earlier stay `not-published` until then. Name
  one script (refused, exit `1`, if it can't be published, with what to do
  instead) or give `--all` (reports each script as published, already
  published or skipped with a reason). `--dry-run` writes nothing. There is
  no `unpublish`: the record store never re-publishes a withdrawn
  revision, so `revoke` is how a script stops running.
- **Manifest (WP5c)**: after every successful `approve`, `confirm` and
  `revoke`, `library/manifest.json` is rebuilt (the output says
  `manifest: rebuilt (N listed, M runnable)`). If it can't be rebuilt, the
  change still stands, the stale manifest is removed (no manifest means
  nothing is runnable) and the command exits `8`.
- **`reproject`** rebuilds `approved/`, `revoked/<kind>/` and
  `superseded/<kind>/` from the records. It finishes what an interrupted
  `approve`, `confirm`, `revoke` or supersession left, writing missing
  projections, fixing review lines and modes, and moving stale copies.
  - It replaces or removes a file only when it can prove the file is
    soloctl's own copy of the same revision. That's a projection whose
    review line names the revision and matches byte for byte, or the
    leftover verified draft.
  - Anything else (a hand edit, a file the records don't explain, two
    approvals for one ref) refuses the whole run, and nothing is written.
  - Its only record write is withdrawing a revoked or superseded revision's
    live publication that an interrupted command still owed. That step
    needs `operator_actor_id`.
  - `--dry-run` lists the changes. The manifest is rebuilt afterwards.
- Exit codes: `0` done, `7` (`approve`) verification recorded but not
  passed, `8` done but the manifest couldn't be rebuilt, `1` refused,
  `10` done but an audit trace is missing.
- **Ledger (step 23)**: each command appends one `lib.approve|confirm|
  publish|revoke|reproject` line whose `links` name the records and the
  port's own `ucc.event`s (`event_ids`); approve, confirm, publish and
  revoke add no event of their own, `reproject` adds
  `artifact.projections_rebuilt`. A gate refusal (exit `1` or `7`) is a
  `denied` line; a confirm that changes nothing, a publish or reproject
  with nothing to do, and any `--dry-run` write nothing.

## `soloctl lib list | search | show`

Read-only browsing ([docs/soloctl-browse.md](docs/soloctl-browse.md)). No
actor ID needed; nothing is written, not even a ledger line.

```bash
soloctl lib list --library ./library                          # drafts + approved
soloctl lib list --state approved --tag disk --library ./library
soloctl lib search disk fleet --kind scripts --library ./library
soloctl lib show scripts/disk-audit.sh --library ./library    # any state, revoked too
soloctl lib list --json --library ./library                   # index entries as JSON
```

- `list` and `search` build the index in memory each time, so they never
  show a stale `index.json`. Their scope is the index's: drafts and
  currently approved artifacts.
- Filters: `--kind`, `--language`, `--state` (`approved` means either
  approved label), `--tag`, `--collection`, `--risk`. A filter that can
  never match is refused (exit 1); no hits is exit 0.
- `search` matches every term, case-insensitively, against the metadata
  (ref, kind, language, state, description, tags, collections, risk
  flags). It doesn't search file bodies; use grep for that.
- `show` prints the header, current tags and collections, what the
  records say (as `lib status`), and for an approved script whether the
  manifest lets it run and why not.

## `soloctl manifest build | check` and `soloctl reindex`

```bash
soloctl manifest build --library ./library    # write library/manifest.json
soloctl manifest check --library ./library    # exit 9 if the file differs or is missing
soloctl reindex --library ./library           # write library/index.json
soloctl reindex --check --library ./library   # exit 9 if it differs or is missing
```

- **`manifest.json`** (`soloctl.manifest/1`, specified in
  [docs/soloctl-manifest-v1.md](docs/soloctl-manifest-v1.md)) lists every
  currently approved script (records, not folders) with its IDs, the three
  hashes (`content_hash`, `entry_sha256`, `file_sha256`), labels, tags,
  collections, risk flags and a fixed `launcher` argv. `runnable` is true
  only for Bash/Python/PowerShell that is approved-verified (or approved
  when `manual_verification_required = false`), published to `execution`,
  and whose file on disk matches `file_sha256`. Otherwise
  `not_runnable_reasons` says why. A consumer must still check
  `file_sha256` right before running.
- **`index.json`** (`soloctl.index/1`, specified in
  [docs/soloctl-index-v1.md](docs/soloctl-index-v1.md)) lists drafts and
  approved artifacts with ref, kind, language, state, description, tags,
  collections and risk flags, for search. It is never a gate. Only
  `soloctl reindex` writes it (approved states come from the records, so
  compile/tag/collection can't), so check it with `reindex --check`.
- Both files are derived. Each build is atomic and deterministic (no
  timestamp), so deleting a file and rebuilding it gives the same bytes. A
  build that refuses writes nothing; it refuses on a record that fails
  validation, a file in `approved/` that the records don't explain, or
  (index only) a file in `drafts/` that isn't a compiled artifact. Exit
  codes: `0` done or up to date, `9` (`check`) drift, `1` refused.
- A build that changed the file appends a `lib.manifest.build` /
  `lib.reindex` ledger line and an `artifact.manifest_built` /
  `artifact.index_built` event (and needs `operator_actor_id`); an
  unchanged build, `manifest check` and `reindex --check` write nothing.
  The automatic rebuild inside `lib approve|confirm|revoke` has no line of
  its own (`params.manifest_rebuilt` records it).

## The ledger (roadmap step 23)

Specified in [docs/soloctl-ledger-v1.md](docs/soloctl-ledger-v1.md).
Every command run that changes something or is refused leaves two audit
traces, written after the change once the outcome is known:

1. one line in the `LEDGER_SCHEMA.md` v1 envelope in
   `library/ledger/YYYY-MM.jsonl` (rotated by the entry's own timestamp;
   directory `0750`, files `0640`; one `write()` on an `O_APPEND`
   descriptor, then `fsync`):

   ```json
   {"v":1,"id":"01JD…","ts":"2026-11-30T14:02:11.482+01:00","tool":"soloctl",
    "actor":"human:act_01J…","action":"lib.compile","target":"transcript:transcripts/2026/11/x.md",
    "params":{"drafts":3,"written":3,…},"status":"ok","duration_s":0.041,
    "artifacts":["artifacts/drafts/scripts/a.sh",…],
    "links":{"event_id":"evt_01J…","operation_id":"op_01J…"}}
   ```

2. a `ucc.event` in `library/events/artifact-compiler.jsonl`, whose actor
   is you (`operator_actor_id`) and whose producer instance is the
   library's `instance.json`. Draft-level commands use operation
   placeholder subjects (`artifact_compile_operation`,
   `artifact_verify_operation`, `artifact_curation_operation`,
   `library_maintenance_operation`); record mutations keep their real
   records.

| Command | `action` | `ucc.event` |
|---|---|---|
| `import` | `transcript.import` | `transcript.import_completed` / `_refused` (plus the frozen `events.jsonl` line) |
| `compile` | `lib.compile` | `artifact.drafts_compiled` / `artifact.compile_refused` |
| `verify` | `lib.verify` | `artifact.draft_verified` |
| `tag add` / `remove` | `lib.tag.add` / `.remove` | `artifact.tags_changed` |
| `collection create` / `add` / `remove` | `lib.collection.*` | `artifact.collection_changed` |
| `lib approve` / `confirm` / `publish` / `revoke` | `lib.approve` / `.confirm` / `.publish` / `.revoke` | the port's own events, linked as `links.event_ids` |
| `lib reproject` | `lib.reproject` | `artifact.projections_rebuilt` (+ the port's, for an owed withdrawal) |
| `manifest build` | `lib.manifest.build` | `artifact.manifest_built` |
| `reindex` | `lib.reindex` | `artifact.index_built` |

- `status`: `ok` the change was made; `denied` a secret refusal (import,
  compile) or an approval-gate refusal (`lib` exit `1`/`7`); `fail` /
  `partial` a failed / inconclusive verify; `partial` a change whose
  manifest rebuild failed (exit `8`); `error` an unexpected exception
  after the command began (it still propagates).
- `params`, `links`, `artifacts` and `note` are scrubbed with the library's
  scrub patterns before writing; `params` is capped at 4 KB and an entry
  over 8 KB becomes the minimal `ledger.error` entry. Artifact content
  never goes into the ledger; a secret refusal records the pattern label
  and line only.
- Commands that change nothing write nothing: dry runs, read-only commands
  and idempotent no-ops. So do refusals of bad arguments (an unknown
  artifact, a bad tag name, a missing actor, an uninitialized library).
- **Exit `10`**: the change was made (or the refusal decided) but a trace
  couldn't be appended. The other traces are still written, the message
  names the missing one, and nothing is rolled back. There is no repair
  command in v1.
- **Breaking:** `operator_actor_id` is required for every audited command;
  without it the command refuses before doing anything (exit `1`).

### Reading it: `soloctl log`

Read-only, no actor needed ([docs/soloctl-log.md](docs/soloctl-log.md)):

```bash
soloctl log --library ./library                                   # last 50 entries
soloctl log --artifact scripts/disk-audit.sh --details --library ./library
soloctl log --action lib.tag --since 2026-11-01 --until 2026-11-30 --library ./library
soloctl log --status denied --json --limit 0 --library ./library
```

Entries come out in the order they were appended (files by month). A line
that isn't a v1 entry, e.g. a torn write, is refused with its
`file:line`, never skipped. Filters that can't match exit 1; no hits
exits 0.

## Canonical transcript format

```markdown
---
kind: transcript
schema: 1
source: markdown
adapter: markdown-v1
conversation_id: null
title: Example conversation
exported_at: null
turns: 2
---

<!-- turn 1 role=user -->
Create a backup script.

<!-- turn 2 role=assistant -->
```bash
echo backup
```
```

Front matter fields are always present in this order. `render_transcript`
(the one canonical renderer) and `parse_transcript` round-trip every
required `Transcript`/`Turn` field, with one documented normalization:
per-turn content is stripped of leading/trailing blank lines. Internal
content — including fenced code blocks — is preserved exactly.

## Compiler: extraction and emitters (library API, WP3)

`soloctl compile` wires these together (see above). Both stages are pure:
no file writes, no tool execution — the coordinator owns all file writes.

```python
from soloctl.compiler.extract import SUPPORTED_LANGUAGES, extract
from soloctl.config import load_config
from soloctl.emitters import EmitContext, registry_from_config

result = extract(canonical_transcript_text, source="t.md",
                 only=SUPPORTED_LANGUAGES, library_hashes=known_hashes)
registry = registry_from_config(load_config())
assignment = registry.assign(result.candidates)
ctx = EmitContext(source="chat:claude ...", compiled_at="2026-10-19T12:00:00Z",
                  tool_version="0.1.0")
for candidate, emitter in assignment.assigned:
    filename = emitter.propose_filename(candidate)   # pre-collision-resolution
    text = emitter.render(candidate, ctx)            # content only, not written
    plan = emitter.verification_plan(candidate)      # described, not executed
```

Fence label → language → artifact type → emitter:

| Fence labels | Language | Type | Emitter | File | Status |
|---|---|---|---|---|---|
| `bash` `sh` `shell` `zsh` | bash | script | `bash` | `.sh` | full |
| `python` `py` | python | script | `python` | `.py` (snake_case) | full |
| `powershell` `pwsh` `ps1` | powershell | script | `powershell` | `.ps1` | full (plan incomplete: needs pwsh) |
| `sql` `postgres` `postgresql` `mysql` `sqlite` `tsql` | sql (+dialect) | script | `sql` | `.sql` | full |
| `prompt` | prompt | prompt | `prompt` | `.md` | full |
| `markdown` `md` `runbook` | markdown | runbook | `runbook` | `.md` | full |

- `console`/`terminal`/`shell-session` and unlabeled fences are always
  skipped; user-turn fences are skipped unless `include_user=True`.
- `only` defaults to `{"bash"}` (WP1 behavior); pass `SUPPORTED_LANGUAGES`
  (or a subset of normalized language names) to extract more.
- Secret refusal covers every fence, including ones that are skipped.
- Supersession (last revision wins) only groups blocks of the same language.
- The registry requires exactly one enabled emitter per candidate: none →
  `unsupported-emitter` (an error from `resolve()`, a skip record from
  `assign()`); more than one → `EmitterConfigurationError`.
- `enabled_emitters` and `default_sql_dialect` in `soloctl.toml` configure
  the registry.
- Verification plans are data (nothing runs until WP5). `complete=True`
  needs at least one required check; external tools soloctl doesn't
  depend on are advisory (`required=False`), except PowerShell's
  `pwsh-parse`, made required in WP5b because approval depends on the
  verdict:

  | Emitter | Required | Advisory | `complete` |
  |---|---|---|---|
  | bash | `bash -n`, `shellcheck` | — | yes |
  | python | `ast` parse (in-process) | `ruff` | yes |
  | powershell | `pwsh-parse` (pwsh 7.4+; WP5b exception to the advisory rule) | `psscriptanalyzer` | yes |
  | sql | `sql-lexical` (in-process, not a parse) | `sqlfluff parse --dialect …` | yes |
  | prompt | front matter, non-blank body, placeholders (in-process) | — | yes |
  | runbook | front matter, title, labeled fences (markdown-it) | — | yes |

  An incomplete plan means "cannot auto-verify", never an implicit pass.
- Risk flags (annotation only, never blocking): the Bash table applies to
  every language; PowerShell adds `remove-recurse-force`,
  `execution-policy`, `invoke-expression`, `download-execute`,
  `run-as-admin`; SQL adds `drop`, `truncate`, `delete-no-where`,
  `update-no-where`, `grant-all`; Python adds `os-system`, `shell-true`,
  `eval-exec`, `rmtree`.
- PowerShell: a body shebang moves to line 1; `#Requires` lines stay put
  and are listed in the plan notes. Prompt front matter lists template
  placeholders (`{name}`, `{{ name }}`) as `placeholders: [...]`.

## UCC conformance

Uses the **ucc-contracts v0.3.5** contracts release (declared in `pyproject.toml`; `v0.3.0`
until 2026-12-04). The exact D8 export set is vendored at
`third_party/ucc-contracts/` (schemas, lifecycle transition tables, ID/hash/path
primitives — no domain code). `tests/contracts/` asserts this repo's own
(de)serialization and validation matches the pinned contracts exactly;
bumping the vendored copy is deliberate and version-gated, never silent.
Every audited command dual-writes a v1 ledger line to `library/ledger/` and
a `ucc.event` to `library/events/` (step 23); `import` also keeps the frozen
legacy `transcript.import` line in `library/events.jsonl`.

## Standalone status and limitations

This remains a standalone-usable Artifact Compiler, now carrying the additive S2-1 owner-side record store and real in-process `ArtifactPort`. It is *not* the UCC product, a network service, or a cross-owner canonical writer.

- **Shared contracts:** `ucc-contracts v0.3.5`. The vendor is copied only from upstream, never hand-edited.
- **Entity IDs:** S2-1 Artifact mutations and events use real `art_`/`rev_`/`ver_`/`apr_`/`pub_` ULIDs. Legacy transcript-import events still use the documented operation subject until S2-5 completes the remaining D4 cutover.
- **Events are dual-written:** the v1 legacy ledger *and* a schema-conformant `ucc.event`
  stream, for every audited command, including the port's record mutations
  (step 23 closed that gap). Neither replaces the other. Events name the real
  operator and the library's one instance ID; none is made up.
- **`producer_sequence`** is per-producer, not globally ordered, and not race-safe under
  concurrent writers (matching the legacy ledgers).
- **Fenced paths:** direct-infrastructure and shell paths are retained for standalone use
  only, unreachable from any port (AST call-site tests). Not an integration surface.
- **Domain schemas:** `artifact`, `artifact-revision`, `verification`, and `approval` are now authored with fixtures; the remaining Stage 2 set stays queued in standards §17.
- **`ArtifactPort` is real for S2-1:** create/approve/publish/withdraw mutations (plus `revoke_approval` and `record_review`, merged from the 2026-08 AC-1/AC-2 line and not yet used by any command) are idempotent; reads return canonical records; eligibility fails closed on publication, verification, approval, entrypoint, and hash evidence.
- **Governance authority is record-based.** `drafts/approved/revoked/superseded` remain projection/export directories only. `soloctl/approval.py` is the only module outside the port that imports `artifact_port`/`artifact_store` (AST-tested); the compile core, tags, collections, `verify` and config stay contract-free. `soloctl/catalog.py` (manifest/index) reads the records only through `approval.approved_revisions`; the assembly in `library/manifest.py`, `library/index.py` and `library/headers.py` is contract-free.

## Running tests

```bash
python3 -m pytest tests/ -v
```

1201 tests across configuration, library initialization, transcript
render/parse round-tripping, the markdown/ChatGPT/Claude importers, the
importer registry, extractor regression (converted from the original
`selftest.py` bare-assert suite, extended for multi-language extraction),
the emitters and emitter registry, compilation, tags and collections,
the verification engine, approval/revocation through the records, the
manifest, publication (including `lib publish`) and search index, the v1
ledger and its dual-write,
browsing (`lib list|search|show`), the ledger reader (`soloctl log`),
config lookup and the live preflight (`soloctl doctor`),
an end-to-end MVP run, and the UCC contracts/ports. Versioned fixtures live under
`tests/fixtures/{chatgpt,claude}/v1/`.
