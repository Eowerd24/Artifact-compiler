"""`soloctl doctor` (docs/soloctl-live.md): the read-only preflight."""
from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import TEST_ACTOR
from soloctl import cli
from soloctl.approval import approve_artifact
from soloctl.artifact_port import SoloctlArtifactPort
from soloctl.compiler.compile import compile_transcript
from soloctl.config import SoloctlConfig
from soloctl.doctor import REPRESENTATIVE_REFS, run_doctor
from soloctl.emitters.base import PLACEHOLDER
from soloctl.emitters.registry import BUILTIN_EMITTERS
from soloctl.library.paths import LibraryPaths
from soloctl.library.repository import init_library
from soloctl.verification.service import plan_for, verify_artifact

POLYGLOT = Path(__file__).parent / "fixtures" / "transcript-polyglot.md"
TS = "2026-10-19T12:00:00.000+00:00"
PY = "scripts/disk_audit_python.py"
ALL_TOOLS = ("bash", "shellcheck", "pwsh", "ruff", "sqlfluff")


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------
def fake_which(*present: str):
    return lambda tool: f"/fake/{tool}" if tool in present else None


def fake_run(stdout: str = "PowerShell 7.4.6\n"):
    def run(argv, **kwargs):
        assert argv[1:] == ["--version"]
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
    return run


def write_config(tmp_path: Path, library: Path, *, actor: bool = True,
                 auto: bool = True) -> None:
    text = f'library_root = "{library}"\n'
    if actor:
        text += f'operator_actor_id = "{TEST_ACTOR}"\n'
    if auto:
        text += "manual_verification_required = false\n"
    (tmp_path / "soloctl.toml").write_text(text, encoding="utf-8")


@pytest.fixture
def bindir(tmp_path, monkeypatch) -> Path:
    """Real (fake) tools on an isolated PATH, so `soloctl verify` passes."""
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d))
    for name in ("bash", "shellcheck"):
        tool = d / name
        tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tool.chmod(0o755)
    return d


@pytest.fixture
def live(tmp_path, bindir, monkeypatch) -> SoloctlConfig:
    """A ready library: initialized, configured in ./soloctl.toml with an
    actor and approval-publishes, one approved (and published) script, the
    manifest and index current."""
    monkeypatch.chdir(tmp_path)
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=TEST_ACTOR,
                           manual_verification_required=False)
    write_config(tmp_path, config.library_root)
    init_library(config)
    compile_transcript(config, POLYGLOT, compiled_at=TS)
    path = LibraryPaths(config.library_root).drafts / PY
    path.write_text(path.read_text().replace(f"verify-with: {PLACEHOLDER}", "verify-with: run"))
    verify_artifact(config, PY, verified_at=TS)
    assert approve_artifact(config, PY).publication_id
    from soloctl.catalog import build_index
    build_index(config)
    return config


def doctor(**kw):
    kw.setdefault("which", fake_which(*ALL_TOOLS))
    kw.setdefault("run", fake_run())
    return run_doctor(**kw)


def by_area(report, area: str):
    return [c for c in report.checks if c.area == area]


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


# --------------------------------------------------------------------------
# A ready library
# --------------------------------------------------------------------------
def test_a_ready_library_has_no_failures_or_warnings(live):
    report = doctor()
    assert report.failed == () and report.warnings == (), report.checks
    assert report.config_origin == "cwd" and report.library_root == live.library_root
    areas = {c.area for c in report.checks}
    assert areas == {"config", "actor", "policy", "tools", "library", "manifest", "index",
                     "records", "publication", "ledger"}
    (pub,) = by_area(report, "publication")
    assert pub.summary == "nothing owed (1 published)"


def test_doctor_writes_nothing(live, tmp_path):
    before = tree(tmp_path)
    doctor()
    run_doctor()                      # real which/run too
    assert tree(tmp_path) == before


