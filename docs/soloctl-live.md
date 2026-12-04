# Running soloctl live

Status: **implemented** (2026-12-04): config lookup in `soloctl/config.py`,
`soloctl doctor` in `soloctl/doctor.py`. This page covers what one operator
needs to run soloctl against a real library day to day, with an installed
`soloctl` command rather than a development checkout.

## 1. Install a pinned release

Install a tagged release as its own tool, so editing a checkout never
changes the live command:

```bash
uv tool install "git+https://github.com/Eowerd24/Artifact-compiler.git@v0.2.0"
soloctl version
```

`pyproject.toml` declares `ucc-contracts` at its `v0.3.5` tag, so the install
fetches it too. To upgrade, install the newer tag with `--force`, then run
`soloctl init` (idempotent: it only adds what a newer layout needs) and
`soloctl doctor`.

## 2. One configuration, used from every directory

soloctl reads the first `soloctl.toml` it finds:

1. `$SOLOCTL_CONFIG`, if set. That file must exist; a missing one is an
   error, never a silent fallback.
2. `./soloctl.toml` in the current directory (a project-local override).
3. The user config: `$XDG_CONFIG_HOME/soloctl/soloctl.toml`, by default
   `~/.config/soloctl/soloctl.toml`.
4. None: defaults (library `./library`, no operator actor).

A relative `library_root` is relative to the directory holding the file.
`--library` on any command still overrides it.

For live use, put the configuration in the user config:

```toml
# ~/.config/soloctl/soloctl.toml
library_root = "/home/you/soloctl-library"
operator_actor_id = "act_…"            # the actor ID you were issued; soloctl never makes one
manual_verification_required = false   # true: scripts run only after `lib confirm`
```

Every record-writing command (import, compile, verify, tag and collection
changes, every `lib` change, `manifest build`, `reindex`) refuses until
`operator_actor_id` is set. Read-only commands and dry runs don't need it.

## 3. Verification tools

`soloctl verify` runs each language's checks. A missing **required** tool
makes the verdict `inconclusive`, and `lib approve` refuses inconclusive
results. On Ubuntu 24.04:

| Language | Required | Optional (advisory check) |
|---|---|---|
| Bash | `bash`, `shellcheck` (`sudo apt install shellcheck`) | |
| PowerShell | `pwsh` 7.4+ (`sudo snap install powershell --classic`) | the PSScriptAnalyzer module (`pwsh -Command "Install-Module PSScriptAnalyzer -Scope CurrentUser"`) |
| Python | nothing beyond soloctl | `ruff` (`uv tool install ruff`) |
| SQL | nothing beyond soloctl | `sqlfluff` (`uv tool install sqlfluff`) |
| Prompts, runbooks | nothing | |

`soloctl doctor` reads this from the emitters' own verification plans, so
the table can't drift from what `verify` actually runs.

## 4. `soloctl doctor`

```bash
soloctl doctor
soloctl doctor --json
soloctl doctor --library /path/to/another/library
```

A read-only preflight. It writes nothing and needs no actor. Each check is
`ok`, `warn` (soloctl works, but something is degraded or owed) or `FAIL`
(soloctl can't do its job here), with what to do next:

| Area | Checks |
|---|---|
| `config` | Which `soloctl.toml` applies and how it was found; a warning when none is found |
| `actor` | `operator_actor_id` is set (fail if not) |
| `policy` | What `manual_verification_required` means for publishing |
| `tools` | Per enabled language: required tools present (warn if not, naming what `approve` will refuse), optional ones noted; `pwsh` must be 7.4+ |
| `library` | The full layout exists and `instance.json` is valid (fail otherwise, pointing at `soloctl init`) |
| `manifest`, `index` | `manifest.json` / `index.json` are current (warn if stale or missing) |
| `records` | The folders match the records (`lib reproject --dry-run` has nothing to do) |
| `publication` | No approved script is owed a publication (`lib publish --all --dry-run`), and none has a withdrawn one |
| `ledger` | Every ledger line reads as a v1 entry |

When the library is missing or incomplete, the record checks are skipped.
Exit 0 means ready (warnings allowed), 1 means a check failed.

## 5. First run

```bash
soloctl init                    # creates or upgrades the configured library
soloctl doctor                  # fix every FAIL; read every warn
soloctl import ~/Downloads/chatgpt-export.zip
soloctl compile <transcript>    # drafts
soloctl verify scripts/<name>   # after filling in `verify-with:`
soloctl lib approve scripts/<name>
soloctl log                     # what happened
```

## 6. Looking after the library

- The S2-1 records under `canonical/artifact-compiler/` and the ledger
  under `ledger/` are the authority. `approved/`, `manifest.json` and
  `index.json` are rebuilt from them. Back up the whole library directory;
  never edit records or ledger lines by hand.
- After an interrupted command, `soloctl doctor` shows what is owed, and
  `soloctl lib reproject` finishes it.
