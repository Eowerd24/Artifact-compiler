# soloctl ledger — roadmap step 23

Status: **implemented** (operator decision, 2026-11-30; implemented the
same day: `soloctl/ledger_v1.py`, `soloctl/audit.py`, `soloctl/services.py`,
`soloctl/library/instance.py`; see HANDOFF_NOTES.md "Roadmap step 23: the
ledger" for the choices the spec left open).

Every state-changing soloctl command leaves two audit traces (AGENTS.md
§1, "dual-write"):

1. a **legacy ledger line** in the `LEDGER_SCHEMA.md` v1 envelope, in
   `library/ledger/YYYY-MM.jsonl`; and
2. a schema-conformant **`ucc.event`** in
   `library/events/artifact-compiler.jsonl`.

Neither ever replaces the other. `LEDGER_SCHEMA.md` itself isn't available.
The v1 envelope below is rebuilt from its reference writer, the prototype
`soloctl/ledger.py` in `soloctl-0.1.0.tar.gz` ("Schema contract:
LEDGER_SCHEMA.md v1"), which was shared with nodepanel. Where this page
and that writer disagree about the envelope, the writer wins.

## 1. Legacy line: the v1 envelope

One JSON object per line, UTF-8, `\n`-terminated, appended with one
`write()` on an `O_APPEND` descriptor, then `fsync`. Files rotate monthly
by the entry's own timestamp: `library/ledger/2026-11.jsonl`. The directory
is `0750` and the files `0640`.

```json
{"v": 1, "id": "01JD...", "ts": "2026-11-30T14:02:11.482+01:00",
 "tool": "soloctl", "actor": "human:act_01J...", "action": "lib.approve",
 "target": "artifact:scripts/disk-audit.sh",
 "params": {"supersedes": null, "published": false, "manifest_rebuilt": true},
 "status": "ok", "artifacts": ["scripts/disk-audit.sh"],
 "links": {"event_id": "evt_01J...", "revision_id": "rev_01J...", "approval_id": "apr_01J..."}}
```

| Field | Rule |
|---|---|
| `v` | `1` |
| `id` | A bare 26-character Crockford ULID (the v1 writer's form, no prefix). |
| `ts` | Local time with a numeric offset, millisecond precision. |
| `tool` | `"soloctl"` |
| `actor` | `"human:" + operator_actor_id`. |
| `action` | From the catalog in §3. |
| `target` | `artifact:<kind>/<filename>`, `transcript:<library-relative path>`, `collection:<name>`, or `library`. |
| `params` | Small, non-secret metadata (counts, flags, labels). Scrubbed with the library's scrub patterns, then capped at 4 KB (oversize becomes `{"_truncated": true, …}`). Never artifact content. |
| `status` | `ok` \| `fail` \| `denied` \| `error` \| `partial` (§4). |
| `exit` | The CLI exit code, when it isn't 0. |
| `duration_s` | Optional. |
| `artifacts` | Refs or library-relative paths the command touched. |
| `links` | `event_id` of the paired `ucc.event`, plus any real record IDs (`revision_id`, `approval_id`, `publication_id`, `verification_id`) and the `operation_id`. Scrubbed. |
| `note` | Optional free text, scrubbed, at most 1024 characters. |

A serialized entry over 8 KB is replaced by the writer's minimal
`ledger.error` entry (`params.reason = "entry_too_large"`). That records
the event; it isn't a way to drop one.

**One deliberate difference from the prototype writer:** its `write()`
catches every exception and never raises. soloctl's raises (the project
rule against broad exception swallowing); see §6.

## 2. `ucc.event`

The vendored contract's `ucc.event` (v0.3.0 when written; v0.3.5 now, unchanged), built and validated through
`soloctl/ucc_events.py`:

- **`actor`** is `{"kind": "human", "id": operator_actor_id}`, never a
  made-up ID. `build_event`'s current fallback that creates a fresh `act_`
  is removed. A missing actor is a refusal (§5).
- **`producer.instance_id`** is created once per library by `soloctl init`
  (the canonical owner creating its own ID), stored in
  `library/instance.json` (`{"schema": "soloctl.instance/1",
  "instance_id": "act_…"}`), and reused. It replaces today's fresh ID per
  event. `init` adds the file to older libraries.
- **`subject`** is the real record when one exists (`rev_`, `apr_`, `pub_`,
  as the port already does). For draft-level commands it's an operation
  placeholder, extending the documented transcript-import precedent:

  | Command | `subject.kind` | `subject.id` |
  |---|---|---|
  | compile | `artifact_compile_operation` | `op_…` (the run's `operation_id`) |
  | verify | `artifact_verify_operation` | `op_…` |
  | tag / collection | `artifact_curation_operation` | `op_…` |
  | reproject, manifest build, reindex | `library_maintenance_operation` | `op_…` |

  These are placeholders, not artifact IDs. The S2-5 cutover can replace
  them.
- `causation_id` is left out when absent, never `null`.
  `producer_sequence` stays per-producer, from the stream's line count
  (not race-safe, as before).

## 3. Action catalog

One legacy line and one `ucc.event` per command run that changes
something or is refused. Port mutations keep their own existing
`ucc.event`s (`artifact.revision_created`,
`artifact.revision_approval_recorded`, `artifact.revision_published`,
`artifact.publication_withdrawn`). The command adds one legacy line whose
`links` name those records, so every port event now has a legacy
counterpart too.

| Command | Legacy `action` | Command `ucc.event` type |
|---|---|---|
| `import` | `transcript.import` | `transcript.import_completed` / `transcript.import_refused` (unchanged types) |
| `compile` | `lib.compile` | `artifact.drafts_compiled` / `artifact.compile_refused` |
| `verify` | `lib.verify` | `artifact.draft_verified` |
| `tag add` / `tag remove` | `lib.tag.add` / `lib.tag.remove` | `artifact.tags_changed` |
| `collection create` / `add` / `remove` | `lib.collection.create` / `.add` / `.remove` | `artifact.collection_changed` |
| `lib approve` (incl. `--supersedes`) | `lib.approve` | none extra: the port's events cover it |
| `lib confirm` | `lib.confirm` | none extra (port events, incl. publish) |
| `lib revoke` | `lib.revoke` | none extra (port events) |
| `lib publish` | `lib.publish` | none extra (port events; added 2026-11-30, [soloctl-publish.md](soloctl-publish.md)) |
| `lib reproject` | `lib.reproject` | `artifact.projections_rebuilt` (plus the port's event for any owed withdrawal) |
| `manifest build` | `lib.manifest.build` | `artifact.manifest_built` |
| `reindex` | `lib.reindex` | `artifact.index_built` |

- **Commands that change nothing write nothing.** That covers dry runs
  (the existing invariant), read-only commands (`status`, `list`, `show`,
  `manifest check`, `reindex --check`) and idempotent no-ops (a tag that's
  already there). The audit trail records changes and refusals, not
  repeats.
- Automatic rebuilds inside `lib approve|confirm|revoke` don't get their
  own lines. The command's `params.manifest_rebuilt` records them.
- `import` keeps writing its frozen `events.jsonl` line byte-for-byte
  (AGENTS.md: the legacy writer stays as it is) and also writes a v1 line.
  The v1 ledger is then complete on its own. `events.jsonl` stays only for
  compatibility.

## 4. Status mapping

| Outcome | `status` |
|---|---|
| The change was made | `ok` |
| A secret refusal (compile, import), or an approval gate refused (`lib approve` exit 1 or 7) | `denied` |
| `verify` ran and the verdict is `failed` | `fail` |
| `verify` verdict `inconclusive` | `partial` |
| A change was made but a follow-up failed (e.g. manifest not rebuilt, exit 8) | `partial` |
| An unexpected error after a change began | `error` |

A refusal that happens before any input is read (bad arguments, an
uninitialized library, a missing actor) writes nothing; there's nothing
to audit yet. A real secret refusal records the pattern label and the
location only, never the content. This closes WP4's open question 3.

## 5. The actor requirement (breaking)

Every command that writes events needs `operator_actor_id` in
`soloctl.toml`:
- `import`, `compile` and `verify`;
- `tag add|remove` and `collection create|add|remove`;
- `lib *` (including `lib publish`), `manifest build` and `reindex`.

Without it the command refuses before doing anything
(`MissingOperatorActorError`, exit 1), with a message pointing at the key.
Dry runs and read-only commands don't need it.

This is a compatibility change: an existing library without the key can
no longer import or compile until the operator adds it. The only
alternatives were making up actor IDs (forbidden) or skipping the
`ucc.event` (breaks dual-write).

## 6. Failure handling

- Both entries are written **after** the change, once the outcome is
  known. The `ucc.event` is built and validated first, so the legacy line
  can link its `event_id`. Then the legacy line is appended, then the
  `ucc.event`.
- If either append fails, the command exits **10** ("change made, audit
  incomplete") and says which trace is missing. Nothing is swallowed, and
  the change is not rolled back.
- Re-running an idempotent command doesn't re-audit it: a no-op writes
  nothing (§3). A `soloctl ledger` repair command isn't part of v1.

## 7. What this settles

- **Verification history: latest-only.** `library/verification/` keeps the
  latest result per artifact. Every `verify` run has its own ledger line
  and `ucc.event`, so the history lives in the ledger.
- **WP4's compile-event decision:** closed by §2–§4.

## 8. Not in v1

- A SQLite index over the ledger. The prototype calls it a separate,
  rebuildable index.
- A ledger reader or query CLI, and `ledger.error` repair tooling. (A
  read-only reader, `soloctl log`, was added afterwards:
  [soloctl-log.md](soloctl-log.md). Repair tooling is still out.)
- Any change to `ucc-contracts`, and anything on the `ucc-stage3-base`
  line.
- Moving the old `events.jsonl` history into `ledger/`. Old lines stay
  where they are.