def test_doctor_needs_no_actor(live, tmp_path):
    write_config(tmp_path, live.library_root, actor=False)
    report = doctor()
    (actor,) = by_area(report, "actor")
    assert actor.status == "fail" and "never generates one" in actor.hint
    assert by_area(report, "ledger")[0].status == "ok"     # everything else still ran


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
def test_no_config_anywhere_is_a_warning(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (config,) = by_area(doctor(), "config")
    assert config.status == "warn" and "~/.config/soloctl/soloctl.toml" in config.hint


def test_the_user_config_is_reported(tmp_path, monkeypatch, _no_user_config):
    monkeypatch.chdir(tmp_path)
    user = _no_user_config / "soloctl" / "soloctl.toml"
    user.parent.mkdir(parents=True)
    user.write_text(f'library_root = "{tmp_path / "lib"}"\n', encoding="utf-8")
    report = doctor()
    assert (report.config_path, report.config_origin) == (user, "user")
    assert by_area(report, "config")[0].status == "ok"


def test_a_broken_config_is_one_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "soloctl.toml").write_text("not toml [\n", encoding="utf-8")
    report = doctor()
    (only,) = report.checks
    assert (only.area, only.status) == ("config", "fail")


def test_library_option_overrides_the_config(live, tmp_path):
    report = doctor(library=tmp_path / "other")
    assert report.library_root == (tmp_path / "other").resolve()
    assert by_area(report, "library")[0].status == "fail"


def test_policy_is_reported(live, tmp_path):
    write_config(tmp_path, live.library_root, auto=False)
    (policy,) = by_area(doctor(), "policy")
    assert "after `lib confirm`" in policy.summary


# --------------------------------------------------------------------------
# Tools, from the emitters' own plans
# --------------------------------------------------------------------------
def test_every_builtin_emitter_has_a_representative_ref():
    assert set(REPRESENTATIVE_REFS) == set(BUILTIN_EMITTERS)
    for name, ref in REPRESENTATIVE_REFS.items():
        assert plan_for(ref, "")[0].name == name


def test_a_missing_required_tool_warns_for_that_language(live):
    tools = {c.summary.split(":")[0]: c for c in by_area(
        doctor(which=fake_which("bash", "pwsh", "ruff", "sqlfluff")), "tools")}
    assert tools["bash"].status == "warn" and "shellcheck" in tools["bash"].hint
    assert "lib approve` refuses" in tools["bash"].hint
    assert {n for n, c in tools.items() if c.status == "warn"} == {"bash"}


def test_a_missing_optional_tool_is_fine(live):
    tools = {c.summary.split(":")[0]: c for c in by_area(
        doctor(which=fake_which("bash", "shellcheck", "pwsh")), "tools")}
    assert tools["python"].status == "ok" and "ruff" in tools["python"].hint
    assert tools["sql"].status == "ok" and "sqlfluff" in tools["sql"].hint


@pytest.mark.parametrize("stdout, text", [
    ("PowerShell 7.2.1\n", "older than 7.4"),
    ("garbage\n", "unreadable"),
])
def test_pwsh_must_be_7_4_or_newer(live, stdout, text):
    tools = {c.summary.split(":")[0]: c for c in by_area(doctor(run=fake_run(stdout)), "tools")}
    assert tools["powershell"].status == "warn" and text in tools["powershell"].summary


def test_pwsh_version_is_probed_once(live):
    calls = []
    run = fake_run()

    def counting(argv, **kw):
        calls.append(argv)
        return run(argv, **kw)
    doctor(run=counting)
    assert len(calls) == 1


def test_only_enabled_languages_are_checked(live, tmp_path):
    (tmp_path / "soloctl.toml").write_text(
        (tmp_path / "soloctl.toml").read_text() + 'enabled_emitters = ["python"]\n')
    tools = by_area(doctor(which=fake_which()), "tools")
    assert [c.summary.split(":")[0] for c in tools] == ["python"]


# --------------------------------------------------------------------------
# The library and its records
# --------------------------------------------------------------------------
def test_no_library_fails_and_skips_the_rest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_config(tmp_path, tmp_path / "nowhere")
    report = doctor()
    (lib,) = by_area(report, "library")
    assert lib.status == "fail" and "soloctl init" in lib.hint
    assert not by_area(report, "manifest") and not by_area(report, "ledger")


def test_a_partial_layout_points_at_init(live):
    (LibraryPaths(live.library_root).root / "artifacts" / "revoked" / "scripts").rmdir()
    (lib,) = by_area(doctor(), "library")
    assert lib.status == "fail" and "revoked/scripts" in lib.summary


