# `soloctl lib list | search | show` — browsing the library

Status: **implemented** (2026-11-30). COMPILER_PLAN §4 lists
`soloctl lib list|show|search` in the v0 CLI surface and §1 calls them the
polish that trails v0. This page records how they work. It adds no file
format: `list` and `search` print `soloctl.index/1` entries
([soloctl-index-v1.md](soloctl-index-v1.md)), and `show` combines what
`lib status`, the manifest and the header already say.

All three are **read-only**. They write no record, no derived file and no
ledger line (docs/soloctl-ledger-v1.md §3: commands that change nothing
write nothing), and they don't need `operator_actor_id`.

## `lib list` and `lib search`

```bash
soloctl lib list --library ./library
soloctl lib list --state approved --language python --library ./library
soloctl lib search disk fleet --kind scripts --library ./library
soloctl lib list --json --library ./library
```

- **Built from the library as it is now, not from `index.json`.** Each run
  builds the index document in memory from the same inputs as `soloctl
  reindex` (the draft files, the S2-1 records, `tags.json`,
  `collections/`). A stale `index.json` could list a revoked script as
  approved. The file stays for other consumers, and `reindex --check`
  still says whether it is current.
- **Scope is the index's:** drafts and currently approved artifacts.
  Revoked and superseded artifacts aren't listed. `lib show` finds them.
- **Filters** (all optional, combined with AND):

  | Option | Matches |
  |---|---|
  | `--kind` | `scripts`, `prompts`, `runbooks` |
  | `--language` | `bash`, `markdown`, `powershell`, `python`, `sql` |
  | `--state` | `draft`, `approved-unverified`, `approved-verified`, or `approved` for either approved label |
  | `--tag` | a tag the artifact carries (stale tags don't count, as in the index) |
  | `--collection` | a collection that lists it (stale memberships don't count) |
  | `--risk` | a risk flag in its header, exactly |

  A filter that could never match (an unknown kind, language or state, an
  invalid tag or collection name, an empty `--risk`) is refused with exit
  1. Otherwise an empty "nothing there" answer could hide a typo. A valid
  filter with no hits exits 0 and prints `(no matches)`.
- **Search is metadata only.** Each term must match, as a case-insensitive
  substring, one field of the entry: ref, kind, language, state,
  description, a tag, a collection or a risk flag. All terms must match.
  A quoted term with a space (`"disk usage"`) must match within one field.
  The body is not searched (COMPILER_PLAN §6: no full-text search; grep the
  library for that). An empty term is refused.
- Results are in index order (by ref). There is no ranking.
- `--json` prints `{"artifacts": [<index entries>], "total": <entries in
  the whole index>}` with sorted keys.
- They refuse where `reindex` would (a stray file in `drafts/`, a record
  that fails validation, an `approved/` file the records don't explain).

## `lib show`

```bash
soloctl lib show scripts/disk-audit.sh --library ./library
soloctl lib show artifacts/revoked/scripts/old.sh --json --library ./library
```

One artifact in any folder (draft, approved, revoked or superseded):

| Field | Source |
|---|---|
| `state` | `draft`, or the records' label (`approved-unverified`, `approved-verified`, `revoked`, `superseded`) |
| `path` | Library-relative path of the file |
| `kind`, `language` | From the ref |
| `header` | Every header field in header order, as display text (a front-matter list becomes `a, b`, or `none`) |
| `risk_flags` | The header's `risk-flags:` as a list |
| `tags`, `collections` | From the registries, only while the stored stamp matches the file's `compiled:` stamp |
| `records` | `artifact_id`, `revision_id`, `approval_state`, `verification_state`, `verification_scope`, `superseded_by`, as `lib status` reports them; `null` for a draft |
| `execution` | Approved scripts only: the manifest's `runnable`, `not_runnable_reasons`, `launcher` and `publication`, from an in-memory manifest build; `null` otherwise |

It refuses exactly where `lib status` does: an unknown artifact, or a
projection the records don't explain (exit 1). For an approved script it
also refuses if the manifest can't be built.
