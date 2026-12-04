"""`soloctl doctor`: a read-only preflight for live use (docs/soloctl-live.md).

It answers "is this soloctl ready to run against this library?" in one
place: which configuration applies, whether the operator actor is set, the
library's layout and instance ID, which verification tools each enabled
language needs (taken from the emitters' own verification plans, not a
copied table), whether manifest.json and index.json are current, whether
the folders match the records, whether any approved script is owed a
publication, and whether the ledger reads cleanly.

Writes nothing and needs no actor: every check reuses an existing read-only
path (`check_manifest`, `check_index`, `reproject --dry-run`, `publish
--dry-run`, the ledger reader). Each check is `ok`, `warn` (soloctl works,
but something is degraded or owed) or `fail` (soloctl can't do its job
here); the CLI exits 1 if any check failed.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from .config import ConfigOrigin, SoloctlConfig, load_config_with_origin
from .errors import SoloctlError
from .library.instance import load_instance_id
from .library.paths import LibraryPaths

__all__ = ["CheckStatus", "DoctorCheck", "DoctorReport", "REPRESENTATIVE_REFS",
           "PWSH_MIN", "run_doctor"]

CheckStatus = Literal["ok", "warn", "fail"]

# One ref per built-in emitter, used only to ask `plan_for` which checks
# that emitter's artifacts get (tests/test_doctor.py keeps it complete).
REPRESENTATIVE_REFS = {
    "bash": "scripts/example.sh",
    "python": "scripts/example.py",
    "powershell": "scripts/example.ps1",
    "sql": "scripts/example.sql",
    "prompt": "prompts/example.md",
    "runbook": "runbooks/example.md",
}
# The PowerShell emitter's checks use `pwsh -CommandWithArgs` (7.4+).
PWSH_MIN = (7, 4)
_VERSION_RX = re.compile(r"(\d+)\.(\d+)")

Which = Callable[[str], str | None]
Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class DoctorCheck:
    area: str
    status: CheckStatus
    summary: str
    hint: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"area": self.area, "status": self.status, "summary": self.summary,
                "hint": self.hint}


@dataclass(frozen=True)
class DoctorReport:
    config_path: Path | None
    config_origin: ConfigOrigin | None
    library_root: Path | None
    checks: tuple[DoctorCheck, ...] = field(default_factory=tuple)

    @property
    def failed(self) -> tuple[DoctorCheck, ...]:
        return tuple(c for c in self.checks if c.status == "fail")

    @property
    def warnings(self) -> tuple[DoctorCheck, ...]:
        return tuple(c for c in self.checks if c.status == "warn")

    def as_dict(self) -> dict[str, Any]:
        return {
            "config_path": str(self.config_path) if self.config_path else None,
            "config_origin": self.config_origin,
            "library_root": str(self.library_root) if self.library_root else None,
            "checks": [c.as_dict() for c in self.checks],
            "failed": len(self.failed), "warnings": len(self.warnings),
        }


def run_doctor(*, library: Path | None = None, base_dir: Path | None = None,
               which: Which = shutil.which, run: Run = subprocess.run) -> DoctorReport:
    """Run every check. `library` overrides the configured library root
    (the CLI's --library); `which`/`run` are injectable for tests."""
    try:
        config, path, origin = load_config_with_origin(base_dir=base_dir)
    except SoloctlError as exc:
        return DoctorReport(None, None, None, (DoctorCheck(
            "config", "fail", str(exc), "fix the configuration file, then re-run"),))
    if library is not None:
        config = replace(config, library_root=library.resolve())
    checks = [_config_check(path, origin), _actor_check(config, path),
              _policy_check(config)]
    checks += _tool_checks(config, which, run)
    library_checks, initialized = _library_checks(config)
    checks += library_checks
    if initialized:
        checks += _record_checks(config)
        checks.append(_ledger_check(config))
    return DoctorReport(path, origin, config.library_root, tuple(checks))


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
_ORIGIN_TEXT = {
    "env": "from $SOLOCTL_CONFIG", "cwd": "from the current directory",
    "user": "the user config", "explicit": "given explicitly",
}


def _config_check(path: Path | None, origin: ConfigOrigin) -> DoctorCheck:
    if path is None:
        return DoctorCheck(
            "config", "warn", "no soloctl.toml found; using defaults (library ./library)",
            "create ~/.config/soloctl/soloctl.toml (or set $SOLOCTL_CONFIG) so every "
            "directory uses the same library")
    return DoctorCheck("config", "ok", f"{path} ({_ORIGIN_TEXT[origin]})")


def _actor_check(config: SoloctlConfig, path: Path | None) -> DoctorCheck:
    if config.operator_actor_id is not None:
        return DoctorCheck("actor", "ok", f"operator_actor_id = {config.operator_actor_id}")
    where = path or "your soloctl.toml"
    return DoctorCheck(
        "actor", "fail",
        "no operator_actor_id: import, compile, verify, tag/collection changes and "
        "every `lib` change refuse until it is set",
        f'add operator_actor_id = "act_…" (the actor ID you were issued) to {where}; '
        f"soloctl never generates one")


def _policy_check(config: SoloctlConfig) -> DoctorCheck:
    if config.manual_verification_required:
        text = ("manual_verification_required = true: a script becomes runnable after "
                "`lib confirm`")
    else:
        text = ("manual_verification_required = false: `lib approve` publishes runnable "
                "scripts")
    return DoctorCheck("policy", "ok", text)


# ---------------------------------------------------------------------------
# Verification tools, per enabled language
# ---------------------------------------------------------------------------
def _tool_checks(config: SoloctlConfig, which: Which, run: Run) -> list[DoctorCheck]:
    from .verification.service import plan_for
    out = []
    seen: dict[str, tuple[bool, str]] = {}

    def probe(tool: str) -> tuple[bool, str]:
        if tool not in seen:
            seen[tool] = _tool_ok(tool, which, run)
        return seen[tool]

    for name in config.enabled_emitters:
        ref = REPRESENTATIVE_REFS.get(name)
        if ref is None:
            out.append(DoctorCheck("tools", "warn", f"{name}: no known verification plan"))
            continue
        _, plan = plan_for(ref, "")
        required = sorted({c.tool for c in plan.checks if c.tool and c.required})
        optional = sorted({c.tool for c in plan.checks if c.tool and not c.required}
                          - set(required))
        missing = [t for t in required if not probe(t)[0]]
        notes = [probe(t)[1] + ("" if t in required else " (optional)")
                 for t in required + optional]
        absent_optional = [t for t in optional if not probe(t)[0]]
        detail = "; ".join(n for n in notes if n) or "no external tools"
        if missing:
            out.append(DoctorCheck(
                "tools", "warn",
                f"{name}: {detail}",
                f"install {', '.join(missing)}: until then `soloctl verify` of {name} "
                f"artifacts is inconclusive, so `lib approve` refuses them"))
        elif absent_optional:
            out.append(DoctorCheck(
                "tools", "ok", f"{name}: {detail}",
                f"optional: {', '.join(absent_optional)} adds an advisory check"))
        else:
            out.append(DoctorCheck("tools", "ok", f"{name}: {detail}"))
    return out


def _tool_ok(tool: str, which: Which, run: Run) -> tuple[bool, str]:
    found = which(tool)
    if found is None:
        return False, f"{tool} missing"
    if tool != "pwsh":
        return True, f"{tool} found"
    try:
        result = run([found, "--version"], capture_output=True, text=True, timeout=20,
                     check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"pwsh found but `pwsh --version` failed ({exc})"
    match = _VERSION_RX.search(result.stdout or "")
    if match is None:
        return False, "pwsh found but its version is unreadable"
    version = (int(match.group(1)), int(match.group(2)))
    if version < PWSH_MIN:
        return False, (f"pwsh {version[0]}.{version[1]} is older than "
                       f"{PWSH_MIN[0]}.{PWSH_MIN[1]}")
    return True, f"pwsh {version[0]}.{version[1]} found"


# ---------------------------------------------------------------------------
# The library
# ---------------------------------------------------------------------------
def _library_checks(config: SoloctlConfig) -> tuple[list[DoctorCheck], bool]:
    paths = LibraryPaths(config.library_root)
    init_hint = f"run `soloctl init --library {paths.root}` (idempotent)"
    if not paths.root.is_dir():
        return [DoctorCheck("library", "fail", f"no library at {paths.root}", init_hint)], False
    missing = [d for d in paths.required_directories() if not d.is_dir()]
    if missing:
        names = ", ".join(str(d.relative_to(paths.root)) for d in missing[:4])
        more = f" and {len(missing) - 4} more" if len(missing) > 4 else ""
        return [DoctorCheck("library", "fail",
                            f"{paths.root} is missing {names}{more}", init_hint)], False
    checks = [DoctorCheck("library", "ok", f"{paths.root} has the full layout")]
    try:
        instance = load_instance_id(paths)
    except SoloctlError as exc:
        checks.append(DoctorCheck("library", "fail", str(exc)))
        return checks, False
    checks.append(DoctorCheck("library", "ok", f"instance ID {instance}"))
    return checks, True


def _record_checks(config: SoloctlConfig) -> list[DoctorCheck]:
    from .approval import publish_artifacts, reproject_library
    from .catalog import check_index, check_manifest
    out = []
    for name, check, build in (("manifest", check_manifest, "soloctl manifest build"),
                               ("index", check_index, "soloctl reindex")):
        try:
            result = check(config)
        except SoloctlError as exc:
            out.append(DoctorCheck(name, "fail", str(exc)))
            continue
        if result.up_to_date:
            out.append(DoctorCheck(name, "ok", f"{result.relative_path} is current"))
        else:
            state = "is stale" if result.present else "is missing"
            out.append(DoctorCheck(name, "warn", f"{result.relative_path} {state}",
                                   f"run `{build}`"))
    try:
        steps = reproject_library(config, dry_run=True).steps
    except SoloctlError as exc:
        out.append(DoctorCheck("records", "fail", str(exc)))
    else:
        if steps:
            out.append(DoctorCheck(
                "records", "warn", f"{len(steps)} projection change(s) owed to match the records",
                "run `soloctl lib reproject --dry-run`, then `soloctl lib reproject`"))
        else:
            out.append(DoctorCheck("records", "ok", "the folders match the records"))
    try:
        items = publish_artifacts(config, None, dry_run=True).items
    except SoloctlError as exc:
        out.append(DoctorCheck("publication", "fail", str(exc)))
        return out
    owed = [i.ref for i in items if i.action == "publish"]
    withdrawn = [i.ref for i in items if i.reason == "publication-withdrawn"]
    if owed:
        out.append(DoctorCheck(
            "publication", "warn",
            f"{len(owed)} approved script(s) eligible but not published: {', '.join(owed)}",
            "run `soloctl lib publish --all`"))
    if withdrawn:
        out.append(DoctorCheck(
            "publication", "warn",
            f"approved but permanently unpublishable (publication withdrawn): "
            f"{', '.join(withdrawn)}",
            "revoke them and approve a fresh compile"))
    if not owed and not withdrawn:
        live = sum(1 for i in items if i.action == "already-published")
        out.append(DoctorCheck("publication", "ok",
                               f"nothing owed ({live} published)"))
    return out


def _ledger_check(config: SoloctlConfig) -> DoctorCheck:
    from .ledger_log import read_ledger
    paths = LibraryPaths(config.library_root)
    try:
        entries = list(read_ledger(paths))
    except SoloctlError as exc:
        return DoctorCheck("ledger", "fail", str(exc),
                           "inspect that line by hand; soloctl never rewrites the ledger")
    files = len({e.file for e in entries})
    return DoctorCheck("ledger", "ok", f"{len(entries)} entries in {files} file(s) read cleanly")
