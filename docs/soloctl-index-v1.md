# `soloctl.index/1` — the search index

Status: **implemented in WP5c** (roadmap step 22). This is a soloctl-local
format, like [`soloctl.manifest/1`](soloctl-manifest-v1.md), and not a
`ucc-contracts` schema. Choices that no earlier doc settled are marked
**(WP5c choice)** and listed in HANDOFF_NOTES.md.

`library/index.json` lets you find artifacts by ref, kind, language, state,
description, tag, collection or risk flag. It is **derived** (roadmap rule
11): `soloctl reindex` rebuilds it from the draft files, the S2-1 records,
`tags.json` and `collections/`, so it can be deleted at any time. It is
**not a gate**. Whether something may run is the manifest's job, and the
index never says.

## Example

```json
{
  "schema": "soloctl.index/1",
  "artifacts": [
    {
      "ref": "runbooks/disk-full-runbook.md",
      "kind": "runbooks",
      "language": "markdown",
      "state": "draft",
      "description": "Give me tooling to audit disk usage across the fleet.",
      "tags": [],
      "collections": [],
      "risk_flags": ["sudo"]
    },
    {
      "ref": "scripts/disk_audit_python.py",
      "kind": "scripts",
      "language": "python",
      "state": "approved-verified",
      "description": "Give me tooling to audit disk usage across the fleet.",
      "tags": ["disk"],
      "collections": ["disk-kit"],
      "risk_flags": []
    }
  ]
}
```

## Fields

| Field | Meaning |
|---|---|
| `schema` | Always `"soloctl.index/1"`. A reader must refuse any other value. |
| `artifacts` | One entry per draft and per currently approved artifact, sorted by `ref`. |
| `ref` | `<kind>/<filename>`. |
| `kind` | `scripts`, `prompts` or `runbooks`. |
| `language` | From the extension: `.sh` bash, `.py` python, `.ps1` powershell, `.sql` sql, `.md` markdown. |
| `state` | `draft`, `approved-unverified` or `approved-verified`. |
| `description` | The header `description:` value, or `null` when it's absent or still the placeholder. |
| `tags` | From `tags.json` while the stored stamp matches the artifact's `compiled:` stamp; stale tags are left out. |
| `collections` | Sorted names of collections that list the ref with a matching stamp. |
| `risk_flags` | The header `risk-flags:` list (`[]` for `none`). |

## Which artifacts are listed

- **Drafts**: every file in `artifacts/drafts/<kind>/`. Drafts aren't
  records, so their state comes from the folder.
- **Approved artifacts**: every revision the manifest would list, with its
  state from the records (the same label derivation as `lib status`). Their
  header fields come from the revision content, which differs from the
  projection only in its `review:` line.
- Revoked and superseded artifacts are not listed. **(WP5c choice:** the
  task scoped the index to drafts and approved artifacts.)

## Building

- `soloctl reindex` writes `library/index.json` atomically and
  deterministically: sorted keys, 2-space indent, trailing newline, no
  timestamp. Two builds of the same state are byte-identical.
- `soloctl reindex --check` rebuilds in memory and exits `9` if the file
  differs or is missing. It writes nothing.
- The build refuses, writing nothing, when the manifest build would refuse
  (a record fails validation, or `approved/` holds a file the records don't
  explain). It also refuses when `drafts/` holds a file that isn't a compiled
  soloctl artifact (no `compiled:` header line, or not named
  `<name>.<ext>`), or when the same ref is both a draft and approved. Dot
  files (an interrupted atomic write's temp file) are ignored.
- **(WP5c choice)** Only `soloctl reindex` writes the index. Compile, tag
  and collection stay contract-free, but approved states come from the
  records, so those commands can't rebuild it. Updating it from `lib`
  commands alone would make a half-fresh index look trustworthy. Use
  `reindex --check` to tell whether it's current.
- **(WP5c choice)** Entries carry no `path`. It follows from `state`:
  `artifacts/drafts/<ref>` for a draft, `artifacts/approved/<ref>` for an
  approved artifact.

## Versioning

A change that would break a reader bumps the schema to `soloctl.index/2`.
Adding an optional field doesn't.
