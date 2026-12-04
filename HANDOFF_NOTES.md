# Work Packages 1-2 — Handoff Notes

## What was reused from the supplied prototypes

- **`extract.py`** — moved into `soloctl/compiler/extract.py` essentially
  unchanged. Same dataclasses (`SourceRef`, `Block`, `SkipRecord`,
  `ExtractResult`), same pipeline, same behaviors: whole-input secret
  refusal, within-document supersession (last wins, difflib ≥ 0.70 or name
  match), exact-hash dedup via injected `library_hashes`, risk-flag
  annotation, deterministic naming fallback (heading → comment → `block-NN`),
  and the `fences_seen == blocks + skipped` invariant, self-checked at the
  end of `extract()`.
- **`selftest.py`** — every `test_*` function converted 1:1 into pytest
  assertions in `tests/test_extractor.py` (plus one added invariant check
  for a mixed-language document). No behavior was weakened to make the port
  pass.
- **Fixtures** — `paste-simple.md`, `paste-secret.md`, `transcript-forge.md`
  copied verbatim into `tests/fixtures/`.
- **`ledger.py`** — kept the scrub-pattern loading, the kv-secret
  literal-vs-reference heuristic, and redaction helpers (`scrub_text`,
  `scrub_obj`). These now live in `soloctl/ledger.py` and are shared by both
  the extractor (per-fence scan) and the new import command (whole-rendered-
  transcript scan) — previously the kv-literal check was duplicated inline
  in `extract.py`; it's now one function (`scan_text_for_secret`).
- **`cli.py`** — the dry-run presentation concept (proposed name/path,
  turn/stat summary, colored refusal message, distinct exit codes) carried
  over, but the architecture didn't: WP1's `cli.py` separates Typer command
  functions (thin) from service functions (`perform_init`, `perform_import`)
  that return dataclasses (`InitResult`, `ImportOutcome`) instead of
  printing.

## What was changed

- **Extractor's `_scan_secrets`** was renamed/moved to
  `ledger.scan_text_for_secret` so it's reusable outside fenced-block
  context (the import command scans the whole rendered transcript, not
  per-fence).
- **Import secret-scan line numbers** are offsets into the *rendered*
  canonical transcript (front matter shifts everything), not the original
  source file. `SecretDetected.path` says `"rendered transcript of
  <path>"` rather than implying a false-precision match against the
  source file's own lines — worth knowing if this surfaces in scripts that
  parse the error text.
- **Transcript front matter** is hand-rolled YAML (no PyYAML dependency):
  bare scalars when safe, JSON-quoted (valid YAML) when a value contains a
  colon, is empty, or collides with a reserved word (`null`, `true`, ...).
  This was a deliberate call to avoid adding a dependency for a fixed, flat,
  7-key front matter block; if front matter ever needs lists/nesting
  (tags, collections), reconsider and pull in a real YAML library then.
- **`--adapter` matches `Importer.version`** (e.g. `markdown-v1`), not
  `Importer.name` (`markdown`). The task's `Importer` protocol has both
  fields; the blueprint's CLI examples (`--adapter chatgpt-v1`) only make
  sense against the versioned string, so that's the lookup key in
  `ImporterRegistry`.

## What was found in `soloctl-0.1.0.tar.gz`

Diffed byte-for-byte against the uploaded `extract.py`/`cli.py`/
`selftest.py` — **identical**, so the archive added no new behavior over
the loose files. It did add three things not otherwise supplied:
`pyproject.toml` (pinned `typer>=0.12`, `markdown-it-py>=3.0`), the vendored
`ledger.py` (scrub patterns *and* a full ULID-based JSONL audit-event writer
— `Ledger` class, monotonic ULIDs, `lib.*` event envelope), and the test
fixtures. The `Ledger`/ULID/event-writer machinery was **not** carried
into WP1 — that's Phase 20 (ledger & auditability) work, not this package.
Only the scrub-policy half of the vendored module survived.

## Known limitations after WP1 (resolved or superseded by WP2 — kept for history)

- ~~Only `markdown-v1` is registered~~ — resolved, see WP2 section below.
- ~~`events.jsonl` is created empty by `init`; nothing appends to it~~ —
  resolved for `transcript.import`, see WP2 section below.
- The extractor still only recognizes Bash-family fences (`bash`, `sh`,
  `shell`, `zsh`); the language-neutral `ArtifactCandidate` model and the
  other five emitters are not implemented. Still true after WP2 — untouched
  by design (see below).
- No compilation: `extract()` is wired up and tested, but nothing calls it
  from the CLI yet, and no artifacts are ever written to `artifacts/drafts/`.
- No manifest.json / index.json generation (explicitly deferred).
- No approval, verification, tags, or collections.
- Filename-collision resolution (`slug.md`, `slug-2.md`, ...) has a
  TOCTOU race between checking and writing — acceptable for a single-
  operator local tool, not safe for concurrent writers.
- `soloctl.toml`'s `enabled_emitters`/`enabled_validators`/
  `default_sql_dialect` fields are parsed and validated but unused until
  the emitter and verification work packages exist.

---

# Work Package 2 — ChatGPT/Claude adapters, selection UX, import ledger event

## What was added

- **`soloctl/importers/chatgpt.py`** (`chatgpt-v1`) — walks the `mapping`
  tree backward from `current_node` to the root and reverses it. That walk
  *is* the entire "only the active branch" policy — there is no separate
  check anywhere for "is this a regenerated/edited-away message?". Content
  type `"text"` is fully supported (`parts` joined with blank lines);
  anything else (`image_asset_pointer`, missing `content`, missing `parts`)
  is recorded non-fatally as `turn.metadata["unsupported_content_type"]` or
  `["missing_content"]`, never dropped silently and never a hard failure.
  A missing `mapping`, a missing `current_node` key, a `current_node`
  pointing at a node absent from `mapping`, or a cycle in the parent chain
  all raise `ImporterSchemaError` naming the conversation and the offending
  key.