def test_a_missing_instance_id_fails(live):
    LibraryPaths(live.library_root).instance_file.unlink()
    report = doctor()
    assert by_area(report, "library")[-1].status == "fail"
    assert not by_area(report, "ledger")


def test_stale_and_missing_derived_files_warn(live):
    paths = LibraryPaths(live.library_root)
    paths.manifest_file.write_text("{}\n")
    paths.index_file.unlink()
    report = doctor()
    (manifest,) = by_area(report, "manifest")
    (index,) = by_area(report, "index")
    assert manifest.status == "warn" and "stale" in manifest.summary
    assert "manifest build" in manifest.hint
    assert index.status == "warn" and "missing" in index.summary and "reindex" in index.hint


def test_owed_projection_changes_warn(live):
    (LibraryPaths(live.library_root).approved / PY).unlink()
    (records,) = by_area(doctor(), "records")
    assert records.status == "warn" and "lib reproject" in records.hint


def test_unexplained_files_fail(live):
    (LibraryPaths(live.library_root).approved / "scripts" / "stray.sh").write_text("echo\n")
    report = doctor()
    assert by_area(report, "records")[0].status == "fail"
    assert by_area(report, "manifest")[0].status == "fail"


def test_an_owed_publication_warns(tmp_path, bindir, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=TEST_ACTOR)
    init_library(config)
    compile_transcript(config, POLYGLOT, compiled_at=TS)
    path = LibraryPaths(config.library_root).drafts / PY
    path.write_text(path.read_text().replace(f"verify-with: {PLACEHOLDER}", "verify-with: run"))
    verify_artifact(config, PY, verified_at=TS)
    approve_artifact(config, PY)                         # manual policy: not published
    write_config(tmp_path, config.library_root, auto=True)
    (pub,) = by_area(doctor(), "publication")
    assert pub.status == "warn" and PY in pub.summary and "lib publish --all" in pub.hint


def test_a_withdrawn_publication_warns(live):
    port = SoloctlArtifactPort(live.library_root)
    (pub_file,) = (LibraryPaths(live.library_root).root / "canonical" / "artifact-compiler"
                   / "publications").glob("*.json")
    result = port.withdraw_publication({
        "publication_id": json.loads(pub_file.read_text())["id"], "created_by": TEST_ACTOR,
        "idempotency_key": "test:withdraw", "reason": "test"})
    assert result.ok
    pubs = by_area(doctor(), "publication")
    assert [p.status for p in pubs] == ["warn"]
    assert "permanently unpublishable" in pubs[0].summary


def test_an_unreadable_ledger_line_fails(live):
    ledger = LibraryPaths(live.library_root).ledger_dir
    ledger.mkdir(exist_ok=True)
    (ledger / "2026-12.jsonl").write_text("not json\n")
    (check,) = by_area(doctor(), "ledger")
    assert check.status == "fail" and "2026-12.jsonl:1" in check.summary


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def test_cli_ready_exits_0(live, bindir):
    for name in ("pwsh",):
        tool = bindir / name
        tool.write_text("#!/bin/sh\necho 'PowerShell 7.4.6'\n", encoding="utf-8")
        tool.chmod(0o755)
    r = CliRunner().invoke(cli.app, ["doctor"])
    assert r.exit_code == 0, r.output
    assert "ready: 0 failed" in r.output and "config: " in r.output


def test_cli_failure_exits_1_with_hints(live, tmp_path):
    write_config(tmp_path, live.library_root, actor=False)
    r = CliRunner().invoke(cli.app, ["doctor"])
    assert r.exit_code == 1
    assert "FAIL  actor" in r.output and "→ add operator_actor_id" in r.output
    assert "not ready: 1 failed" in r.output


def test_cli_json(live):
    r = CliRunner().invoke(cli.app, ["doctor", "--json"])
    doc = json.loads(r.output)
    assert doc["library_root"] == str(live.library_root)
    assert doc["config_origin"] == "cwd"
    assert {"area", "status", "summary", "hint"} == set(doc["checks"][0])
    assert doc["failed"] == 0
