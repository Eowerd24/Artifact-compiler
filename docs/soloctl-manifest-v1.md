# `soloctl.manifest/1` — the library manifest

Status: **implemented in WP5c** (defined by operator decision,
2026-11-29). HANDOFF_NOTES.md "Work Package 5c" lists the few choices this
spec left open. This is a soloctl-local format, not a `ucc-contracts`
schema: COMPILER_PLAN points at `STORAGE_PLANE.md` §6 for the manifest
shape, and that document isn't available, so the operator chose to define
the format here instead.

`library/manifest.json` tells a consumer (the command center) which
approved artifacts exist and which of them may be run. It is **derived**:
everything in it comes from the S2-1 canonical records, the approved
projections, `library/tags.json` and `library/collections/`, so it can be
deleted and rebuilt at any time (roadmap rule 11). The records are the
authority, not this file.

## Example

```json
{
  "schema": "soloctl.manifest/1",
  "policy": {
    "manual_verification_required": true,
    "runnable_languages": ["bash", "powershell", "python"]
  },
  "artifacts": [
    {
      "ref": "scripts/disk-audit.sh",
      "language": "bash",
      "path": "artifacts/approved/scripts/disk-audit.sh",
      "artifact_id": "art_01J...",
      "revision_id": "rev_01J...",
      "title": "scripts/disk-audit.sh",
      "description": "Give me tooling to audit disk usage across the fleet.",
      "label": "approved-verified",
      "approval": {"id": "apr_01J...", "created_at": "2026-11-29T10:00:00Z"},
      "verification": {"id": "ver_01J...", "state": "passed", "scope": "manual",
                       "created_at": "2026-11-29T10:05:00Z"},
      "publication": {"id": "pub_01J...", "channel": "execution",
                      "created_at": "2026-11-29T10:05:00Z"},
      "content_hash": "sha256:...",
      "entry_sha256": "sha256:...",
      "file_sha256": "sha256:...",
      "risk_flags": ["sudo"],
      "launcher": ["bash", "{artifact}"],
      "runnable": true,
      "not_runnable_reasons": [],
      "tags": ["disk", "linux"],
      "collections": ["disk-kit"]
    }
  ],
  "collections": [
    {"name": "disk-kit", "title": "Disk triage", "description": "",
     "members": ["scripts/disk-audit.sh"]}
  ]
}
```

## Top level

| Field | Meaning |
|---|---|
| `schema` | Always `"soloctl.manifest/1"`. A consumer must refuse any other value. |
| `policy.manual_verification_required` | The `soloctl.toml` value used for this build. |
| `policy.runnable_languages` | The languages that can ever be runnable: `bash`, `powershell`, `python` (sorted). |
| `artifacts` | One entry per currently approved artifact, sorted by `ref`. |
| `collections` | Every collection, sorted by name. `members` lists only refs that appear in `artifacts`, in collection order. |

There is deliberately **no generation timestamp or tool version**: two
builds from the same library state must be byte-identical, which is how
"derived and rebuildable" is tested.

## Which artifacts are listed