- **`soloctl/importers/claude.py`** (`claude-v1`) — maps the flat
  `chat_messages` list directly to `Turn`s in order (no tree, no branch
  logic needed). `sender: "human"|"assistant"` maps to canonical
  `user`/`assistant`; anything else maps to `"unknown"` (non-fatal, matches
  ChatGPT's unknown-role handling). `attachments`/`files`/`artifacts` on a
  message, if present and non-empty, are copied verbatim into
  `turn.metadata` — referenced, never read from disk or fetched.
- **`soloctl/importers/_json_export.py`** — new shared module, not
  anticipated as its own file in the required structure but justified by
  DRY: both adapters need to (a) load a JSON array of conversations from a
  bare file / directory / zip archive, and (b) resolve `--conversation
  <id-or-title>` (exact id → exact title → unambiguous substring → reject).
  Neither function knows either adapter's conversation schema — it only
  takes a filename and a set of required top-level keys — so this doesn't
  create the kind of cross-adapter coupling the "adapters only parse their
  own format" rule is meant to prevent.
- **`ledger.append_event()` / `ledger.now_iso()`** — a deliberately small
  JSONL appender (`os.O_APPEND`, one `write()` call), *not* the vendored
  0.1.0 `Ledger` class (ULID ids, actor/action/target schema). WP2 only
  needed one event type (`transcript.import`); the fuller schema from the
  archive is still deferred to the ledger-and-auditability work package,
  where the richer field set (command invocation id, before/after state,
  event types for compile/approve/verify/revoke/tag/collection) actually
  gets used. `perform_import` in `cli.py` appends one event per real
  (non-dry-run) import attempt: `"result": "ok"` on success, `"result":
  "refused"` if the secret scan aborted it. Dry runs never append — they
  don't change state, so there's nothing to audit.
- **CLI**: `soloctl import <path> --list` prints every conversation found
  (delegates to the new `perform_list` service function) and exits without
  importing; `--conversation <id-or-title>` (alias `--conv`) is threaded
  through to `Importer.parse()`.
- **Fixtures**: `tests/fixtures/chatgpt/v1/` (9 files: simple, regenerated
  response, edited message, tool calls, missing `current_node`, missing
  message content, unknown content type, duplicate titles, empty
  conversation, plus a malformed-not-a-list case) and
  `tests/fixtures/claude/v1/` (7 files: basic, with-artifacts,
  with-attachments, missing timestamps, unknown sender, empty content,
  multiple conversations, plus a malformed-not-a-list case) — matching the
  roadmap's Phase 4/5 fixture lists.

## What was verified, not just asserted

- `test_extractor.py::test_extractor_contains_no_importer_specific_logic`
  reads `compiler/extract.py`'s own source and asserts it contains none of
  `chatgpt`, `claude`, `mapping`, `current_node`, `chat_messages` — an
  automated, permanent check of the "extractor/compiler contain no
  source-specific logic" completion criterion, not just a claim in prose.
- `test_chatgpt_importer.py`/`test_claude_importer.py` each include a
  round-trip test: parse a fixture, `render_transcript()` it, `parse_
  transcript()` it back, and assert the content matches — proving both
  adapters flow through the *same* canonical renderer/parser the markdown
  importer uses, rather than a parallel code path.
- Manually smoke-tested end-to-end: `soloctl import --list` against a
  duplicate-title export, `--conversation <id>` disambiguation, a real
  (non-dry-run) import, and confirmed the resulting `events.jsonl` line and
  the written canonical transcript by hand (see commands-run summary).

## Known limitations / assumptions (WP2 scope)

- Claude's `attachments`/`files`/`artifacts` message shape is **inferred**
  from `IMPORTER_BLUEPRINT.md`'s one-line description ("noted in meta,
  content not fetched"), not captured from a real Claude data export. If a
  real export's field names or nesting differ, only `claude.py` and its
  fixtures should need to change — the Transcript IR and everything
  downstream is unaffected either way.
- ChatGPT `content_type` handling covers `"text"` fully; other real-world
  content types (`multimodal_text`, `code`, tether-browsing quotes, etc.)
  all fall into the generic `unsupported_content_type` metadata bucket
  rather than being individually modeled. Revisit if compiling from
  image/tool-heavy conversations turns out to matter.
- `--conversation` selection is case-insensitive for substring matching but
  case-sensitive for exact-title matching (mirrors "exact title" meaning
  exactly, not "exact modulo case"). Worth confirming this matches
  operator expectations once used against real exports.
- No `--since` filtering or bulk import — explicitly out of scope per
  `IMPORTER_BLUEPRINT.md` §9, unchanged from WP1.
- The `transcript.import` ledger event schema (flat dict: schema, event,
  ts, result, detail, source_path, adapter, conversation_id, turns,
  dry_run) is intentionally minimal and specific to this one event type —
  it is not yet the general envelope Phase 20 describes (no command
  invocation id, no before/after state). Don't extend it ad hoc for a new
  event type in WP3; design the general envelope once, in the ledger work
  package.

## Next steps for Work Package 3

1. Generalize `compiler/extract.py` per `ARTIFACT_COMPILER_ROADMAP.md`
   Phase 6: introduce the language-neutral `ArtifactCandidate` model,
   recognize `python`/`powershell`/`sql`/`prompt`/`runbook` fence labels
   alongside the existing Bash family, and keep the
   `fences_seen == candidates + skips` invariant intact. The new
   architectural-boundary test
   (`test_extractor_contains_no_importer_specific_logic`) should keep
   passing unchanged — Phase 6 work never needs importer knowledge.
2. Add the emitter protocol/registry (`ArtifactEmitter` per
   `COMPILER_PLAN.md`/roadmap Phase 7) with Bash and Python emitters
   first; remaining four scaffolded with tests, per the Third Work
   Package scope.
3. Do not wire compilation into the CLI yet, and do not write to
   `artifacts/drafts/` — that's the compilation coordinator, Phase 14 /
   Fourth Work Package, later than emitters.
4. When the ledger-and-auditability work package is eventually scoped,
   replace `ledger.append_event`'s ad hoc dict shape with the general
   envelope (command invocation id, previous/new state, hashes) and adapt
   the one existing call site in `cli.perform_import` — don't let a new
   event type reintroduce a second, differently-shaped envelope.

---

# Work Package 3 — generalized extractor, candidate model, emitter framework

Built on `main` at `46b1e96` (WP1/WP2 plus the merged S2-1/Stage-2 UCC
work), not on the older `claude/artifact-compiler-wp1-yrb05f` branch — the
operator chose `main` so WP3 doesn't fork away from the UCC changes. Nothing
in WP3 touches ports, fences, events, or `third_party/`; it's in-process
compiler code only, so AGENTS.md's Stage-2 guardrails aren't engaged.

## What was added

- **`soloctl/compiler/models.py`** — the data model moved out of
  `extract.py`. `ArtifactCandidate` keeps every `Block` field (same names,
  types, meanings) and adds `artifact_type` (`script|prompt|runbook`),
  `lang_raw` (the fence label as written, e.g. `pwsh`), and `dialect` (SQL
  dialect from the label, else `None`). `Block` is an alias of
  `ArtifactCandidate`, the same class rather than a subclass, so
  `from soloctl.compiler.extract import Block` and `r.blocks` keep working.
  `ExtractResult.candidates` is a property that returns the same tuple as
  `blocks`.
- **`soloctl/compiler/classify.py`** — one static label table
  (`LABELS`) mapping label → `LabelClass(language, artifact_type, dialect)`,
  plus `CONSOLE_LABELS` and `SUPPORTED_LANGUAGES`. This is the whole
  "language label vs artifact type" policy; the emitter is *not* stored
  on the candidate. The registry resolves it, so the extractor stays
  ignorant of which emitters exist or are enabled.
- **`soloctl/compiler/extract.py`** — now classifies via the table; the
  pipeline, ordering, hashing, naming, description harvesting, risk
  flagging, and invariant self-check are otherwise unchanged.
- **`soloctl/emitters/`** — `base.py` (the `ArtifactEmitter` protocol,
  `EmitContext`, `VerificationCheck`, `VerificationPlan`, shared header/
  front-matter helpers), `registry.py` (`EmitterRegistry`,
  `default_registry`, `registry_from_config`), full `bash.py` and
  `python.py`, scaffolded `powershell.py`, `sql.py`, `prompt.py`,
  `runbook.py`.
- **`soloctl/errors.py`** — `CompilerError` → `UnknownLanguageError`;
  `EmitterError` → `UnsupportedEmitterError` (carries
  `reason = "unsupported-emitter"`) and `EmitterConfigurationError`.
- **Tests** — `tests/test_extractor.py` extended (+44 tests, 200 lines
  added, 0 removed or modified), new `tests/test_emitters.py` (46),
  `tests/test_emitter_registry.py` (23), new fixture
  `tests/fixtures/transcript-polyglot.md` (one fence per supported language
  plus console/unlabeled/yaml/user-turn fences). Suite: 263 → 376.

## Decisions made where the docs were silent or in tension

- **Governing docs.** `ARTIFACT_COMPILER_ROADMAP.md`, `COMPILER_PLAN.md`,
  and `EXTRACTOR_BLUEPRINT.md` are not in the repo root; the operator's
  handoff bundle (`artifact_compiler_handoff/`, untracked) has them. None
  of them defines "Phase 6/7", `ArtifactCandidate`, or the
  `ArtifactEmitter` method list; the roadmap's WP3 entry is five bullets.
  The WP3 prompt (source-of-truth #1) supplied the method names and label
  sets; `COMPILER_PLAN.md` §2 supplied the script header template and D3
  supplied "YAML front matter for `.md` artifacts". Everything else below is
  a judgment call, recorded so WP4 can revisit it.
- **`only` still defaults to `{"bash"}`.** `test_paste_simple` asserts that
  a `python` fence is skipped `non-target-lang` with no `only` argument, and
  WP3 must not weaken existing assertions. So every language is recognized
  and classified, but a caller opts in with `only=SUPPORTED_LANGUAGES` (or a
  subset). The WP4 coordinator should derive `only` from the enabled
  emitters, not rely on the default.
- **`only` must name normalized languages** (`bash python powershell sql
  prompt markdown`); anything else raises `UnknownLanguageError`. This is a
  deliberate narrowing: before WP3, `only={"json"}` would have extracted
  JSON fences as `lang="json"` blocks. That path was untested and has no
  artifact type or emitter, so it now fails clearly instead of producing
  candidates nothing can emit. Emitter names (`runbook`) and raw labels
  (`pwsh`) are the likely mistakes, and the error lists the valid names.
- **Supersession only groups within one language.** Previously moot
  (bash only). Now a Bash and a PowerShell block under the same heading
  would share a `name_proposal` and collapse into one "revision". They
  don't anymore. Exact-content hashing stays content-only (the `sha256`
  semantics are unchanged, so existing library hashes stay valid), which
  means two identical bodies in different languages share a hash. See
  limitations.
- **Comment-name fallback is per language.** `#` for bash, python,
  powershell, and markdown (a runbook's `# Title` is the name you want),
  `--` for SQL, none for prompts (a leading `#` in a prompt is prompt text).
  Bash behavior is byte-identical.
- **Skip details.** `non-target-lang` skips now carry `detail="unrecognized
  label"` or `"<language> not selected"`. The reason codes are unchanged.
  `unsupported-emitter` is a new reason, produced only by
  `EmitterRegistry.assign()`, never by the extractor.
- **`executable()` is a method**, answered per candidate: bash and python
  return True; powershell, sql, prompt, and runbook return False. It means
  "should be executable once approved"; drafts are never written `+x`
  (COMPILER_PLAN S3).
- **Python filenames use underscores** (`disk_audit.py`), so a compiled
  script is also importable. Other emitters keep the hyphenated slug.
- **Verification plans are data.** External checks carry an argv tuple
  (never a shell string), with the `ARTIFACT_PATH` (`"{artifact}"`) token
  where the path goes. Bash: `bash -n` and `shellcheck --severity=warning`,
  both required. Python: in-process `ast` parse (required) and
  `ruff check --select E9,F63,F7,F82` (advisory, because ruff isn't a
  soloctl dependency). Scaffolds return `checks=()` with `complete=False`,
  and the verifier must read that as "cannot auto-verify", never as a pass.
- **Every artifact gets a `verify-with` placeholder**, `.md` front matter
  included, so the COMPILER_PLAN "approve refuses while verify-with is the
  placeholder" gate works uniformly across types.

## What was verified, not just asserted

- **Mutation-checked**: each guarantee was deliberately broken and the
  suite confirmed to fail, then restored:
  1. an emitter importing `subprocess`
  2. an emitter calling `open()`
  3. supersession crossing languages
  4. the registry picking the first of several matches
  5. the secret scan skipping non-bash fences
  6. a newline in a header value injecting a header line
  7. a scaffold plan claiming `complete=True`

  All 7 were caught.
- **Emitter purity is AST-checked**, per AGENTS.md §1.4's "AST, not
  substring" rule. `test_emitter_modules_do_no_io_and_run_nothing` walks
  every module in `soloctl/emitters/` and fails on imports of
  `os/subprocess/shutil/pathlib/datetime/time/tempfile/socket/urllib/http`
  or on calls such as `open`/`exec`/`eval`/`write_text`/`chmod`/`now`.
- **The architectural boundary check was extended, not edited.**
  `test_extractor_contains_no_importer_specific_logic` is untouched, and a
  sibling test applies the same forbidden-word check to `classify.py` and
  `models.py`.
- **End to end at the library level**, the polyglot fixture runs through
  extract → `registry_from_config(load_config())` → `assign()` and gets 6/6
  candidates assigned under the default config. With 3 emitters enabled,
  `fences_seen == assigned + unsupported + skipped` holds.
- **The rendered Python output is `ast.parse`d** in tests, including a body
  that starts with `from __future__ import annotations`, so the header can't
  break the future-import rule.
- **README's API sample was executed** against the polyglot fixture and
  printed all six proposed filenames.
- **Full suite run in an independent fresh clone** of the pushed branch
  (AGENTS.md §2), not only in the working copy.

## Known limitations / assumptions (WP3 scope)

- **Same-body, different-language dedup**: `sha256` hashes content only, so
  an `echo hello` fenced as `bash` and as `powershell` share a hash, and
  `library_hashes` dedup would skip the second. This is harmless in
  practice and was kept for hash stability. If WP4 needs per-type dedup,
  key the library index on `(artifact_type, sha256)` rather than changing
  the hash.
- **Risk patterns are still the Bash-centric table**, applied to every
  language (annotation only, never blocking). PowerShell (`Remove-Item
  -Recurse -Force`, `Set-ExecutionPolicy`), SQL (`DROP`, `TRUNCATE`,
  `DELETE` without `WHERE`), and Python (`os.system`, `subprocess` with
  `shell=True`) have no specific patterns yet.
- **`markdown`/`md` fences always classify as runbooks.** Chat assistants
  also use them for README drafts, sample docs, and similar, so expect some
  false-positive runbook candidates. Classification is a static table by
  design (no content sniffing); a narrower label policy, e.g. only
  `runbook`, is a one-line change in `LABELS` if this proves noisy.
- **A ```` ```markdown ```` fence containing its own triple-backtick
  fences** is split by the CommonMark parser at the first inner fence. The
  standard workaround (4-backtick or `~~~` outer fences) works. This is a
  parser property, not something the extractor can fix.
- **Bash rendering imposes `set -euo pipefail` / `IFS=$'\n\t'`**, per the
  COMPILER_PLAN template, on bodies that weren't written for strict mode.
  Verification (WP5) is where a body that breaks under it should surface.
- **Scaffolded renders are real but minimal.** PowerShell has no
  `#Requires`/shebang handling. SQL has no statement splitting. Prompt has
  no variable/placeholder extraction. Runbook has no embedded-fence
  awareness.
- **`EmitContext` is caller-supplied** (source, timestamp, version), so
  rendering is deterministic, but nothing yet validates that `compiled_at`
  is ISO-8601.
- **Setup gap on `main` (pre-existing, not WP3)**: `pyproject.toml` doesn't
  declare the vendored `ucc-contracts`, so `pip install -e ".[dev]"` alone
  leaves 6 test modules failing to collect with `ModuleNotFoundError`. The
  README now documents `pip install -e third_party/ucc-contracts`. I didn't
  add it to `pyproject.toml`, since how the vendored dependency is declared
  is a UCC packaging decision (AGENTS.md §1.5).

## Next steps for Work Package 4

1. **Compilation coordinator** (`compiler/compile.py` + thin `soloctl
   compile`): parse the canonical transcript → `extract(only=<languages of
   enabled emitters>, library_hashes=<from library>)` →
   `registry.assign()` → render → **atomic draft writes** under
   `artifacts/drafts/{scripts,prompts,runbooks}/` via
   `library/atomic.py`. Map `artifact_type` to the directory there, not in
   emitters. Secret refusal must still precede any write, and dry-run must
   still write nothing and append no event (AGENTS.md §3 invariant).
2. **Collision resolution** against the library (`slug.sh`, `slug-2.sh`,
   ...) in the coordinator, using `propose_filename()` as the starting
   point. Emitters stay unaware of library state.
3. **Fence accounting in compile output**: report
   `fences_seen == written + skipped + unsupported`, the same nothing-
   disappears rule extended through emission.
4. **Finish the four scaffolded emitters**: real verification plans
   (`complete=True`), language-specific risk patterns, and the render
   refinements listed above.
5. **Tags and collections** (roadmap WP4).
6. Decide whether `compile` emits a `lib.compile` ledger event now or waits
   for the general envelope. HANDOFF WP2 says not to add an ad-hoc,
   differently-shaped event, and AGENTS.md requires dual-writing a
   `ucc.event`. Resolve that before writing any compile event.
7. Out of scope until WP5: executing `VerificationPlan`s,
   approval/manual verification, and manifest/index.

---

# Work Package 4 (items 1-3) — compilation coordinator, collisions, accounting

Built on `main` at `28219e4` (WP3 merged). Covers WP3's "Next steps for
Work Package 4" items 1-3. Items 4-5 (finishing the scaffolded emitters,
tags/collections) are not started. Item 6 (compile event) is deliberately
deferred: see the open decision below.

## What was added

- **`soloctl/compiler/compile.py`**: `compile_transcript(config, path, *,
  dry_run, registry, library_hashes, include_user, compiled_at)` returns a
  `CompileOutcome` (`drafts`, `skipped`, `unsupported`, `fences_seen`,
  `accounting`). Each `DraftOutcome` carries the resolved candidate, the
  emitter name, the absolute and library-relative path, the emitter's
  original `proposed_filename`, and `written`. The pipeline:
  1. whole-text secret scan;
  2. parse the canonical transcript (`parse_transcript`; non-canonical
     input raises `TranscriptParseError`), then
     `extract(only=SUPPORTED_LANGUAGES, ...)`, which scans every fence
     again;
  3. `registry.assign()`;
  4. resolve names and render **every** draft in memory;
  5. accounting self-check;
  6. write (skipped entirely on dry run).
  `KIND_DIRS` maps `artifact_type` → `scripts|prompts|runbooks`, here and
  not in the emitters.
- **`soloctl compile <transcript> [--dry-run] [--include-user]
  [--library]`** in `cli.py`: thin, renders the outcome. Exit `2` on a
  secret, `1` on any other `SoloctlError` (uninitialized library, parse
  error, emitter configuration error).
- **`tests/test_compile.py`** (46 tests): coordinator, collisions,
  accounting, the dry-run/secret/no-event invariants, the contract-free
  boundary, and the CLI. Suite: 376 → 422.

## Decisions made where the docs were silent or in tension

- **`only=SUPPORTED_LANGUAGES`, not "languages of the enabled emitters".**
  WP3's notes suggested deriving `only` from the enabled emitters. I didn't,
  because a fence whose emitter is disabled would then show up as
  `non-target-lang` ("python not selected"), which hides the cause.
  Extracting everything and letting `registry.assign()` decide puts those
  fences in the `unsupported` bucket as `unsupported-emitter` ("enable it
  in `enabled_emitters`"). It also avoids a hand-kept emitter → language
  table, since emitters only expose `supports()`. Without this, the
  `unsupported` term in the accounting would always be zero with the
  built-in emitters.
- **Collision resolution goes through the emitter, not around it.** On a
  collision the coordinator hands the emitter
  `replace(candidate, name_proposal=f"{name}-{n}")` and asks again. So the
  emitter keeps its naming rules (Python gives `disk_audit_2.py`), and the
  header's `name:` line always matches the file it is in. Emitters still
  know nothing about library state.
- **A name is "taken" if it exists in `drafts/<kind>/` or
  `approved/<kind>/`, or was claimed earlier in the same run.** Names are
  per kind directory: a prompt and a runbook may both be `foo.md`.
  `revoked/` and `superseded/` are flat and not consulted, since nothing
  writes there yet. Revisit when approval/revocation lands.
- **TOCTOU is handled, not just documented.** Writes use
  `atomic_write_text(..., exist_ok=False)`. If a file appears between
  planning and writing, the coordinator moves to the next free suffix and
  re-renders, so another writer's file is never clobbered. Suffixes are
  capped at `MAX_COLLISION_SUFFIX = 1000`; past that it refuses
  (`LibraryError`) instead of spinning.
- **Whole-text secret scan before extraction.** The extractor already
  refuses on any fence. The coordinator also scans the whole transcript
  (prose included), like `import` does: D4 is whole-input abort, and
  descriptions harvested from prose end up in draft headers. It uses the
  same `library/scrub-patterns.toml` that `import` uses. The scan runs
  before parsing, because `TranscriptParseError` messages quote the
  offending front-matter line, and that line could hold the secret.
- **Render everything, then write.** An emitter error, a secret, an
  accounting mismatch, or collision exhaustion all leave `artifacts/`
  byte-identical. A mid-batch I/O failure (disk full) can still leave the
  earlier drafts in place; they're complete files, never partial, thanks
  to the atomic writes.
- **Source strings.** `SourceRef.path` (and the refusal location) is the
  transcript path relative to the library root when the transcript is
  inside the library, otherwise the path as given. The header's
  `source:` is `<transcript.source> [<exported_at>] "<title>"`.
- **Uninitialized library refuses** (`LibraryError`, "run soloctl init")
  instead of creating `artifacts/drafts/` on the fly. That holds for dry
  run too.

## Invariants and how they're enforced

- **Secret refusal before any write**: parametrized over assistant fence,
  user-turn fence, prose, and unsupported (`yaml`) fence × real/dry. Each
  asserts the library tree is byte-identical afterwards. A secret in
  malformed front matter is refused before the parser can quote it.
- **Dry run writes nothing and appends no event**: whole-tree snapshot
  before/after. Dry and real runs propose identical paths.
- **No compile event in either mode**: `events.jsonl` unchanged and
  `events/artifact-compiler.jsonl` not created after a real compile.
- **Contract-free core**: an AST check that `compile.py` imports neither
  `ucc_contracts` nor any edge module (`ucc_events`, `artifact_store`,
  `artifact_port`, `idempotency_store`, `idempotent_import`), plus a
  subprocess check that importing `soloctl.compiler.compile` loads none of
  them transitively. `cli.py` is the edge and still imports `ucc_events`
  for `import`; that's fine.
- **Mutation-checked**: each of these was deliberately broken and the
  suite confirmed to fail, then restored:
  1. dropping the whole-text scan
  2. a dry run that writes
  3. not checking `approved/`
  4. `exist_ok=True`
  5. dropping the accounting check
  6. importing `ucc_events` from `compile.py`
  7. not tracking intra-run claims
  8. no race retry
  9. falling back to the extractor's default `only`

  All 9 were caught.

## Open decision: compile ledger event (WP3 next-step 6) — still open

`compile` appends **no** event, on purpose. Writing one now forces one of
two bad options:
- an ad-hoc `lib.compile` legacy-ledger line, which HANDOFF WP2 says not to
  add before the general envelope exists;
- or a legacy line *plus* a `ucc.event` dual-write (AGENTS.md §1 event
  conventions), which couples this path to `ucc_events`/`ucc_contracts`
  while the event contract is still moving.

So the core pipeline stays contract-free and silent for now. To resolve it,
someone has to decide:
1. Does compile get audited before the Phase 20 general ledger envelope,
   or only after?
2. If before, what is the `ucc.event` type and subject? Compile creates
   drafts, which are not S2-1 Artifact records, so there is no real
   `art_`/`rev_` ID to use, and fail-closed forbids inventing one. The
   subject would have to be an operation placeholder like the
   transcript-import one.
3. Should a real (non-dry) secret refusal during compile be audited, as it
   is for import (AGENTS.md §3)? Today it isn't, because there's no event
   at all.

When it's decided, the event call belongs in the CLI/edge layer, or in an
injected callback, not in `compile.py`, so the core stays contract-free.
Dry run must keep appending nothing.

## Known limitations (WP4 items 1-3 scope)

- **No library-level dedup.** No hash index exists until manifest/index
  (WP5). `compile_transcript` accepts `library_hashes` (it's passed to
  `extract()`), but the CLI passes an empty set. Compiling the same
  transcript twice therefore writes `-2` drafts. It never overwrites, but
  it does duplicate. Recovering hashes from rendered drafts would mean
  stripping emitter-specific headers and preambles, which is fragile, and
  embedding a hash line would change every emitter's output. Either belongs
  with the manifest work. Per WP3's limitation, key the index on
  `(artifact_type, sha256)`.
- **Drafts are `0600`**, inherited from `tempfile.mkstemp` in
  `library/atomic.py`, the same as transcripts. They're never executable,
  as COMPILER_PLAN S3 requires. Approval decides the final mode.
- **No `--only`/per-emitter CLI selection**; use `enabled_emitters` in
  `soloctl.toml`. No `--all-revisions` either. The coordinator still
  handles intra-run name clashes, so adding it later is safe.
- **Concurrency**: TOCTOU-safe per file, but two concurrent compiles of the
  same transcript simply produce interleaved suffixes. Single-operator
  tool; no locking.

## Next steps

1. Resolve the open decision above, then wire the compile event at the
   edge (real runs only; refusals per the decision).
2. WP3 next-steps 4-5 are unchanged: finish the scaffolded emitters (real
   verification plans, language risk patterns), then tags/collections.
3. WP5: manifest/index, which gives library-level dedup and the
   `library_hashes` source; verification execution; approval of drafts
   (and its `revoked/`/`superseded/` collision namespace).

---

# Work Package 4 (items 4-5) — finished emitters, risk patterns, tags and collections

Built on `main` at `1e8ba10` (WP4 items 1-3 merged). Covers WP3's "Next
steps for Work Package 4" items 4 and 5. Item 6 (compile event) is still the
open decision recorded above; nothing here appends an event. Baseline 422
passed; now 583.

## What was added

- **Verification plans** (data only; execution is WP5) for the four
  scaffolded emitters:
  - `powershell.py`: `pwsh-parse` (`[Parser]::ParseFile`, which parses
    without executing) and `psscriptanalyzer`. Both advisory, so
    `complete=False`.
  - `sql.py`: `sql-lexical` (in-process, required) and `sqlfluff parse
    --dialect <mapped>` (advisory). `complete=True`.
  - `prompt.py`: `prompt-front-matter`, `prompt-body`, `prompt-placeholders`
    (in-process, required). `complete=True`.
  - `runbook.py`: `runbook-front-matter`, `runbook-title`,
    `runbook-fences-labeled` (markdown-it, required). `complete=True`.
- **Language risk patterns** in `compiler/extract.py`: `_LANG_RISK` (public
  as `LANG_RISK_PATTERNS`) for `powershell` (5), `sql` (5) and `python` (4),
  applied after the generic table, to fences of that language only.
  `extract(lang_risk_patterns=...)` overrides them.
- **Render refinements**: a PowerShell body shebang is hoisted to line 1
  (never added); `#Requires` lines stay in place, are listed in the plan
  notes (`PowerShellEmitter.requires()`), and are skipped by the PowerShell
  comment-name fallback. Prompt front matter gains `placeholders: [...]`
  (`find_placeholders()`), just before `verify-with`.
- **`emitters/base.py`**: `VerificationPlan.complete` now documents its WP4
  meaning (below); new helpers `risk_notes()` (Bash/Python switched to it,
  same output) and `leading_shebang()`; `markdown_front_matter(extra=...)`.
  The unused `scaffold_plan()` helper was removed.
- **Tags and collections** (approved design: library-level registries):
  - `library/refs.py`: references, the generation stamp, containment,
    and deterministic JSON I/O.
  - `library/tags.py`: `library/tags.json`.
  - `library/collections.py`: `library/collections/<name>.json`.
  - `library/paths.py`: `tags_file`, `collection_file()`.
  - `errors.py`: `InvalidNameError`, `UnknownArtifactError`,
    `AmbiguousArtifactError`, `StaleReferenceError`,
    `UnknownCollectionError`, `CollectionConflictError`,
    `RegistryCorruptError`, all `LibraryError` subclasses.
- **CLI**: `soloctl tag add|remove|list` and `soloctl collection
  create|add|remove|show|list`, thin over the service functions. Every
  refusal exits `1`.
- **Tests**: `tests/test_emitter_plans.py` (42), `tests/test_risk_patterns.py`
  (41), `tests/test_tags_collections.py` (78). In `tests/test_emitters.py`,
  five assertions that pinned the scaffold state were updated to the new
  truth: `complete is False and checks == ()` (PowerShell: still
  incomplete, now with advisory checks), `complete is False` → `True` for
  SQL/prompt/runbook (runbook's "not designed yet" note → its risk note),
  and the hostile-front-matter line count 8 → 9 (the `placeholders` line).
  The scaffold tests were renamed `*_basics`; nothing else in them changed.

## Decisions made where the docs were silent or in tension

- **What `complete` means now.** `complete=True` iff the plan has at least
  one *required* check, and for these four emitters that check is one
  soloctl runs in-process. A tool soloctl doesn't depend on is advisory
  (`required=False`). WP3's Bash plan (`bash -n` + `shellcheck`, both
  required, external) predates this rule and was left unchanged; WP5
  should decide whether Bash is held to it too.
- **PowerShell stays `complete=False`.** Its only real parser is pwsh, so
  there's no honest in-process check. A brace-balancing "parser" would
  claim more than it checks. WP5 can promote `pwsh-parse` to required where
  pwsh is present, which would make the plan complete.
- **PowerShell argv carries a fixed script.** `pwsh -Command` joins
  trailing arguments into the command text, so the path would become code.
  `-CommandWithArgs` (pwsh 7.4+) passes it as `$args[0]` instead. The two
  scripts are the module constants `PWSH_PARSE_SCRIPT` and `PSSA_SCRIPT`.
  No artifact content is interpolated into them, and a test proves argv is
  identical for a benign and a hostile body. `-NoProfile` keeps a user
  profile from running code.
- **`ARTIFACT_PATH` is a whole argv element.** The PowerShell scripts
  contain `{ }`, so WP5 must substitute by element equality, never
  `str.format`. A test checks every emitter's plan for this.
- **SQL `sql-lexical` is required although it is not a parse.** The brief
  asked for an in-process sanity check, and this one catches truncated
  pastes, which is the common failure. Its description says "Not a parse"
  so no one reads it as more. The sqlfluff dialect comes from a fixed table
  (`postgresql|postgres → postgres`, `mysql`, `sqlite`, `tsql`, `ansi`);
  anything else falls back to `ansi` with a plan note, so a config string
  never becomes an unvetted argv value.
- **"No leftover placeholders" vs. prompt templates.** `{input}` in a
  prompt is intentional, so the lint can't ban placeholders. The emitter
  declares them in front matter, and the lint fails on any undeclared
  `{name}`/`{{ name }}`, any declared-but-unused one, or editorial
  fill-ins (TODO, TBD, FIXME, `[insert …]`, `<insert …>`). JSON
  examples, `{0}`, and shell `${HOME}` are not placeholders. The key is
  always present (`[]` = none found).
- **Risk-pattern scope.** The Bash table keeps applying to every language
  (unchanged behavior); language tables are additive. `run-as-admin`
  (`#Requires -RunAsAdministrator`, `-Verb RunAs`) wasn't in the brief; I
  added it as PowerShell's `sudo`. DELETE/UPDATE "without WHERE" means no
  `WHERE` from a statement start (line start or `;`) to the next `;`, which
  keeps `ON DELETE CASCADE` from flagging.
- **Tags/collections: registry files** (operator-approved). D3 governs an
  artifact's compile-time metadata (header/front matter, no per-artifact
  sidecars), and §6 forbids in-place edits; library-level `tags.json` and
  `collections/<name>.json` are neither, and tagging never changes an
  artifact's bytes (tested).
- **References are `<kind>/<filename>` + the `compiled:` header value.**
  Collision resolution already makes a name unique across `drafts/<kind>/`
  and `approved/<kind>/`, so the ref survives approval moving the file.
  All artifacts from one compile run share one stamp (the run timestamp),
  so the stamp identifies the run; with the ref, that is unique. A stamp
  mismatch is `stale`: never re-attached, `add` refuses, `remove` still
  works. No `art_`/`col_` ID is invented (AGENTS.md §1.2). Only the header
  is read for the stamp; a `compiled:` line in the body never counts.
- **Idempotence rules.** Duplicate add, absent remove and re-create with
  the same (or no) metadata are no-ops that write nothing. `remove` refuses
  only if the artifact is unknown to both the registry and the disk.
  `collection add` checks every argument before writing (all-or-nothing).
  Invalid names are refused with a suggested slug, never rewritten.
- **Files in `collections/` that aren't `<valid-name>.json`** (READMEs,
  crash-left `.tmp` files) are ignored by `list`; a corrupt collection file
  is refused, and corrupt registries are never overwritten.
