# `soloctl lib publish`: publishing what the policy now allows

Status: **implemented** (operator sign-off 2026-11-30, implemented the
same day in `soloctl/approval.py` `publish_artifacts`, audited by
`soloctl/services.py` `perform_publish`). It adds no file format and no
record type. It uses the same `publish_revision` call, with the same
idempotency key, as `lib approve` and `lib confirm`
([soloctl-manifest-v1.md](soloctl-manifest-v1.md), "The `runnable` rule").

## The gap it closes

A runnable script (Bash, Python, PowerShell) is published to the
`execution` channel when it becomes eligible:

- with `manual_verification_required = true` (the default), by `lib
  confirm`;
- with `manual_verification_required = false`, by `lib approve`.

When the operator changes the setting from **true to false**, scripts
approved before the change (approved-unverified, never confirmed) become
eligible but nothing publishes them. The manifest lists them as not
runnable with `not-published`. `lib publish` publishes them.

```bash
soloctl lib publish --all --dry-run --library ./library   # what would be published
soloctl lib publish --all --library ./library
soloctl lib publish scripts/disk-audit.sh --library ./library
```

Name exactly one approved script, or give `--all`.

## What it publishes

An approved script is published when **all** of these hold. The code in
brackets is what `--all` reports when one fails:

| Condition | Code when it fails |
|---|---|
| Its language is bash, python or powershell | `language-not-runnable` |
| It is approved-verified, or `manual_verification_required` is false | `manual-verification-required` |
| It has no execution publication yet (a live one is reported as `already published`) | `publication-withdrawn` if the publication was withdrawn |
| Its `approved/` file matches the records | `projection-mismatch` |

- **A named script** that fails a condition is **refused** (exit 1, a
  `denied` ledger line, nothing else written). The message says what to do
  instead: `lib confirm` while manual verification is required, `lib
  reproject` for a mismatched file, or revoke and approve a fresh compile
  for a withdrawn publication. Drafts, revoked and superseded scripts,
  unknown names and prompts/runbooks are refused as `lib confirm` refuses
  them.
- **`--all`** lists every approved script with what it did (`published`,
  `already published`, or `skipped: <code>`) and exits 0. It refuses
  outright, with nothing written, where `manifest build` would: a record
  that fails validation, or a file in `approved/` the records can't
  explain.
- Everything is planned, read-only, before the first publication.
- Only records are written. No projection changes: the review line says
  approved-unverified or approved-verified, never "published".
- After something was published, the manifest is rebuilt (exit 8 if that
  fails; the publications stand).
- A re-run is a no-op: a revision already published reports the existing
  publication and writes nothing. `lib confirm` later reuses that same
  publication.
- `--dry-run` writes nothing and needs no `operator_actor_id`.

## Why there is no `lib unpublish`

The record store (`artifact_store.publish_revision`, fenced) never
publishes a revision whose publication was ever withdrawn: it refuses
with `publication_withdrawn`. Withdrawal is therefore permanent for that
revision. An `unpublish` command would leave a script approved but unable
ever to become runnable, and a later `lib confirm` would fail. To stop a
script running, `lib revoke` it: that withdraws the publication and
retires the name.

**True to false back to true.** When the setting goes back to true, no
command is needed. The manifest already marks approved-unverified scripts
not runnable (`manual-verification-required`), whatever their
publication. Withdrawing those publications automatically would make the
scripts impossible to confirm later.

## Ledger

One `lib.publish` line per run that published something or was refused
(docs/soloctl-ledger-v1.md §3). It adds no command `ucc.event`: the port's
own `artifact.revision_published` events cover the change, and the line
links them as `links.event_ids`.

| Field | Value |
|---|---|
| `target` | `artifact:<ref>` for a named script, `library` for `--all` |
| `params` | `all`, `published` (count), `already_published` (count), `skipped` (counts by code), `manifest_rebuilt` |
| `artifacts` | The refs it published |
| `links` | `revision_id` and `publication_id` (named script), or `publication_ids` (`--all`); plus `event_ids` |

A dry run, and a run that publishes nothing, write no line.