An artifact is listed when the latest `ucc.approval` of its current
revision is `approved` and soloctl's label for it is `approved-unverified`
or `approved-verified` (WP5b's derivation). So:

- revoked and superseded artifacts are **not** listed;
- drafts are not listed (they aren't records);
- prompts and runbooks are not listed (scripts only, until the contract
  allows other types);
- **SQL scripts are listed**, but never runnable (see below).

## Artifact entry

| Field | Source |
|---|---|
| `ref` | `<kind>/<filename>`, the revision's content path. |
| `language` | From the extension: `.sh` bash, `.py` python, `.ps1` powershell, `.sql` sql. |
| `path` | Library-relative path of the approved projection. |
| `artifact_id`, `revision_id` | The `art_`/`rev_` records. |
| `title`, `description` | The `ucc.artifact` record. |
| `label` | `approved-unverified` or `approved-verified`. |
| `approval` | Latest `approved` approval: `id`, `created_at`. |
| `verification` | Latest verification: `id`, `state` (always `passed` for a listed entry), `scope` (`automatic` or `manual`, from `evidence.soloctl.scope`), `created_at`. |
| `publication` | Live `published` publication on channel `execution` (`id`, `channel`, `created_at`), or `null`. |
| `content_hash` | The revision's `content_hash` (hash of its content manifest). |
| `entry_sha256` | The content-manifest entry's sha256: the verified draft bytes. |
| `file_sha256` | sha256 of the projection file as it must be on disk (the revision content with only the `review:` line rewritten), recomputed from the records. |
| `risk_flags` | The projection header's `risk-flags:` list (`[]` for none). |
| `launcher` | How to run it, as argv with the `{artifact}` token (a whole element; substitute an absolute path, never by string formatting). `null` when the language isn't runnable. |
| `runnable` | See the rule below. |
| `not_runnable_reasons` | Why `runnable` is false: sorted codes from the list below; `[]` when runnable. |
| `tags` | From `tags.json`, if the stored stamp still matches; stale tags are left out. |
| `collections` | Names of collections that list this ref with a matching stamp, sorted. |

Launchers (fixed table; nothing from the artifact is interpolated):

| Language | `launcher` |
|---|---|
| bash | `["bash", "{artifact}"]` |
| python | `["python3", "{artifact}"]` |
| powershell | `["pwsh", "-NoProfile", "-NonInteractive", "-File", "{artifact}"]` |
| sql | `null` |

Using a launcher means a consumer doesn't depend on the execute bit or the
shebang. PowerShell projections have no execute bit, and that's fine.

## The `runnable` rule

`runnable` is true only when **all** of these hold. Each failing condition
adds its code to `not_runnable_reasons`:

| Code | Condition that failed |
|---|---|
| `language-not-runnable` | `language` is one of `bash`, `python`, `powershell` (SQL never is). |
| `manual-verification-required` | `label` is `approved-verified`, or `policy.manual_verification_required` is false. |
| `not-published` | A live publication on channel `execution` exists. |
| `projection-mismatch` | The file at `path` exists and its sha256 equals `file_sha256`. |

A consumer must still check `file_sha256` itself immediately before
running. The manifest is a snapshot, and a file can change after the
build.

Requiring a publication keeps `runnable` in agreement with the port's
`verify_execution_eligibility`, which refuses unpublished revisions.
WP5c therefore adds publication to the lifecycle:

- `lib confirm` publishes the revision to `execution` when its language is
  runnable;
- with `manual_verification_required = false`, `lib approve` publishes
  instead;
- `lib revoke` and supersession already withdraw publications;
- `lib publish` publishes scripts that became eligible without either
  command running, chiefly after `manual_verification_required` changes
  from true to false ([soloctl-publish.md](soloctl-publish.md)).

The build itself never writes records; it only reads them.

## Building

- `soloctl manifest build` writes `library/manifest.json` atomically
  (`library/atomic.py`). Output is deterministic: sorted keys, 2-space
  indent, trailing newline, and the ordering rules above.
- `lib approve`, `lib confirm` and `lib revoke` rebuild it after a
  successful change (COMPILER_PLAN S6: approve regenerates the manifest).
- `soloctl manifest check` rebuilds in memory and exits non-zero if the
  file on disk differs. That catches drift and hand edits.
- A record that fails validation, or a projection the records can't
  explain (the same checks as `lib status`), refuses the build without
  writing anything. A single projection-mismatch entry doesn't refuse
  the build: it's listed with `runnable: false`.
- Reading the records is edge code. The pure part (assembling entries from
  plain data and serializing them) belongs in a contract-free module, like
  the compile core.

## Versioning

A change that would break a consumer bumps the schema to
`soloctl.manifest/2`. Adding an optional field doesn't. The search index
(`index.json`, roadmap step 22) is a separate file with its own format.