- **Not a UCC schema change.** `soloctl.tags/1` and `soloctl.collection/1`
  are local file formats, not `ucc-contracts` schemas, so CLAUDE.md's
  "update the roadmap §2/§8 and standards §17" rule isn't engaged.

## What was verified, not just asserted

- **Mutation-checked, Part A (23/23 caught)**:
  1. Bash given a language table
  2. language tables applied to every language
  3. DELETE ignoring WHERE
  4. DELETE not anchored to a statement start
  5. eval/exec lookbehind dropped
  6. remove-recurse-force needing only `-Recurse`
  7. flag dedupe removed
  8. `#Requires` name skip removed
  9. that skip leaking into Bash
  10. `pwsh-parse` made required
  11. PowerShell plan claiming complete
  12. artifact content interpolated into the pwsh script
  13. the path token embedded in a script
  14. shebang not hoisted
  15. shebang left in the body
  16. `#Requires` not noted
  17. `sql-lexical` not required
  18. unknown dialect passed through to sqlfluff
  19. SQL risk notes dropped
  20. placeholders missing from front matter
  21. `${x}` treated as a placeholder
  22. placeholder dedupe removed
  23. runbook complete with no required check
- **Mutation-checked, Part B (18/18 caught)**:
  1. stamp guard skipped
  2. status ignoring the stamp
  3. a no-op that writes
  4. ref regex letting paths through
  5. `locate` bypassing `LibraryPaths.resolve` (symlink escape)
  6. names accepting upper case
  7. `collection add` skipping unknown artifacts
  8. ambiguity check removed
  9. `create` clobbering a concurrent create
  10. create conflict ignored
  11. corrupt registry read as empty
  12. `tag remove` accepting unknown artifacts
  13. stamp read beyond the header
  14. member dedupe removed
  15. `tags.py` importing `ucc_events`
  16. `list` not filtering invalid names
  17. bad tag names tolerated in `tags.json`
  18. registry bytes depending on operation order

  One honest note on item 18: mutating only `sorted()` in `_save`, or only
  `sort_keys` in `write_json_doc`, is not caught, because each alone keeps
  the order. Breaking both is caught.
- **Contract-free boundary**: AST check that `refs.py`/`tags.py`/
  `collections.py` import no edge module, plus a subprocess check that
  importing them loads none transitively (same rule as `compile.py`).
- **End to end**: `soloctl compile` on a PowerShell/SQL/prompt transcript
  produced a hoisted shebang, the `remove-recurse-force` and
  `delete-no-where` flags, and `placeholders: ["ticket", "team"]`; then
  every `tag`/`collection` command was run against those drafts, including
  refusals and a deleted member showing `MISSING`.
- **Full suite in an independent fresh clone** of the pushed branch.
- **Not verified**: `pwsh`, `sqlfluff`, `shellcheck` and `ruff` are not
  installed on the build machine, so the external argv tuples are checked
  as data only. In particular, the claim that `-CommandWithArgs` needs
  pwsh 7.4+, and the exact exit-code behavior of `sqlfluff parse`, should be
  confirmed when WP5 first runs them.

## Known limitations (WP4 items 4-5 scope)

- **The in-process checks are specified, not implemented.**
  `sql-lexical` and the prompt/runbook lints exist as names and precise
  descriptions; the code that runs them belongs to the WP5 verification
  engine (rule 8: verification is separate from emission), just like
  WP3's `python-ast-parse`.
- **Risk patterns are dumb regex by design**: SQL patterns match inside
  comments and string literals; `UPDATE … SET a = (SELECT … WHERE …)` hides
  a missing outer WHERE; PowerShell download-then-`Start-Process` isn't
  caught; the generic Bash table can still fire on other languages (e.g.
  `dd` in a SQL date format), as before.
- **`library/risk-patterns.toml` still only feeds the generic table.**
  Per-language TOML tables weren't added.
- **Tags and collections are filesystem curation, not S2-1 record
  metadata.** README notes that S2-1 governance is record-based and the
  `drafts/approved/...` directories are projections. A ref names a file
  there, not an `art_` record; WP5 decides how a draft becomes a record and
  must carry curation across explicitly, never infer it.
- **Lost updates under concurrent writers**: `tags.json` is
  read-modify-replace. Each write is atomic (no torn file), but two
  simultaneous `tag add`s can drop one. Single-operator tool; no locking.
- **Revoked/superseded artifacts read as `missing`**, since nothing moves
  files there yet. No `collection delete` or rename, and no `compile --tag`.

## Next steps for WP5

1. Verification engine: execute plans; implement `sql-lexical` and the
   prompt/runbook lints to the descriptions above; substitute
   `ARTIFACT_PATH` by whole-element equality with an absolute path; treat
   `complete=False` as "cannot auto-verify". Decide whether `pwsh-parse`
   becomes required when pwsh is present, and whether Bash's required
   external checks fit the advisory rule.
2. Approval must keep `<kind>/<filename>` and rewrite only the `review:`
   line, so the `compiled:` stamp and every tag/collection ref stay valid
   without a multi-file write. If approval ever renames, it must rewrite
   `tags.json` and every collection in the same operation.
3. Revocation/supersession: teach `refs.status_of` to report `revoked`/
   `superseded` instead of `missing`; exclude them from the manifest but
   keep the registry entries. `revoked/` and `superseded/` are flat, so
   `prompts/foo.md` and `runbooks/foo.md` collide there; fix that layout
   and add both to the collision namespace.
4. Manifest/index: read `tags.json` and `collections/*.json` as inputs (they
   are operator data, not derived). Once a hash index exists, a
   `soloctl.tags/2` can key refs on `(artifact_type, sha256)`.
5. Resolve the compile-event decision; tag/collection events follow the
   same answer.

---

# Work Package 5a — verification engine (roadmap step 19)

