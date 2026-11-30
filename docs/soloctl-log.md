# `soloctl log` — reading the v1 ledger

Status: **implemented** (2026-11-30). The ledger spec
([soloctl-ledger-v1.md](soloctl-ledger-v1.md) §8) left a reader out of
v1. This adds one. It changes nothing about the writer or the format.

`soloctl log` is **read-only**: it writes nothing, not even a ledger line,
and doesn't need `operator_actor_id`.

```bash
soloctl log --library ./library                          # the last 50 entries
soloctl log --artifact scripts/disk-audit.sh --library ./library
soloctl log --action lib.tag --since 2026-11-01 --library ./library
soloctl log --status denied --details --library ./library
soloctl log --limit 0 --json --library ./library         # everything, as JSON
```

## What it reads

- `library/ledger/YYYY-MM.jsonl` only, files in name order and lines in
  append order. That's the order the writer recorded, and it is never
  re-sorted by timestamp. Other files in `ledger/` are ignored.
- Not `events.jsonl` (the frozen import lines) or the `ucc.event` stream.
  `import` also writes a v1 line, so the v1 ledger is complete on its own.
- **A line that isn't a v1 entry is refused** (exit 1) with its file and
  line number: not JSON (e.g. a torn write), not an object, `v` other than
  1, a required field (`id`, `ts`, `actor`, `action`, `target`, `status`)
  missing or empty, an unknown status, a `ts` without a UTC offset, or a
  wrongly typed `artifacts` or `exit`. It's never skipped, because an audit
  view that drops lines quietly would misreport the history.
- A library with no ledger yet shows an empty log.

## Filters (combined with AND)

| Option | Matches |
|---|---|
| `--action` | The action exactly, or as a dotted prefix: `lib.tag` matches `lib.tag.add` and `lib.tag.remove`, but `lib.ta` matches nothing |
| `--artifact` | Entries that name the artifact: target `artifact:<ref>`, or the ref in `artifacts` (compile lists library paths such as `artifacts/drafts/scripts/x.sh`, which count too). Accepts a ref or a library path. The file needn't exist any more |
| `--target` | The `target` value exactly (`collection:kit`, `library`, …) |
| `--status` | `ok`, `fail`, `denied`, `error` or `partial` |
| `--since`, `--until` | Inclusive. `YYYY-MM-DD` compares with the date in the entry's own `ts` (the local date it was written, as the output shows). An ISO timestamp needs a UTC offset and compares instants |
| `--limit N` | Show the most recent N matches (default 50; `0` for all). The header says how many matched in total |

A filter that can never match (unknown status, an empty value, a
malformed `--artifact`, a timestamp without an offset, `--since` after
`--until`, a negative limit) is refused with exit 1. A valid filter with no
hits exits 0.

## Output

Text: one line per entry, `date time  status  action  target  [exit N]`,
plus the note when there is one. `--details` adds `params`, `links`,
`artifacts`, the entry id, the actor, and `file:line`.

`--json`: `{"entries": [<entries exactly as stored>], "matched": <count
before --limit>}`, with sorted keys.