Built on `main` at `05bfb28` (WP4 items 4-5 merged, PR #6). Covers WP4's
"Next steps for WP5" item 1. Approval, revocation, manifest/index and
events (items 2-5) are not started. Baseline 583 passed; now 695.

## What was added

- **`soloctl/verification/`**, a new package:
  - `models.py`: `CheckOutcome`, `CheckResult`, `VerificationReport`, the
    status and verdict vocabularies, and `MANUAL_NOTE`.
  - `engine.py`: `run_plan(plan, artifact, *, timeout)` runs every check
    in plan order and returns a report. `decide()` is the verdict policy.
    `substitute_path()` does the `ARTIFACT_PATH` substitution.
    `IN_PROCESS_CHECKS` maps check names to implementations. The engine
    writes nothing.
  - `python.py` (`python-ast-parse`), `sql.py` (`sql-lexical`),
    `markdown.py` (prompt and runbook lints, plus a front-matter parser for
    soloctl's flat `key: <JSON>` form).
  - `service.py`: `verify_artifact(config, artifact, *, timeout,
    verified_at)` resolves the artifact (`library.refs`), rebuilds its plan
    (`plan_for`), runs it, and writes `verification/<kind>/<filename>.json`.
- **`soloctl verify <artifact> [--timeout S] [--library]`** in `cli.py`:
  thin. Exit `0` passed, `5` failed, `6` inconclusive, `1` refused.
- **`errors.py`**: `VerificationError(SoloctlError)`.
- **Tests**: `tests/test_verification.py` (112). No existing test changed.

## Decisions made where the docs were silent or in tension

- **Verdict policy (provisional, from the brief; the operator may revise
  it).** Statuses are `passed`, `failed`, `not-run` (tool not on PATH, or
  no implementation for an in-process name) and `error` (timeout, exec
  failure). The verdict is `failed` if a required check failed; otherwise
  `inconclusive` if the plan is `complete=False`, has no required check,
  or a required check is `not-run`/`error`; otherwise `passed`. A failure
  beats incompleteness: a real failure is evidence even in an incomplete
  plan. Advisory results are recorded and never move the verdict.
- **Plans are rebuilt, not stored** (operator-locked 2026-10-20; see
  "Locked decision" below). Compile doesn't persist plans, and
  compile.py/emitters weren't changed. `plan_for()` picks the one built-in
  emitter whose kind directory and extension produce the ref (among *all*
  built-ins: `enabled_emitters` governs compile, not checking), builds a
  transient candidate from the file (language, type, SQL dialect from
  `-- dialect:`, risk flags from the header or front matter, body = file
  text), and calls `verification_plan()`. The candidate's hash fields stay
  empty rather than invented; plans don't read them. A test compiles 12
  artifacts under three `default_sql_dialect` settings and asserts each
  rebuilt plan equals the compile-time plan. SQL is rebuilt with no
  default dialect, because the header already records the resolved one.
- **External checks.** `shutil.which(argv[0])`, then
  `subprocess.run(argv, stdin=DEVNULL, capture_output=True, timeout=…,
  cwd=<artifact dir>, shell=False)`. argv[0] becomes the resolved
  executable, so PATH isn't searched twice. `ARTIFACT_PATH` is replaced
  only in elements equal to it, with the absolute path. Exit 0 is pass and
  anything else is fail. Output (stdout+stderr) is kept up to 4000 chars.
  The environment is inherited.
- **Same bytes for every check.** The engine hashes the file before the
  first check and after the last; any change refuses the run. The service
  also refuses if the engine's hash differs from the bytes it built the
  plan from. Non-UTF-8 files are refused, since soloctl only writes UTF-8.
- **`sql-lexical` dialect families** come from the header's dialect:
  `postgres` (dollar quotes, `E''` escapes, nested comments), `mysql`
  (backslash escapes, backticks, `#` comments), `sqlite` (backticks,
  brackets), `tsql` (brackets, nested comments, `GO` lines). Unspecified or
  unmapped dialects get only the standard rules, and failures then carry a
  "label the fence" hint. Statement count, closure and paren balance are
  computed outside comments and quoted text, as the description says.
- **Front matter "well-formed"** means soloctl's own form: every field line
  is `key: <JSON>`, no duplicate keys, the block is closed, and the keys
  soloctl writes are present with the right types (strings; `risk-flags`
  and `placeholders` lists of strings). Blank and `#` comment lines are
  tolerated. A hand-added plain YAML scalar fails. There's no YAML
  dependency, and the brief forbids adding one without asking.
- **Editorial fill-ins**: `TODO`/`TBD`/`FIXME` are matched as upper-case
  words only (so "a todo list" passes); `[insert …]` and `<insert …>` are
  case-insensitive. The body is scanned, not the front matter.
  Placeholder comparison is set-based, using `emitters.prompt.find_placeholders`.
- **Runbook lints** use `MarkdownIt("commonmark")`, the extractor's parser,
  on the body below the front matter. "First block is a heading" accepts
  ATX and setext headings. Only fences are checked; indented code blocks
  aren't fences.
- **Bash and PowerShell plans unchanged.** Bash keeps its two required
  external checks, which fits the policy: without `shellcheck` a Bash
  artifact is inconclusive. `pwsh-parse` stays advisory, so PowerShell is
  always inconclusive. Promoting it "where pwsh is present" would make the
  plan depend on the machine. That is an emitter/policy change for the
  operator, not an engine change (see open decisions).
- **Result records**: `library/verification/<kind>/<filename>.json`, schema
  `soloctl.verification/1` (a local file format, not a `ucc-contracts`
  schema, so roadmap §2/§8 and standards §17 aren't engaged). Keyed by the
  same `<kind>/<filename>` ref as tags, so it survives approval moving the
  file. Each record carries `compiled`, `sha256`, `state`, `verdict`,
  `reasons`, per-check results and `scope: "automatic"` plus the
  manual-verification note. Written with `write_json_doc` (atomic,
  deterministic); the path goes through `LibraryPaths.resolve`. Only the
  latest run is kept; re-running overwrites it.

## What was verified, not just asserted

- **One focused test per check** (8 in-process checks, each with passing
  and failing cases), plus the verdict policy, external execution
  (substitution, hostile content, timeout, truncation, stdin, mid-run
  change), persistence (atomic-write spy, determinism, symlink escape,
  refusals write nothing, artifacts and `events.jsonl` byte-identical),
  plan round-trip, the CLI exit codes, and the contract-free boundary (AST
  check plus a subprocess import check, the same rule as `compile.py` and
  `library/tags.py`). AST checks also confirm that only `engine.py` imports
  `subprocess`, that it calls nothing but `subprocess.run`, with
  `shell=False`, `stdin` and `timeout`, and that `substitute_path` uses
  equality, not `format`/`replace`.
- **Mutation-checked (40/40 caught)**, each broken on purpose in a scratch
  copy, `tests/test_verification.py` confirmed to fail, then restored:
  1. substring `replace` of `ARTIFACT_PATH`
  2. relative path substituted
  3. `shell=True`
  4. missing tool counted as passed
  5. advisory checks deciding
  6. `complete=False` ignored
  7. no timeout
  8. stdin inherited
  9. unknown in-process check passing
  10. mid-run change not detected
  11. engine importing `ucc_events`
  12. `ast.parse` skipped
  13. SQL unclosed literal ignored
  14. unclosed block comment ignored
  15. open `(` ignored
  16. stray `)` ignored
  17. terminator not required
  18. no-statement accepted
  19. tsql `GO` not recognized
  20. dollar quotes ignored
  21. MySQL backslash escapes ignored
  22. undeclared placeholder ignored
  23. unused placeholder ignored
  24. fill-ins ignored
  25. fill-in words case-insensitive
  26. blank prompt body accepted
  27. missing front-matter key accepted
  28. wrong kind accepted
  29. duplicate key accepted
  30. non-JSON value accepted
  31. unclosed front matter accepted
  32. runbook title unchecked
  33. unlabeled fence ignored
  34. non-atomic record write
  35. record path bypassing `resolve`
  36. rebuilt plan ignoring the header dialect
  37. rebuilt plan dropping risk flags
  38. manual note dropped
  39. plan/check hash mismatch ignored
  40. inconclusive exiting 0

  The first run caught 38/40. Mutations 20 and 39 were missed: the
  dollar-quote test body didn't need dollar quoting (an `E''` string
  masked it), and the service-level hash guard had no test. Both tests were
  fixed and both mutations are now caught.
- **End to end**: `init` → `compile` (polyglot fixture) → `verify` on
  every draft via the CLI. Prompt, runbook, SQL and Python pass; Bash is
  inconclusive (no shellcheck); PowerShell is inconclusive.
- **Full suite in an independent fresh clone** of the pushed branch.
- **Not verified**: `shellcheck`, `ruff`, `sqlfluff` and `pwsh` are still
  not installed on the build machine. External execution is tested with
  fake `/bin/sh` tools on an isolated PATH, and with real `bash -n`. So
  WP4's open questions remain open: whether `-CommandWithArgs` needs pwsh
  7.4+ and `sqlfluff parse`'s exit codes. If sqlfluff exits 0 on a parse
  error, it would read as an advisory pass. Advisory results never decide,
  but this should be confirmed on a machine that has these tools.

## Locked decision: where `verify` gets its plan (operator, 2026-10-20)

**Approach A, rebuilding the plan at verify time, is locked.** The
operator chose it over approach B, storing the plan at compile time.

- **Why A**:
  - compile.py and the emitters stay unchanged;
  - there's no per-artifact plan file (COMPILER_PLAN D3);
  - drafts compiled before WP5a can be verified;
  - only argv from soloctl's own code is ever executed, so a tampered
    library file can't choose what `verify` runs;
  - emitter plan fixes reach existing artifacts.
- **Accepted costs**:
  - The plan depends on the header's `dialect:`/`risk-flags:` values. The
    dialect goes through a fixed table, and the flags only affect notes.
  - It needs a small kind+extension → emitter table and a transient
    candidate.
  - Checks can drift from what compile would have promised. The result
    record stores the checks that actually ran, which preserves the audit
    trail.
- **Guard**: `test_rebuilt_plan_equals_the_compile_time_plan`. Any future
  emitter whose plan reads another candidate field must extend
  `plan_for()` and that test.
- **Revisit only if** approval needs to prove the plan an artifact was
  verified against at compile time. In that case, add a plan fingerprint to
  the result record rather than storing executable plans.

## Open decisions flagged (not made here; still open after the merge)

1. **S2-1 vs. file results.** S2-1 has canonical `ucc.verification`
   records (`canonical/artifact-compiler/verifications/`, states
   `not_required|pending|passed|failed|expired`), and README says
   governance authority is record-based. WP5a's files are filesystem
   evidence about a draft's bytes, with no `ver_` ID (none is invented,
   AGENTS.md §1.2) and no bridge to those records. Whether approval reads
   these files, S2-1 records, or both, and how `inconclusive` maps onto
   the S2-1 states (there's no equivalent), belongs to the
   approval-authority decision.
2. **Verdict policy** is the brief's provisional one. In particular: should
   a missing tool for a *required* check stay inconclusive, or should Bash
   move its external checks to advisory like the WP4 rule?
3. **PowerShell**: should `pwsh-parse` become required (with
   `complete=True`)? That would make PowerShell verifiable on machines with
   pwsh 7.4+ and failed/inconclusive elsewhere.
4. **History**: only the latest run is kept. If approval needs "the
   verification this approval was based on", keep per-run records, e.g.
   `verification/<kind>/<filename>/<verified_at>.json`, or embed the sha256
   in the approval.
5. **Events**: `verify` appends nothing, by the same reasoning as the
   compile-event decision (WP4 items 1-3). A verify event would follow
   that answer.

## Known limitations (WP5a scope)

- `sql-lexical` is lexical by design: it doesn't know keywords, so `SELECT
  FROM;` passes. MySQL's `--` comments are recognized without the
  required trailing space. tsql `GO` only counts alone on its line.
- `python-ast-parse` catches parser errors only. Compiler-stage errors
  (`return` outside a function, `nonlocal` at module level) pass, as the
  check's description says.
- External tools inherit the environment and run in the artifact's
  directory, so tool config files found from there (e.g. a
  `pyproject.toml` above the library, or `.shellcheckrc`) apply. ruff's
  `exclude` could make it skip the file and exit 0. That's advisory, but
  it's an unverified pass.
- No sandbox: the roadmap lists `verification/sandbox.py`. Nothing here
  executes artifact code; every check only parses or lints. A check that
  runs the artifact would need that sandbox first.
- `verify` does one artifact per call: no `--all`, no batch over a
  collection or tag.
- Concurrent `verify` runs on the same artifact race on the record file;
  each write is atomic, and the last one wins. Single-operator tool, no
  locking.

## Next steps

1. Decide open decisions 1-3 (the plan-source question is locked, above),
   then build approval (roadmap step 20) on
   top. COMPILER_PLAN's "approve refuses while `verify-with` is the
   placeholder" gate and a "latest verification record matches the current
   sha256 and passed" gate are both available now.
2. Confirm the external tools' exit-code behavior on a machine that has
   shellcheck, ruff, sqlfluff and pwsh 7.4+.
3. Revocation/manifest/index and the event decision, as WP4's next steps
   2-5 describe.

---

# Locked decision: S2-1 records are the approval authority (operator, 2026-11-29)

This closes decision 1 from WP4 (items 4-5) and the first item of WP5a's
"Open decisions flagged". The operator chose records over folders.

**Decision.** Whether an artifact is approved, verified or published is
whatever the S2-1 canonical records say (`canonical/artifact-compiler/`:
`ucc.artifact`, `ucc.artifact_revision`, `ucc.verification`,
`ucc.approval`, `ucc.publication`). The `drafts/` and `approved/`
folders do not decide state.

- `soloctl lib approve` (WP5b) is an edge command. It goes through the
  existing `ArtifactPort`/`artifact_store` path and then writes the copy
  into `approved/<kind>/<filename>`. `approved/` is a projection that can
  be rebuilt from the records.
- `drafts/` is unchanged. Compile still writes there, and drafts are still
  not records, so they have no `art_`/`rev_` ID (AGENTS.md §1.2).
- The compile core, `library/tags.py`, `library/collections.py` and
  `soloctl/verification/` stay contract-free. Only the edge imports
  `artifact_port`/`artifact_store`.
- This overrides COMPILER_PLAN D2 ("directory is truth") for approval
  state. The operator is source-of-truth #1, and S2-1 is already merged.
- Approval must keep `<kind>/<filename>` when it writes the projection, so
  tag and collection references stay valid (WP4 items 4-5).

## What this settles

- The manifest and approval gates read records, not folders. A WP5a file
  result in `library/verification/` is evidence about a draft's bytes, not
  an authority. Approval needs a `ucc.verification` record for the
  revision.
- `inconclusive` from `soloctl verify` must never become a `passed`
  record. It maps to `pending`, or to no record at all; WP5b picks one.
- Revocation and withdrawal act on records (`withdraw_publication`), and
  the folders follow.

## Consequences found while recording this (facts, checked on `main` at `4adca6c`)

1. **Prompts and runbooks cannot become records yet.** The vendored
   `ucc-contracts` v0.3.0 `ucc.artifact` schema fixes `artifact_type` to
   `"script"`, and `artifact_store.create_script_revision` writes only
   scripts (default `content_path` `bin/script.sh`). With records as the
   authority, PowerShell/SQL/Bash/Python scripts can be approved, but
   prompts and runbooks can't until the contract allows them. This is a
   new open decision (below). Never write a prompt as a `script` record to
   get around it.
2. **There is no port method for verification records.**
   `artifact_store.record_verification` exists, but `ArtifactPort`'s seven
   methods (`get_revision`, `resolve_publication`,
   `verify_execution_eligibility`, `create_script_revision`,
   `approve_revision`, `publish_revision`, `withdraw_publication`) have no
   verification method. WP5b has to bridge `verify` results into
   `ucc.verification` records through the store at the edge, or the port
   needs a new method, which is an upstream contract question.
3. **Every mutation needs a canonical actor ID** (`created_by`, `act_…`).
   The single operator needs a real actor ID from configuration or an
   existing record; it must never be invented (AGENTS.md §1.2).
4. **Approval now depends on the vendored contracts.** This line stays on
   v0.3.0. The separate `ucc-stage3-base` line has adopted later contracts
   (PRs #8–#11); that line is not this one's concern, and nothing here
   touches it.

## Locked: scripts only for now (operator, 2026-11-29)

Prompt and runbook approval (consequence 1) is decided: **only scripts are
approved as S2-1 records for now.** Prompts and runbooks stay unapproved
drafts until an upstream `ucc.artifact` allows those types.

- WP5b's `lib approve` accepts `scripts/<filename>` (Bash, Python,
  PowerShell, SQL) and refuses `prompts/…` and `runbooks/…` with a typed
  error that says why (the contract allows only `script` artifacts), never
  a silent skip.
- There is no folder-based approval fallback for prompts or runbooks, so
  there is still exactly one approval authority.
- They can still be compiled, verified, tagged and collected as drafts;
  the manifest (built from records) won't list them.
- Never write a prompt or runbook as a `script` record to get around this.
- **Revisit when** a re-vendored `ucc-contracts` adds prompt/runbook
  artifact types; that re-vendor is itself a separate, deliberate decision.

## Locked: `revoked/<kind>/` and `superseded/<kind>/` (operator, 2026-11-29)

The flat `revoked/` and `superseded/` folders become per-kind, mirroring
`drafts/` and `approved/`:

```text
artifacts/revoked/{scripts,prompts,runbooks}/
artifacts/superseded/{scripts,prompts,runbooks}/
```

- This fixes the cross-kind collision: `prompts/foo.md` and
  `runbooks/foo.md` can both be revoked without clashing.
- Like `approved/`, both are projections of the records, written at the
  edge; the move keeps `<kind>/<filename>`.
- Not implemented yet. WP5b does it:
  - `LibraryPaths.required_directories()` creates the kind
    subdirectories, so `init` lays them out (existing libraries gain them
    on the next `init`, which is idempotent);
  - compile's collision check also treats a name in `revoked/<kind>/` or
    `superseded/<kind>/` as taken, so a revoked name isn't reused;
  - `library/refs.status_of` reports `revoked`/`superseded` instead of
    `missing`.
- This deviates from the roadmap's layout (flat `revoked/` and
  `superseded/`); the operator is source-of-truth #1.

## Locked: how verification feeds approval (operator, 2026-11-29)

Four WP5b decisions, accepted as recommended:

1. **Verify results reach the records through the store, at the edge.**
   `lib approve` calls `artifact_store.record_verification` directly,
   because `ArtifactPort` has no verification method. A port method is
   flagged as a future upstream contract addition; nothing in the vendored
   contract is edited.
2. **`inconclusive` maps to `pending`.** The record shows verification
   was attempted, and approval still refuses. `passed` is written only for
   a `passed` verdict; `failed` for `failed`.
3. **A required check whose tool is missing stays `inconclusive`.** Bash
   keeps `shellcheck` required (COMPILER_PLAN S6 names a shellcheck gate
   for approval), so a Bash script can't pass on a machine without
   shellcheck.
4. **PowerShell's `pwsh-parse` becomes required**, and the PowerShell
   plan `complete=True`. PowerShell scripts pass on machines with pwsh
   7.4+ and are `inconclusive` (hence `pending`) elsewhere.
   `psscriptanalyzer` stays advisory. This is a deliberate exception to
   WP4's "a tool soloctl doesn't depend on is advisory" rule, made because
   approval now depends on the verdict. Not implemented yet: WP5b changes
   `soloctl/emitters/powershell.py` and updates the WP4 tests that pin the
   advisory state (`test_external_checks_are_advisory[powershell]`,
   `test_complete_only_with_a_required_in_process_check[powershell]`,
   `test_powershell_plan_checks_and_incomplete_note`,
   `test_powershell_basics`, and the WP5a rebuilt-plan guard).

## Locked: the operator's actor ID comes from `soloctl.toml` (operator, 2026-11-29)

Every record write needs a canonical `created_by` actor ID. It comes from
a new `soloctl.toml` key that the operator fills in:

```toml
operator_actor_id = "act_01JXXXXXXXXXXXXXXXXXXXXXXX"   # placeholder: use your real actor ID
```

- soloctl never generates, guesses or defaults it (AGENTS.md §1.2).
  Actor records are not this module's to create.
- The value must be an `act_` ID in the vendored contract's ID format
  (`^[a-z][a-z0-9]*_[0-9A-HJKMNP-TV-Z]{26}$` with prefix `act`). A bad value
  is a `ConfigError` at load time, naming the key and the expected form.
- The key is optional so the rest of soloctl keeps working without it.
  `lib approve` (and any other record-writing command) refuses with an
  actionable message when it's missing, before touching any record.
- Not implemented yet. WP5b adds it to `SoloctlConfig` and `_KNOWN_KEYS`
  in `soloctl/config.py` (unknown keys are already refused there), with
  tests for missing, malformed and valid values.

## Still open after this decision

1. **The manifest shape** (`STORAGE_PLANE.md` §6 and `LEDGER_SCHEMA.md` are
   missing). The manifest is now built from records. Blocks WP5c.
2. **Verification history** (per run vs latest only). Recommended:
   latest-only files, since `ucc.verification` records keep history.
3. **Events** for compile/verify/tag/collection: recommended to defer to
   the ledger phase (roadmap step 23).

---

# Work Package 5b — approval, manual verification, revocation (roadmap step 20)

Built on `docs/decision-approval-authority` at `bddd1e0` (PR #12, not yet
merged when this started), which holds the locked decisions above. Follows
them; none is revisited. Baseline 695 passed; now 831.

## What was added

- **`soloctl/approval.py`**, the edge, and **`soloctl lib`** in `cli.py`:
  - `lib approve <draft> [--supersedes <approved>]`: gates, then records,
    then projections. Exit `0` approved, `7` verification recorded as
    `failed`/`pending` and not approved, `1` refused.
  - `lib confirm <approved> [--note]`: manual verification,
    approved-unverified → approved-verified.
  - `lib revoke <approved> --reason`: revocation through the records.
  - `lib status <artifact>`: read-only view of the records, checked
    against the projection.
- **`operator_actor_id`** in `config.py` (`SoloctlConfig`, `_KNOWN_KEYS`):
  optional, `act_` + 26 Crockford base32 characters, `ConfigError` if
  malformed, never generated. `MissingOperatorActorError` (a `ConfigError`)
  when a record-writing command runs without it.
- **Errors** (`errors.py`): `ApprovalError` and its subclasses
  `UnsupportedApprovalKindError`, `VerifyWithPlaceholderError`,
  `VerificationNotCurrentError`, `VerificationNotPassedError` (records were
  written), `ApprovalStateError`, `ProjectionMismatchError`,
  `RecordRefusedError` (carries the `ucc_contracts` refusal code) and
  `RecordStateError`.
- **Layout**: `LibraryPaths.ARTIFACT_STATES` and `kind_dir()`.
  `required_directories()` creates `revoked/<kind>/` and
  `superseded/<kind>/`, so `init` lays them out and adds them to older
  libraries.
- **Collisions**: compile's `_free_name` treats a name in `approved/`,
  `revoked/` or `superseded/` `<kind>/` as taken.
- **Refs**: `status_of` reports `revoked`/`superseded` (or `stale`), via a
  new `locate_retired` that refuses the same name in both directories.
  `parse_artifact_arg` accepts paths under all four state directories.
- **PowerShell**: `pwsh-parse` is required and the plan `complete=True`;
  `psscriptanalyzer` stays advisory.
- **Additive helpers**: `artifact_store` gains read-only
  `verifications_for`, `approvals_for`, `revisions_of` and `read_content`
  (schema-validated, bound to their revision). `atomic_write_bytes/text`
  gain an optional `mode` applied before the rename. `verification.service`
  gains `candidate_for` (factored out of `plan_for`, which is unchanged in
  behavior).
- **Tests**: `tests/test_approval.py` (137). WP4 tests changed on purpose:
  - `test_external_checks_are_advisory` and
    `test_complete_only_with_a_required_in_process_check` no longer
    parametrize PowerShell: it now has a required external check and no
    in-process one, by the locked decision. They still cover SQL, prompt
    and runbook.
  - New `test_powershell_parse_is_the_one_required_external_check` pins
    the exception.
  - `test_powershell_plan_checks_and_incomplete_note` was renamed
    `…_required_note`; it asserts `complete=True` and the new note.
  - `test_powershell_basics` asserts `complete=True` and that `pwsh-parse`
    is the only required check.
  - The WP5a rebuilt-plan guard needed no change: it compares the rebuilt
    plan to what the emitter returns, and both moved together.
    `test_cli_verify_inconclusive_exits_6` still passes, because without
    pwsh a required check can't run.

## Decisions made where the docs were silent

- **The revision's content is the verified draft, byte for byte**,
  including its DRAFT `review:` line. The `ucc.verification` record is then
  about the exact bytes `soloctl verify` checked: approve refuses if the
  manifest entry's sha256 isn't the verified sha256. The approved file is
  that content with only the review line rewritten. It names the revision
  and the label, e.g. `APPROVED approved-unverified rev_… — …`, so the
  projection is deterministic from the records and can be rebuilt.
- **The revision's content path is the ref** (`scripts/<filename>`), which
  binds each revision to its ref. The artifact's title is the ref of its
  first approved revision. That isn't a binding, because a superseding
  revision has its own ref. A test caught the first version, which bound
  on the title and broke supersession. `source_kind` is `operator_input`.
  Media types: `.sh` `text/x-shellscript`, `.py` `text/x-python`, `.ps1`
  `text/x-powershell`, `.sql` `application/sql`.
- **The revision is created with an initial `pending` verification.**
  `create_script_revision` always writes one, and its default
  `not_required` would be a false state that `publish_revision` accepts.
  Then `record_verification` writes the mapped verdict.
- **A failed or inconclusive result is recorded, then refused (exit 7).**
  This follows the locked "inconclusive → pending", which says the record
  shows the attempt. Idempotency keys are derived from
  `(ref, sha256, supersede target)` and the revision ID, so a retry after a
  new passing `verify` reuses the same artifact and revision instead of
  minting new ones.
- **"Current" result** means the same `ref`, `compiled:` stamp and sha256,
  plus the same set of required checks and the same `complete` flag as the
  plan rebuilt now. So a result made before `pwsh-parse` became required
  is not current.
- **Manual verification is a second `ucc.verification` record**,
  `passed`, with `evidence.soloctl.scope = "manual"` (automatic results
  carry `"automatic"`). The labels are derived, never stored as states:
  - approved-unverified: latest approval `approved`, latest verification
    `passed` and automatic;
  - approved-verified: the same, but the latest verification is manual;
  - revoked: latest approval `revoked`;
  - superseded: revoked, and a later revision of the same `art_` has an
    `approved` approval.

  An active approval whose latest verification isn't `passed` is refused
  as `RecordStateError` rather than labeled. Revoke still works on it.
- **Revocation is a `revoked` `ucc.approval` through
  `ArtifactPort.approve_revision`**, a real contract state. `lib approve`
  never publishes, so `withdraw_publication` only runs when a live
  publication exists. Revocation needs a one-line `--reason`.
- **Supersession is `lib approve <new> --supersedes <old>`.** It creates a
  new revision under the old `art_`, approves it, revokes the old approval
  (reason `superseded by rev_…`), withdraws any live publication, and moves
  the old file to `superseded/<kind>/`.
- **Projections are checked on every read.** `confirm`, `revoke`, `status`
  and `--supersedes` rebuild the expected bytes from the hash-checked
  revision content and the review line, and refuse on any difference, a
  content path that isn't the ref, or (for `status`) a label the records
  don't support. A file in `approved/` is never the authority.
- **Occupied destinations are refused before any record is written.**
- **Permissions**: approved Bash/Python projections get execute wherever
  read is set (per `emitter.executable()`). SQL, PowerShell and every
  revoked/superseded projection have no execute bit. The mode is set on
  the temp file before the atomic rename (COMPILER_PLAN S6 "chmod +x").
- **The docs' placeholder actor ID** `act_01JXXXXXXXXXXXXXXXXXXXXXXX` is
  well-formed (X is Crockford base32), so it is refused by value: a copied
  example must never become `created_by`. The ID regex is repeated in
  `config.py` so config stays contract-free, and a test checks it agrees
  with `ucc_contracts.is_valid_id`.
- **`lib status`** was added (read-only, no actor needed), because
  approved-unverified vs approved-verified isn't visible from the folders.

## Things that don't map cleanly (flagged, not worked around)

1. `ucc.verification` has no automatic/manual distinction, and
   `ucc.approval` has only `approved|revoked`. "approved-verified" exists
   only through soloctl's `evidence.soloctl.scope` convention, which other
   readers of the records won't know about.
2. `artifact_store.create_script_revision` hard-codes `executable: true`
   in every manifest entry, so SQL and PowerShell revisions claim to be
   executable while their projections aren't. Fixing it is a store change.
3. `record_verification` bypasses the port, so verification records get no
   `ucc.event` and no idempotency (each approve attempt adds one). A port
   verification method remains a future upstream contract addition.
4. The port emits `ucc.event`s for create/approve/withdraw (existing port
   behavior), but there is no legacy `lib.approve` ledger line (COMPILER_PLAN
   S6): events are still open.
5. `manual_verification_required` in `soloctl.toml` is untouched. It may
   belong to the manifest's consumption rule (WP5c).

## What was verified, not just asserted

- Focused tests for every gate and refusal, and for each one that nothing
  was written (whole-library byte snapshots):
  - missing actor; prompts/runbooks, with and without an actor;
  - placeholder or missing `verify-with:`, including one only in the body;
  - no result; another sha256; another stamp; another plan;
  - unknown, already approved, revoked name, uninitialized library;
  - occupied revoked/superseded destinations.

  Also: verdict → state (`pending`/`failed`, never `passed`), revision
  reuse on retry, record contents and actor, port events, projection diff
  (exactly the review line), stamp, mode, tag/collection status across
  approve/revoke/supersede, confirm (records, idempotency, interrupted
  confirm), revoke (records, publication withdrawn and eligibility then
  refused, interrupted revoke replays), supersession, projection integrity
  (edited, copied, relabeled, unknown revision), a misfiled record,
  content-hash binding, the CLI exit codes, the import boundary (AST),
  port-only mutations except `record_verification` (AST), and contract-free
  core modules (subprocess import check).
- **Mutation-checked: 43/43 caught**, plus a no-op control that passes.
  Each one was applied to a scratch copy and the full suite run; the
  failing test named was the one meant to catch it. The mutations:
  - the verify-with gate;
  - inconclusive recorded as passed; approving despite a non-passed state;
    the verdict ignored;
  - sha256, stamp and plan checks;
  - the kind refusal; the actor refusal;
  - the projection byte compare; the ref binding; another line rewritten;
  - the draft kept; the destination pre-check;
  - the executable flag; revoked keeping +x;
  - publication withdrawal; revoke recording `approved`;
  - the manual scope; double confirm; any passed counting as manual;
  - supersession detection; supersede leaving the old approved; supersede
    minting a new artifact;
  - the evidence sha256 form; the content-hash binding;
  - the status mismatch check; the odd-verification refusal; re-approving
    a retired name;
  - non-deterministic revision and revoke keys;
  - compile ignoring revoked/ or superseded/;
  - `status_of`, the `locate_retired` ambiguity, retired paths in
    `parse_artifact_arg`, init's kind dirs;
  - the actor regex; the placeholder;
  - pwsh-parse advisory again, or its plan incomplete;
  - atomic `mode` ignored; the store's record binding.

  The first harness run reported 43/43 falsely: the scratch copy lacked
  `third_party/`, so collection failed for every mutation. The deliberate
  no-op mutation exposed it. The harness was fixed and given a control,
  and every result above comes from the fixed run.
- **End to end with the real CLI** in a scratch library: init → compile
  polyglot → refusals (no actor, prompt, placeholder, no result) → Python
  approved (executable, projection names the revision) → Bash inconclusive
  (exit 7, `pending`) → verified with a fake shellcheck → approved, reusing
  the revision → confirm (twice: second is a no-op) → revoke → tags.
- The full suite was run in an independent fresh clone of the pushed
  branch.
- **Not verified**: real `shellcheck` and `pwsh` (still not installed).
  PowerShell's required `pwsh-parse` is exercised only with a fake `pwsh`,
  so whether real pwsh 7.4+ accepts `-CommandWithArgs` as written is still
  open (WP4/WP5a).

## Known limitations

- **Crash windows** (single-operator, no transaction across files):
  - Records written but no projection: re-running `approve` or `revoke`
    replays the port mutations via their keys and finishes. `confirm`
    reprojects without a second record.
  - Projection written but the draft not yet removed: `locate` then refuses
    the ref as ambiguous. Check that the approved file matches (`lib status`
    after removing the draft), then delete the draft by hand.
  - A supersession interrupted after the new approval: the old file stays
    in `approved/` while the records say superseded. `lib status` reports
    the mismatch, and no command moves it yet.
- There is no `lib rebuild`/`reproject` that regenerates the folders from
  the records.
- If the draft's bytes change between a refused attempt and a later one,
  the earlier revision (and, without `--supersedes`, its `art_`) stays as an
  orphan `pending`/`failed` record.
- Scripts only; prompts and runbooks wait for the contract.
- No `--all`/batch approval.

## Next steps

1. WP5c manifest/index, once the manifest shape (`STORAGE_PLANE.md` §6) is
   decided. Decide there whether `lib approve` publishes
   (`publish_revision`), and what `manual_verification_required` gates.
2. A `lib reproject` that rebuilds approved/, revoked/ and superseded/ from
   the records. It also covers the interrupted-supersession window.
3. Upstream questions: a port method for verification records; a
   manual-verification state or field; per-entry `executable` in
   `create_script_revision`.
4. Confirm `pwsh -CommandWithArgs` and shellcheck's behavior on a machine
   that has them.
5. Events: compile/verify/tag/collection and `lib.*` ledger lines, at the
   ledger phase (roadmap step 23).

---

# Locked decision: a soloctl-local manifest format (operator, 2026-11-29)

This closes the manifest-shape decision that blocked WP5c.
`STORAGE_PLANE.md` §6 isn't available, so the operator chose a
soloctl-local format built from the records: **`soloctl.manifest/1`**,
specified in `docs/soloctl-manifest-v1.md`. WP5c implements it.

- It lists every currently approved script: approved-unverified and
  approved-verified. Revoked and superseded artifacts, drafts, prompts and
  runbooks are not listed.
- **Runnable languages are Bash, Python and PowerShell** (operator,
  2026-11-29). SQL is listed but never runnable, because it needs a
  database client, not an interpreter. Each runnable entry carries a fixed
  `launcher` argv with the `{artifact}` token, so consumers don't depend on
  execute bits or shebangs.
- `runnable` also requires approved-verified (unless
  `manual_verification_required = false`), a live `execution`
  publication, and an on-disk file matching the `file_sha256` recomputed
  from the records. Every failing condition is reported in
  `not_runnable_reasons`.
- Three hashes are kept apart: the revision's `content_hash` (of its
  content manifest), `entry_sha256` (the verified draft bytes) and
  `file_sha256` (the projection, whose `review:` line differs).
- No generation timestamp, so two builds of the same state are
  byte-identical. `manifest check` detects drift.
- The build only reads records. WP5c adds publication to the lifecycle:
  `lib confirm` publishes to `execution` for runnable languages, or
  `lib approve` does when `manual_verification_required = false`. This
  keeps `runnable` in agreement with the port's
  `verify_execution_eligibility`. It also settles WP5b's open question of
  whether approval publishes.
- This answers WP5b's open question about `manual_verification_required`:
  it gates `runnable` (and when publication happens), not approval.

Still open after this: verification history (recommended: latest-only
files) and ledger events (recommended: defer to roadmap step 23). The
search index (`index.json`) gets its own format in WP5c.

---

# Work Package 5c — manifest, publication, search index, end to end (roadmap steps 21, 22, 24)

Built on `docs/manifest-v1` at `90394fe` (PR #14, not merged when this
started), which holds `docs/soloctl-manifest-v1.md`. Implements that spec
as written and doesn't revisit its decisions. Baseline 831 passed; now 890.

## What was added

- **Manifest** (step 21): `soloctl manifest build | check` and
  `library/manifest.json` in `soloctl.manifest/1`, exactly per
  `docs/soloctl-manifest-v1.md`.
  - `soloctl/library/manifest.py`: pure, contract-free assembly and
    serialization. It holds the runnable rule, launchers, languages,
    ordering and stamp filtering.
  - `soloctl/approval.py` gains `approved_revisions()`, the read-only record
    view the manifest is built from. It reuses WP5b's label derivation and
    projection rendering and needs no actor ID.
  - `soloctl/catalog.py` (new edge, imports neither the port nor the store)
    gathers inputs, writes atomically, checks, and provides
    `rebuild_after_change`.
- **Publication in the lifecycle** (operator-confirmed):
  - `lib confirm` publishes Bash, Python and PowerShell to `execution`
    through `ArtifactPort.publish_revision`.
  - With `manual_verification_required = false`, `lib approve` publishes
    instead.
  - SQL is never published. Revoke and supersede withdraw, as before.
  - `lib approve|confirm|revoke` rebuild the manifest after a successful
    change.
- **Search index** (step 22): `soloctl reindex [--check]` and
  `library/index.json` in `soloctl.index/1`, specified in the new
  `docs/soloctl-index-v1.md`. `soloctl/library/index.py` is the pure
  assembly.
- **Headers**: `soloctl/library/headers.py` reads `compiled:`,
  `description:` and `risk-flags:` from a script comment header or `.md`
  front matter. It's contract-free.
- **Small additive pieces**:
  - `LibraryPaths.manifest_file` and `index_file`;
  - `tags.tag_registry()`;
  - `CatalogError`;
  - outcome fields `publication_id` and `manifest` (a `ManifestRebuild`);
  - CLI exit codes `8` (change done, manifest not rebuilt) and `9`
    (`check` drift).
- **Tests**:
  - `tests/test_manifest.py` (54): pure rule and assembly, the lifecycle,
    publication, eligibility agreement, refusals, check, rebuild-after-change,
    index, CLI and boundaries.
  - `tests/test_end_to_end.py` (1): the MVP definition of done through the
    real CLI.
  - One WP5b test changed on purpose:
    `test_edge_mutates_records_through_the_port_except_verification` now
    expects `("port", "publish_revision")`.

## Decisions made where the docs were silent

1. **Layering.**
   - Records are read only in `approval.approved_revisions` (the existing
     edge). Assembly is pure. `catalog.py` does the I/O.
   - `approval.py` calls `catalog.rebuild_after_change` through a deferred
     import, because `catalog` imports `approval`. This is the one import
     cycle, and it's commented.
2. **What "a projection the records can't explain" means.**
   - Entries come from the records. Any non-dot file in `approved/<kind>/`
     whose ref isn't a currently approved revision refuses the build. So
     does a revoked revision whose file is still in `approved/` (an
     interrupted revoke). Re-running `lib revoke` finishes it.
   - The build also refuses on two approved revisions for one ref, and on
     an approved revision that isn't a single `scripts/<file>`.
   - A listed entry whose file is missing or differs is a
     `projection-mismatch`: listed with `runnable: false`, not refused.
3. **A failed rebuild after a `lib` change removes the stale manifest.**
   - The change stands (its records are written). A stale file could still
     list a just-revoked script as runnable, so it's deleted (no manifest
     means nothing runs), and the CLI warns and exits `8`.
   - A direct `manifest build` that refuses writes nothing, as the spec
     says.
4. **`description` now reaches the `ucc.artifact` record.**
   - The spec takes `description` from the record, but WP5b never set one.
     `lib approve` now passes the draft's header description when it
     creates the artifact. A placeholder or absent description means none,
     so the manifest shows `null`.
   - Supersession doesn't update the artifact record, so it keeps its first
     description.
   - Artifacts approved before WP5c have none (`null`).
5. **Fields read from the revision content.** `risk_flags`, and the
   `compiled:` stamp that tags and collections are matched against, come
   from the revision content, not the projection file. They're
   byte-identical except for the `review:` line, so a mismatched projection
   can't change them.
6. **`verification.scope`** is the recorded `evidence.soloctl.scope`, or
   `null` if absent. It's never derived from the label.
7. **Top-level collection `members`** list only refs that are listed *and*
   whose member stamp matches, the same rule as the per-entry
   `collections`.
8. **Publication idempotency.**
   - One key per revision (`soloctl:lib-publish:<rev>`), shared by approve
     and confirm, so there's only ever one record.
   - `confirm` publishes even when the records were already verified, which
     finishes an interrupted confirm.
   - The rebuild runs after every successful approve, confirm or revoke,
     including a no-op confirm.
9. **`manifest check`** treats a missing file as drift (exit `9`). A build
   rewrites the file only when its bytes change, and always atomically.
10. **Index choices** (marked in `docs/soloctl-index-v1.md`):
    - only `soloctl reindex` writes it, because compile/tag/collection must
      stay contract-free while approved states come from the records;
    - entries have no `path`;
    - revoked and superseded artifacts aren't listed;
    - `.md` is language `markdown`;
    - a placeholder description is `null`;
    - a stray or stamp-less file in `drafts/` refuses the build.

## Things that don't map cleanly (flagged, not worked around)

1. **`runnable` vs `verify_execution_eligibility`.**
   - They agree for every entry across the normal lifecycle under both
     policies (tested: approve, confirm and revoke over all four script
     languages).
   - `runnable ⇒ eligible` always holds. Two cases differ by design:
     - A projection mismatch: the port doesn't see files, so it's eligible
       but not runnable (tested).
     - A policy flip after approval. If the script was approved with
       `manual_verification_required = false` (published, unverified) and
       the setting is now `true`, the manifest says
       `manual-verification-required` while the port still says eligible.
       The reverse flip leaves approved-unverified scripts `not-published`
       until `lib confirm`.
   - There's no `lib publish`/`unpublish` for flips.
2. **Launchers come from the file extension.** The standards reference
   says the entrypoint and interpreter come from the execution request,
   never from a filename. The manifest's extension-derived `launcher` is
   the operator-locked hint for soloctl's own consumer. It isn't
   revisited, but a UCC consumer should take this tension into account.
3. **`executable: true` is still hard-coded** in every content-manifest
   entry (WP5b flag 2). SQL passes the port's entrypoint check, and is
   ineligible only because it's never published.
4. **Publication events.** `publish_revision` emits a `ucc.event` (existing
   port behavior). There's still no legacy ledger line (step 23).
5. The roadmap and standards reference weren't changed. These are
   soloctl-local formats: no `ucc-contracts` schema or gate state changed.

## What was verified, not just asserted

- **Focused tests** for:
  - every runnable condition, alone and together, and the reason ordering;
  - the launcher table;
  - stale tag and collection filtering;
  - deterministic serialization;
  - header stamps agreeing with `refs.read_compiled_stamp` for every draft;
  - each lifecycle step and its publication records, including a confirm
    interrupted before publishing;
  - SQL never published;
  - both policies;
  - revoke and supersede;
  - every refusal, each one checked to write nothing;
  - projection mismatches being listed;
  - a publication withdrawn behind soloctl's back;
  - `check` drift;
  - the failed-rebuild path (the stale file is removed and the CLI exits 8);
  - atomic writes (spied);
  - builds writing no record or event;
  - the index (states, stale tags, strays, ambiguity, determinism);
  - the CLI exit codes;
  - the contract-free import check (subprocess).
- **`runnable` vs the port.** For every listed entry, after every step of
  approve, confirm and revoke over Bash, Python, SQL and PowerShell, under
  both policies, `runnable == verify_execution_eligibility(...).eligible`.
  For a projection mismatch, `runnable ⇒ eligible`.
- **End to end** (`tests/test_end_to_end.py`), through the real CLI:
  - import a two-conversation ChatGPT export, then `--list` and select one;
  - compile, tag, collect, verify, then approve three scripts;
  - confirm the Python one, then `manifest check`;
  - the consumer step: check `file_sha256`, substitute the absolute path
    into `launcher`, and actually run it (python3 is this interpreter on an
    isolated PATH), with the port saying eligible;
  - revoke, after which the entry is gone and the port says ineligible;
  - `reindex`, then delete both files: `check` exits 9, and the rebuild is
    byte-identical.
- **Mutation-checked: 44/44 caught, and a no-op control passes** (890
  passed). Each mutation was applied to a scratch copy, and the full suite
  ran with that copy first on `PYTHONPATH` (the harness checks the copy's
  `soloctl` is the one imported).
  - The first run's control **failed**:
    `test_vendor_export.py::test_tracked_vendor_export_set_is_exact` runs
    `git ls-files`, and the copies had no git repo. Four "caught" results
    were caught only by that test.
  - With each copy given its own throwaway repo, the control passed and 3
    mutations survived:
    - a withdrawn publication counted as live;
    - stamp-less drafts indexed (masked by the pure module's backup check);
    - the index keeping stale tags.
  - Tests were added for each, and the full set was re-run: 44/44.
  - The mutations cover:
    - all four runnable conditions, policy ignored, unsorted reasons, the
      PowerShell launcher, SQL counted as runnable;
    - stale tags, unfiltered or unsorted collections, the serialization
      format;
    - confirm not publishing, approve publishing wrongly or never, SQL
      published, a non-deterministic publish key;
    - rebuild skipped after approve or revoke, description not recorded;
    - unexplained approved files accepted, dotfiles not skipped, revoked
      revisions listed, an assumed disk hash, a non-scripts revision
      accepted, an untyped schema failure;
    - the stale manifest kept, always rewriting, `check` writing, a
      non-atomic write;
    - index stamp, ambiguity, dotfile and state checks;
    - four header-parsing rules;
    - the three CLI exit paths.
- The full suite ran in an independent fresh clone of the pushed branch
  (see the PR).
- **Not verified:** real `shellcheck` and `pwsh` (faked, as in WP5b).

## Known limitations

- **Policy flips** (above). There's no command to publish or withdraw
  without approve, confirm or revoke.
- **The index can be stale** until `soloctl reindex`. `reindex --check`
  tells you. There's no `soloctl search` command yet.
- **Crash windows.** A crash after a record but before the rebuild leaves
  the manifest stale until the command is re-run. Re-running replays the
  record writes through their keys, then rebuilds. `soloctl manifest
  check` detects it.
- **Build cost.** Each build re-reads every revision and redoes the
  superseded detection, which is O(revisions²) in the worst case. That's
  fine for one operator.
- **Consumers.** A consumer must re-check `file_sha256` immediately before
  running (spec). The manifest is a snapshot.
- **Still open:** verification history (recommended latest-only) and events
  (deferred to step 23).

## Next steps

1. Roadmap step 23 (ledger): `lib.*`, compile, verify, tag and collection
   events, and a manifest-rebuilt line if wanted.
2. A `soloctl search` (or `lib search`) over `index.json`
   (COMPILER_PLAN §4 `lib list|show|search`).
3. A `lib reproject` (WP5b next step 2), and possibly
   `lib publish`/`unpublish` for the policy-flip case.
4. Upstream questions, unchanged from WP5b: a port method for verification
   records, a manual-verification field, and per-entry `executable`.
5. Confirm real `shellcheck` and `pwsh` behavior on a machine that has them.

---

# `lib reproject` — rebuild the projection folders from the records (WP5b next step 2)

Built on `claude/artifact-compiler-wp5c-manifest` at `a5aee81` (PR #15, not
merged when this started), because it reuses WP5c's record view and
rebuilds the manifest. Baseline 890 passed; now 918.

## What was added

- **`soloctl lib reproject [--dry-run]`** (`approval.reproject_library`).
  Every revision with an approval has exactly one projection:
  - the folder its label implies (`approved/`, `revoked/<kind>/` or
    `superseded/<kind>/`);
  - its content with that label's review line;
  - the mode `lib approve` gives it (execute for approved Bash/Python, none
    for anything retired).

  Reproject writes missing projections, rewrites stale review lines, fixes
  modes, and removes stale copies elsewhere. Then it rebuilds the manifest.
  Exit codes: `0` done, `8` done but the manifest couldn't be rebuilt, `1`
  refused.
- **The windows it closes**, each tested by interrupting the real command
  part-way:
  - approve before the projection was written;
  - approve after the projection but before the draft was removed;
  - confirm before the review line was rewritten;
  - revoke before the withdrawal and the move;
  - supersession before the withdrawal, and between its two moves (WP5b's
    "no command moves it yet" window);
  - a deleted projection;
  - wrong modes.
- **Refactor (no behavior change):** WP5c's `approved_revisions` and
  reproject share `_revisions()` and `_revision_ref()`.
- `lib status`'s mismatch message now also suggests `soloctl lib reproject`.
- **Tests:** `tests/test_reproject.py` (28).

## Decisions made where the docs were silent

1. **It only replaces what it can prove is soloctl's.** A file may be
   replaced or removed only when it's a copy of the same revision:
   - a projection whose review line names that revision and equals its
     content under the label the line claims; or
   - in `drafts/`, the verified draft bytes, which are the revision content.

   Anything else refuses the whole run before any write, and the message
   says to move the file away by hand. That covers:
   - a hand edit;
   - a copy naming another revision;
   - a draft that differs from the revision;
   - a symlink or non-file;
   - a file in `approved/`, `revoked/` or `superseded/` that the records
     don't explain;
   - two approvals for one ref.

   There's no `--force`: the records are the authority, but an operator's
   file is never destroyed silently.
2. **Revisions it skips and refuses.**
   - Revisions without any approval (from a refused `approve`) have no
     projection and are skipped. Their draft stays a draft.
   - A revision with an approval whose content isn't one `scripts/<file>`
     refuses the run, even when it's revoked. This is stricter than the
     manifest, which only refuses approved ones. Fail closed: soloctl can't
     tell where such a file would go.
3. **One record write: an owed withdrawal.** An interrupted revoke or
   supersession can leave a retired revision with a live `execution`
   publication. The port already refuses execution (no active approval),
   but once reproject moved the file, `lib revoke` would no longer accept
   the artifact, and the publication would be stranded.
   - So reproject finishes the withdrawal through
     `ArtifactPort.withdraw_publication` (via `_withdraw`), with the same
     key the interrupted command used. The reason comes from the records:
     the revocation's own `reason`, or `superseded by <rev>`.
   - This needs `operator_actor_id`. It's checked before any write, and a
     dry run needs none.
   - Nothing else writes records.
4. **Mode with nothing to inherit.**
   - When no file is left (the projection was deleted and the draft is
     gone), the base mode is `0o600`, what compile's atomic write gives a
     draft. Approved Bash/Python get `0o700`, the same as `lib approve`.
   - Otherwise the first existing copy's bits are the base, as `_move`
     does.
5. **Order.** Withdrawals, then writes (atomic; `exist_ok=False` for new
   files), then mode fixes, then removals. A crash in between leaves
   duplicates that are all provable copies, and the next run removes them.
   The manifest is rebuilt on every real run, even with no changes.

## What was verified, not just asserted

- **Focused tests:** each crash window above via the real commands, the
  consistent-library no-op, idempotency, every refusal (each checked to
  leave the whole library byte- and mode-identical), the actor requirement
  only for withdrawals, a dry run identical to the real run and writing
  nothing, no record writes besides a withdrawal, the manifest rebuilt and
  clean, and the CLI (dry run, `0`, `1`, `8`).
- **Mutation-checked: 25/25 caught, and a no-op control passes** (918
  passed), with the WP5c harness (scratch copies with their own git repo).
  - The first run had one survivor: dropping the revision-ID check in the
    copy test. The test used another revision's content, so the byte check
    alone refused it. The test now uses this revision's bytes with a review
    line naming another revision, and the re-run caught 25/25.
  - The mutations cover:
    - the copy rules: any draft, revision ID, bytes;
    - never-approved revisions projected; a duplicate ref accepted;
    - the execute bit, label to folder;
    - withdrawals: skipped, not for supersession, and both reasons;
    - the actor; a dry run that writes;
    - unexplained files; non-copies replaced;
    - removals, mode fixes, a rewrite over an existing file, the write
      mode;
    - symlinks; the manifest rebuild; the default mode; the mode check;
    - CLI exit `8` and `--dry-run`.
- The full suite ran in an independent fresh clone of the pushed branch.

## Known limitations

- **No `--force`.** A hand-edited projection has to be moved away by hand
  before reproject will run.
- **No lock across the scan and the writes.** It's single-operator, like
  the other `lib` commands.
- **Owed record writes.** It doesn't re-record a verification or approval
  an interrupted command still owed (for example approve crashing between
  the verification and the approval). Those revisions have no approval, so
  reproject leaves them alone. Re-running `lib approve` finishes them, as
  in WP5b.
- **The index isn't rebuilt** (explicit-only, as in WP5c). Run
  `soloctl reindex`.

---

# Locked decision: the ledger (roadmap step 23) (operator, 2026-11-30)

The operator approved the ledger design, specified in
`docs/soloctl-ledger-v1.md`. It closes the last open roadmap decision, and
two older ones with it: WP4's compile-event decision and WP5a's
verification-history question. Not implemented yet.

- **A1, the legacy envelope:** adopt `LEDGER_SCHEMA.md` v1, rebuilt from
  its reference writer (the prototype `Ledger` in `soloctl-0.1.0.tar.gz`,
  shared with nodepanel), in `library/ledger/YYYY-MM.jsonl`. The frozen
  `events.jsonl` `transcript.import` line keeps being written
  byte-for-byte. One deliberate difference from the prototype: write
  failures raise instead of being swallowed.
- **B, actor (breaking):** every event-writing command requires
  `operator_actor_id`; dry runs and read-only commands don't.
  `build_event`'s fallback that makes up an `act_` is removed.
- **C, subjects:** real records where they exist; for draft-level commands,
  operation placeholders (`artifact_compile_operation`, …), extending the
  transcript-import precedent.
- **D, granularity:** one legacy line plus one `ucc.event` per command run
  that changes something or is refused. Port mutations keep their own
  events and gain the legacy line, which **fixes an existing dual-write
  gap**: approve, confirm, revoke and publish wrote `ucc.event`s with no
  legacy counterpart.
- **E, refusals:** a real compile secret refusal is audited (label and
  location only); gate refusals are `denied`; dry runs and no-ops write
  nothing.
- **F, failure:** entries are written after the change; a failed append
  exits 10 ("change made, audit incomplete").
- **G, producer instance:** one `instance_id` per library, created by
  `init` and stored in `library/instance.json`, instead of a new one per
  event.
- **Settled with it:** verification history is latest-only, because the
  ledger records every run.

Pre-existing problems this fixes, found while designing it:
1. The port's mutation events had no legacy line, so dual-write was broken.
2. `transcript.import_*` `ucc.event`s used a made-up actor ID, and every
   event got a made-up producer instance (AGENTS.md §1.2).

---

# Roadmap step 23: the ledger (implemented, 2026-11-30)

Implements `docs/soloctl-ledger-v1.md` exactly, on `docs/ledger-v1` at
`ea05044` (PR #17, not merged when this started; it holds the spec).
Baseline 918 passed; now 1025.

## What was added

- **`soloctl/ledger_v1.py`**: the v1 writer, rebuilt from the reference
  writer in `soloctl-0.1.0.tar.gz` (read from the archive; the bundle isn't
  committed). Same envelope, field order, bare Crockford ULID, local `ts`
  with offset and milliseconds, monthly rotation by the entry's own `ts`,
  one `write()` on an `O_APPEND` descriptor then `fsync`, directory `0750`
  and files `0640` (chmod/fchmod on creation, so the umask can't loosen or
  tighten them), `params`/`links`/`note` scrubbed with the library's
  patterns, the 4 KB `params` cap and the 8 KB `ledger.error` fallback.
  Contract-free. Differences from the prototype, all deliberate:
  - it **raises** (`LedgerWriteError`) instead of swallowing (spec §1, §6);
  - an invalid `status` (or empty actor/action/target) raises `LedgerError`
    instead of being rewritten to `error` (a strict writer: it's an edge
    bug, not an outcome);
  - `artifacts` are scrubbed too (they're paths, but cheap insurance);
  - a short `write()` raises;
  - the ULID generator is lock-protected.
- **`soloctl/library/instance.py`** and `init`: `library/instance.json`
  (`soloctl.instance/1`) created once by `init_library`, never regenerated;
  a corrupt file is refused, never replaced. Older libraries gain it on
  `init`. The ID is `act_` + `ledger_v1.new_ulid()` (contract-free, because
  `library/repository.py` must stay contract-free; a test checks it is the
  `ucc_contracts` `act_` form).
- **`soloctl/ucc_events.py`**: `actor_id`, `instance_id` and `subject` are
  required. The made-up `act_` fallback and the fresh instance ID per event
  are gone; a missing actor raises `MissingOperatorActorError`, a missing
  instance `MissingInstanceError`. `build_event` and `append_event` are
  split so the edge can build/validate first and link the `event_id`.
- **`soloctl/artifact_port.py`**: a mutation loads the instance ID **before**
  touching anything (refusal `validation_error` without one) and reports
  each event it emits to an injected `on_event` callback.
- **`soloctl/audit.py`** (edge): `open_auditor` (actor + instance, before
  any work), `Auditor.record` (build/validate the event → append the v1
  line → append the event; a failed append is collected, the others still
  written), `raise_if_incomplete` (exit 10), `record_unexpected` (`error`).
- **`soloctl/services.py`** (edge): audited `perform_*` wrappers for
  compile, verify, tag add/remove, collection create/add/remove, lib
  approve/confirm/revoke/reproject, manifest build and reindex.
  `cli.perform_import` audits import itself (it already was the service).
  The CLI calls the wrappers; the core functions stay unaudited.
- **`approval.py`**: approve/confirm/revoke/reproject take `on_event`, passed
  to the port. `check_revoke_reason` was extracted so the wrapper can refuse
  a bad `--reason` before the actor check, as before.
- **`idempotent_import.py`**: `requested_by` is now `operator_actor_id`
  (it was a fresh made-up `act_`, the same AGENTS.md §1.2 problem the spec
  fixed for events). An import whose only failure is a missing audit trace
  still completes the idempotency record, so a retry replays.
- **CLI**: exit 10 (`EXIT_AUDIT_INCOMPLETE`) renders the outcome (or the
  refusal), then `AUDIT INCOMPLETE: … missing <trace>`. A real secret
  refusal now says "Nothing was written except the audit of this refusal".
  `VERIFY_EXIT`, `EXIT_MANIFEST_NOT_REBUILT` and `EXIT_DRIFT` moved to
  `services` and are re-exported from `cli` unchanged.

## Decisions made where the spec was silent

1. **Which refusals are audited.** §3 says refusals are audited; §4 says
   refusals "before any input is read (bad arguments, an uninitialized
   library, a missing actor)" write nothing, and names two `denied` cases.
   Implemented: audited refusals are the **secret refusals** (import,
   compile) and **approval-gate refusals**: any `ApprovalError` from `lib
   approve|confirm|revoke|reproject`, except `UnsupportedApprovalKindError`
   (approving a prompt is an argument check) and the bad-`--reason` check.
   Everything else (unknown artifact, bad tag/collection name, collection
   conflict, corrupt registry, catalog errors, verify refusals) writes
   nothing, like bad arguments. *For the operator:* extending `denied` to
   confirm/revoke/reproject goes a little beyond §4's table (which only
   names approve); it follows §3's "or is refused".
2. **Gate refusals have no `ucc.event`.** The catalog gives approve/
   confirm/revoke "none extra", so a gate refusal before any record write
   (e.g. verify-with still a placeholder) has the legacy line only. A
   refusal after port writes (exit 7) links the port's `revision_created`
   event. `reproject`'s refusal also has no event: its only type,
   `artifact.projections_rebuilt`, would claim a rebuild. *For the operator:*
   if every refusal must have a `ucc.event`, that needs new event types
   (e.g. `artifact.approval_refused`), which is a spec change.
3. **Linking the port's events.** A port command has several events and no
   command event, so its line carries `links.event_ids` (in order) instead
   of a single `event_id`; `event_id` stays "the command's own event".
   Reproject has both. Record IDs: `revision_id`, `approval_id`,
   `verification_id`, `publication_id`, plus `superseded_revision_id`,
   `revocation_id`, `withdrawn_publication_id(s)` where they apply. Port
   commands have no `operation_id` link: the port mints one per mutation,
   and passing one in would change its idempotency fingerprint.
4. **No-ops.** confirm: nothing recorded, re-projected or emitted, and the
   manifest rebuilt fine. reproject: no steps and the manifest rebuilt fine.
   builds: `BuildResult.changed` false. compile: no draft written. verify is
   never a no-op (it rewrites the result file every run).
5. **Targets.** A refused import has no saved transcript, so its target is
   `library` (the source path is in `params.source`, scrubbed). A compile
   of a transcript outside the library uses its path as given
   (`transcript:/abs/…`), matching compile's own source label.
6. **`error`.** A non-`SoloctlError` exception from a wrapped command gets
   an `error` line (no `ucc.event`: the catalog has no type for it) and
   propagates unchanged; if that line can't be written either, a note is
   added to the exception. For lib commands, a `SoloctlError` that isn't a
   gate refusal also gets `error` when the port already emitted events (a
   change began).
7. **Instance check order.** The actor is checked first, then the instance,
   both before any work. A missing `instance.json` reads as "run `soloctl
   init`", the same message as an uninitialized library.
8. **`duration_s`** is recorded for every line (optional in the envelope).

## Tests changed deliberately (they ran without an actor or instance)

- `tests/conftest.py` (new): `TEST_ACTOR` and an `operator_toml` fixture
  that writes a `soloctl.toml` with the actor into the test's tmp dir.
- `test_compile.py` (4 CLI tests), `test_tags_collections.py` (2),
  `test_verification.py` (3): now use `operator_toml`, because those CLI
  commands write events and need the actor. Assertions unchanged.
- `test_markdown_importer.py`, `test_ucc_events.py`,
  `test_idempotent_import.py`: their `_config` helper sets
  `operator_actor_id`; real imports need it. Assertions unchanged.
- `test_dry_run_no_write.py::test_secret_real_run_still_logs_refusal`: the
  config has the actor, and it now also checks the v1 `denied` line and
  that the secret isn't in it. The dry-run test is unchanged and passes.
- `test_artifact_port.py`: `_port` creates `instance.json` the way `init`
  does (the port refuses mutations without it); two tests added (refusal
  without an instance writes nothing; events carry the instance and reach
  `on_event`).
- `test_end_to_end.py`: one step appended checking the whole run's audit
  trail (one line per changing command, every `ucc.event` linked from a
  line, one instance, the real actor).
- The existing dry-run/no-event invariant tests all pass unmodified.

## What was verified, not just asserted

- **`tests/test_ledger.py`** (101 tests): the writer's envelope and
  field order, formats, one write then fsync on an `O_APPEND` fd (spied),
  modes under a `077` umask, rotation, refusing bad entries, every write
  failure raising, scrubbing (built-in and library patterns), the caps and
  fallback, ULID form/order; instance creation/idempotence/corruption/older
  libraries; the actor requirement for all 15 audited command forms (exit
  1, library byte-identical) and no actor needed for 10 dry-run/read forms
  (library byte-identical); no module calls `new_id("act")`; one focused
  test per catalog action (action, target, status, exit, params, links,
  the paired event, its placeholder subject, real actor, instance) including
  denied/partial/fail/7/8 paths and every no-op; exit 10 for a missing v1
  line, a missing `ucc.event`, a missing `events.jsonl` line, an audited
  refusal, a port command and an idempotent import (which then replays);
  the `error` status; argument refusals writing nothing; the edge boundary.
- **Mutation-checked: 55/55 caught, and the no-op control passes (the first run caught 54/55; the survivor, the manifest build's `runnable` param, got an assertion)**, run on a scratch copy against the focused
  ledger, end-to-end, port, dry-run, ucc_events, idempotent-import and
  init tests. The mutations cover the writer (caps, fsync, modes,
  O_APPEND, each scrub, status check, rotation, short write, fallback, ts
  precision), the auditor (exit omission, event link, operation link,
  subject kind, swallowed failures, exit-10 raise, actor prefix, actor
  check), the instance in events and the port, `on_event`, every no-op
  guard, the status map, exit 7, which refusals are audited, `event_ids`,
  dry-run reproject, the `error` line, argument refusals, exit 10's code,
  import's three traces and dry-run exemption, `requested_by`, the
  idempotent audit-gap path, and instance creation/validation.
- The full suite ran in an independent fresh clone of the pushed branch.

## Known limitations

- **A port event that can't be appended** (e.g. `library/events` broken)
  still raises out of the port as before: the record is written, the
  idempotency entry stays in flight (retry refuses `outcome_unknown`), and
  the wrapper writes an `error` line. It isn't mapped to exit 10, because
  the port is the contract implementation and must not swallow.
- **`record_verification` has no port event** (WP5b gap, unchanged), so a
  confirm that only recorded a manual verification is linked by
  `verification_id` alone.
- **Breaking for existing libraries:** run `soloctl init` once (adds
  `instance.json`) and add `operator_actor_id` to `soloctl.toml`.
- Not in v1 (spec §8): a ledger reader/query CLI, a SQLite index,
  `ledger.error` repair, moving old `events.jsonl` history.

---

# `lib list | search | show` — browsing (COMPILER_PLAN §4, 2026-11-30)

The operator chose this as the next step after the ledger, while the
real-export test and the real-tool check wait on an export path and on
installing shellcheck and pwsh. Spec: `docs/soloctl-browse.md`. Baseline
1025 passed; now 1077: the 50 in `tests/test_browse.py` plus 2 cases the
existing `test_only_the_edge_imports_the_port_and_store` picks up for the
new modules (both pass: neither imports the port or store directly).
The first commit message on this branch says 1077 -> 1127; that was a
miscount (the 1077 already included the new file).

## What was added

- **`soloctl/library/query.py`** (pure, contract-free): `Filters`,
  `check_filters`, `check_terms`, `matches`, `select` over
  `soloctl.index/1` entries.
- **`soloctl/browse.py`** (edge): `list_artifacts`, `search_artifacts`,
  `show_artifact`. Reads only, through `catalog.render_index`,
  `catalog.render_manifest` and `approval.artifact_status`.
- **`library/headers.header_items`**: every header field as display text,
  for `show`.
- **`InvalidFilterError`** (a `LibraryError`, exit 1).
- **CLI**: `soloctl lib list|search|show`, each with `--json`.
- **`tests/test_browse.py`** (50 tests).

## Decisions made where the docs were silent

- **Built in memory, not read from `index.json`.** A stale file would
  answer for a library that has changed (e.g. list a revoked script as
  approved). The index spec already warns against a half-fresh index.
  Libraries are local and small, so a build per call is cheap.
- **Scope = the index's scope** (drafts + approved). `show` covers revoked
  and superseded, because `lib status` already can.
- **`--state approved`** is shorthand for both approved labels.
- **A filter that can never match is refused**, not answered with an
  empty list, so a typo doesn't read as "nothing there". A valid filter
  with no hits exits 0 (exit 1 is "refused" in this CLI, so grep's
  no-match convention would be ambiguous).
- **Search is metadata only**, per-field substring, AND across terms, no
  ranking (COMPILER_PLAN §6: no FTS).
- **`show`'s `execution`** comes from an in-memory manifest build, so it
  agrees with `manifest.json` by construction. The cost: a library whose
  manifest can't be built can't `show` an approved script (fail closed).
- **No ledger line**: ledger spec §3 already names `list` and `show` as
  read-only.

## What was verified, not just asserted

- Mutation check of `query.py`, `browse.py` and `header_items` (27
  mutants plus a no-op control): every filter branch, the `approved`
  shorthand, AND vs OR, per-field vs joined matching, case-folding of
  terms and of fields, blank-term and blank-risk refusal, name
  validation, result aliasing, `total`, stale tag/member exclusion, the
  draft label, front-matter list display, header end detection. One
  mutant survives and is **equivalent**: computing `execution` for
  revoked/superseded too gives `None` anyway (they aren't in the
  manifest); the folder check only skips a needless manifest build.
- The records are never written and nothing else is: a byte-for-byte tree
  snapshot of the library is unchanged after list, search and show, run
  with no actor ID.
- `list` ignores a planted, wrong `index.json` and doesn't rewrite it.
- Driven by hand in a scratch library: compile → tag → verify → approve →
  confirm → collection → revoke, with list/search/show at each step, and
  the ledger line count unchanged by the reads.
- The full suite ran in an independent fresh clone of the pushed branch.

## Known limitations

- Each call rebuilds the index (and, for `show` of an approved script, the
  manifest). Fine for a local library; a large one would want the SQLite
  index the ledger spec defers.
- `list`/`search` don't cover revoked or superseded artifacts.

---

# `soloctl log` — the v1 ledger reader (2026-11-30)

The operator asked for this with the other "things I can do without you"
(after browsing). Spec: `docs/soloctl-log.md`. Baseline 1077 passed; now
1117: 39 in `tests/test_log.py`, plus 1 case the existing
`test_only_the_edge_imports_the_port_and_store` picks up for the new
module.

## What was added

- **`soloctl/ledger_log.py`** (contract-free): `read_ledger`,
  `parse_line`, `entry_refs`, `entry_matches`, `parse_bound`,
  `check_filters`, `read_log`.
- **`LedgerReadError`** (a `LedgerError`): a line that isn't a v1 entry.
- **CLI**: `soloctl log` with `--action`, `--artifact`, `--target`,
  `--status`, `--since`, `--until`, `--limit`, `--details` and `--json`.
- `docs/soloctl-ledger-v1.md` §8 now points at the reader. The writer and
  format are unchanged.

## Decisions made where the docs were silent

- **Append order, not timestamp order.** The file is the history, and
  re-sorting would hide clock jumps.
- **A bad line refuses the whole read** (`file:line` in the message), the
  same as a corrupt registry. The writer appends a whole line with one
  `write()`, so a bad line is a real anomaly, not noise.
- **`--action` is exact or a dotted prefix**, so `lib.tag` covers both tag
  actions without `lib.ta` matching anything.
- **`--artifact` also matches the `artifacts` list**, so an artifact's
  history includes the compile that created it. Compile lists library
  paths, which are normalized to refs.
- **A date bound uses the entry's own local date** (what the text output
  shows). A timestamp bound must carry an offset and compares instants. A
  naive timestamp is refused as ambiguous.
- **Default `--limit 50`**, most recent, with the total match count shown.

## Noticed, not changed

- `lib.compile`'s `target` is `transcript:<absolute path of the source
  file>`. Ledger spec §1 says `transcript:<library-relative path>`. A
  compile source can be outside the library, so it can't always be
  library-relative. Either the spec or the writer should say which; this
  PR doesn't touch the writer.

## What was verified, not just asserted

- Mutation check of `ledger_log.py`: 32 of 32 caught, plus a passing no-op
  control. Covered: action exact/prefix, each filter, both refs sources,
  path normalization, inclusive bounds (instant and day, both ends), the
  local-date rule, limit direction and the match count, append order, file
  order and the file-name filter, skipping bad or blank lines, each line
  validation, and each filter refusal.
- Reading writes nothing: a byte-for-byte library snapshot is unchanged
  after `read_log` run without an actor, over entries written by real
  compile, tag and collection commands.
- The full suite ran in an independent fresh clone of the pushed branch.

## Known limitations

- Reads every ledger file on each call (no SQLite index; spec §8 still
  defers it). `--since`/`--until` don't skip whole months by file name.
- No follow (`tail -f`) mode.


# `lib publish` — publishing what the policy now allows (2026-11-30)

The operator signed off the design on 2026-11-30: build `lib publish`,
don't build `lib unpublish`. Spec: `docs/soloctl-publish.md`. Baseline
1117 passed; now 1156, all 39 new ones in `tests/test_publish.py` (no new
module, so the auto-parametrized boundary test adds none).

## What was added

- **`soloctl/approval.py`**: `publish_artifacts` (one named script, or
  every approved revision for `--all`), `PublishItem`, `PublishOutcome`,
  `PUBLISH_SKIP_REASONS`, `skip_hint`. It lives in approval.py because
  that is the only module allowed to import the port
  (`test_only_the_edge_imports_the_port_and_store`), and it publishes
  through the existing `_publish`, so it shares the
  `soloctl:lib-publish:{revision}` key with approve and confirm.
- **`soloctl/services.py`**: `perform_publish`, a new ledger action
  `lib.publish` with no command `ucc.event` (the port's
  `artifact.revision_published` events cover it, as for approve/confirm).
- **CLI**: `soloctl lib publish <artifact> | --all [--dry-run]`.
- Ledger spec §3 has the new catalog row; manifest spec and README point
  at the new page.

## Decisions made where the docs were silent

- **No `lib unpublish`.** `artifact_store.publish_revision` (fenced)
  refuses `publication_withdrawn` for any revision whose publication was
  ever withdrawn, so withdrawal is permanent per revision. An unpublish
  would strand an approved script and break a later `confirm`. `revoke`
  already stops a script.
- **No automatic withdrawal when the setting goes back to true.** The
  manifest already marks approved-unverified scripts not runnable then.
- **A named script that can't be published is refused** (a `denied`
  line, exit 1) with what to do instead. **`--all` reports skips** with
  stable codes and exits 0: it's a sweep, and SQL alone would otherwise
  make every run fail.
- **A projection that doesn't match the records is skipped/refused**
  (`projection-mismatch`), as the manifest would mark it not runnable
  anyway: run `lib reproject` first. For a named script, `_bind` already
  checks the file against the label it claims; publish also requires the
  records to agree with that label (an interrupted confirm leaves them
  ahead).
- **Plan first, then publish.** All reads finish before the first
  publication, so a read failure leaves nothing half-done.
- **No projection change.** Publication isn't shown in the review line;
  the manifest is where it's visible.
- **Ledger `links`**: `revision_id` + `publication_id` for a named
  script, `publication_ids` for `--all` (the reproject precedent of a
  plural key for a list).

## What was verified, not just asserted

- Mutation check of the new code in approval.py, services.py and cli.py:
  27 of 28 caught, plus a passing no-op control. The survivor is
  equivalent: making `--all` call `_publish` for already-published
  revisions too replays the same key, and the store returns the existing
  publication without emitting an event (the mixed-run test checks
  exactly one new event).
- A real-binary run on a scratch library: approve under manual
  verification → change the setting → `manifest build` lists the script
  `not-published` → `lib publish --all --dry-run` writes nothing →
  `lib publish --all` publishes it and the rebuilt manifest says runnable
  → a re-run says already published and writes nothing.
- The full suite ran in an independent fresh clone of the pushed branch.

## Known limitations

- `--all` lists SQL scripts as skipped on every run. That's noise, but it
  is accurate, and it's the same thing the manifest says.
- No `--json` output.

# One branch: every line merged into `main` (2026-12-04)

The operator asked for `main` to be the only branch and chose merging the
unmerged lines into it over tagging and deleting them (after being told it
moves `main` off the v0.3.0 pin and outside the S2-1 scope note).

## What was merged

- **`ucc-stage3-base`** (covers `stage3-ucc`, `stage3-s3-2a-ac-in-flight`,
  `stage3-adopt-contracts-v0.3.5`): the v0.3.5 vendor (tree `a9f9258`,
  identical to the branch's), the `pyproject.toml` contracts pin, S3-2a's
  typed `OUTCOME_UNKNOWN` in `SoloctlArtifactPort._mutation`, and
  `tests/test_artifact_port_in_flight.py`.
- **`archive/stage2-ac-27e0d37`** (AC-0..AC-2, 2026-08): `ucc.review`
  records in the store, `require_review` in eligibility, `revoke_approval`
  and `record_review` on the port, `tests/test_review.py`,
  `tests/test_revoke.py`, and `ARTIFACT-COMPILER-BUILDOUT.md` (marked
  historical). Its v0.3.1 vendor and pin were not taken: a vendor must equal
  one tag, and v0.3.5 is later.

## Decisions made where the docs were silent

- **Governing docs keep `main`'s framing.** The Stage 3 AGENTS.md/CLAUDE.md
  forbid catalog features and "merging or consuming this repo's independent
  `main`", so they can't govern the merged result. Only their facts were
  taken (contract baseline, S3-1/S3-2a done). `STAGE-3-UCC-SCOPE.md` is
  kept, marked historical. The Stage 3 README's "frozen UCC line" banner
  described that branch and was dropped.
- **Merged tests get `library/instance.json`** in their port helpers, the
  way `tests/test_artifact_port.py` does: main's ledger step 23 makes a
  mutation refuse without it. No assertion changed. Without the merged
  code, 5 of 6 in-flight tests and both review/revoke tests fail.
- **Two tidy-ups in the merged store code:** the binding check reads
  `record["content_hash"]` strictly again (the branch's `.get(…, default)`
  fallback could never fire, since all three schemas require it, but read
  as a loosened security check), and `except Exception` around review
  validation is narrowed to `SchemaValidationError`.
- **Contract mentions in code** (`approval.py`, `config.py`, `errors.py`)
  say v0.3.5: `ucc.artifact` still allows only `script`, and the ID form is
  unchanged.

## What was verified, not just asserted

- 1156 -> 1165 passed (6 in-flight, 2 review/revoke, 1 conformance case for
  the `review` fixture). All of main's existing tests pass on v0.3.5.
- The full suite ran in an independent fresh clone of the pushed branch.

## Known limitations

- `pip install -e .` now resolves `ucc-contracts` from its git tag as well
  (the Stage 3 pin); `pip install -e third_party/ucc-contracts` still
  installs the vendored copy.
- `record_review`, `revoke_approval` and `require_review` have no soloctl
  command or ledger action yet.
- Nothing from these lines was re-audited beyond its tests and the checks
  above.

# Live readiness: config lookup, `soloctl doctor`, v0.2.0 (2026-12-04)

The operator asked to "arm and prepare the artifact compiler for live
operations" and chose: reuse `~/soloctl-library`, approval is enough
(`manual_verification_required = false`), a pinned v0.2.0 release, and
they add `operator_actor_id` themselves. Spec: `docs/soloctl-live.md`.
Baseline 1165 passed; now 1201: 27 in `tests/test_doctor.py`, 8 new in
`tests/test_config.py`, and 1 boundary case for the new module.

## What was added

- **Config lookup** (`soloctl/config.py`): `$SOLOCTL_CONFIG` (must exist if
  set), then `./soloctl.toml`, then `$XDG_CONFIG_HOME/soloctl/soloctl.toml`
  (default `~/.config/...`), else defaults. `find_config`,
  `load_config_with_origin`, `user_config_path`. A relative `library_root`
  is relative to the file found. `load_config(path)` with an explicit path
  behaves as before.
- **`soloctl doctor`** (`soloctl/doctor.py`, CLI `doctor [--library]
  [--json]`): read-only preflight. Exit 1 if any check fails.
- **Version 0.2.0** (`pyproject.toml`, `soloctl/__init__.py`).
- `tests/conftest.py` gets an autouse fixture giving each test an empty
  `$XDG_CONFIG_HOME` and no `$SOLOCTL_CONFIG`, so the operator's real user
  config can never leak into a test.

## Decisions made where the docs were silent

- **Before this, config came only from `./soloctl.toml`.** Run from any
  other directory, soloctl silently used `./library` with no actor. The
  user config fixes that for live use. `./soloctl.toml` still wins over it
  (a project-local override); `$SOLOCTL_CONFIG` wins over both because
  it's an explicit choice, and a missing one is refused, not ignored.
- **Doctor derives tool needs from the emitters' verification plans**
  (`plan_for` on one representative ref per built-in emitter; a test keeps
  that table complete), so it can't drift from what `verify` runs.
- **`warn` vs `fail`.** Fail: soloctl can't do its job (bad config, no
  actor, missing layout or instance ID, records the folders can't explain,
  an unreadable ledger line). Warn: it works but something is degraded or
  owed (missing tool for one language, stale manifest/index, owed
  reproject or publication, a withdrawn publication on an approved
  script). A missing actor fails because every record-writing command
  refuses without it.
- **pwsh is version-checked** (`pwsh --version` >= 7.4, probed once per
  run), since the PowerShell checks use `-CommandWithArgs`.
- Five tests compared a real compile's `compiled:` stamp to a hardcoded
  `soloctl 0.1.0`; they now use `__version__`. Tests that pass an explicit
  `tool_version` are unchanged.
- A stale message pointing at a nonexistent `--config` option was fixed.

## What was verified, not just asserted

- Mutation check of config lookup, doctor and the CLI command: 25 of 25
  caught, plus a passing no-op control.
- Doctor writes nothing: a byte snapshot of a library with records,
  ledger, manifest and index is unchanged after running it with both
  injected and real tool probes. Run against the old `~/soloctl-library`
  skeleton, it changed nothing there either.
- The full suite ran in an independent fresh clone of the pushed branch.

## Known limitations

- No `--strict` mode treating warnings as failures.
- Doctor doesn't check PSScriptAnalyzer is installed (it's optional, and
  checking needs a pwsh session).
