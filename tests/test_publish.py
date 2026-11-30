"""`soloctl lib publish` (docs/soloctl-publish.md): publish approved
runnable scripts that the current policy makes eligible but that were never
published, chiefly after manual_verification_required changes from true to
false. There is no `lib unpublish` (the store never re-publishes a
withdrawn revision; `lib revoke` stops a script).

External tools are faked on an isolated PATH, as in test_manifest.py."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import TEST_ACTOR
from soloctl import catalog, cli, services
from soloctl.approval import (
    PUBLISH_SKIP_REASONS, approve_artifact, confirm_artifact, publish_artifacts,
    revoke_artifact, skip_hint,
)
from soloctl.artifact_port import SoloctlArtifactPort
from soloctl.compiler.compile import compile_transcript
from soloctl.config import SoloctlConfig
from soloctl.emitters.base import PLACEHOLDER
from soloctl.errors import (
    ApprovalStateError, MissingOperatorActorError, ProjectionMismatchError,
    RecordStateError, UnknownArtifactError, UnsupportedApprovalKindError,
)
from soloctl.library.manifest import REASON_CODES
from soloctl.library.paths import LibraryPaths
from soloctl.library.repository import init_library
from soloctl.verification.service import verify_artifact
from ucc_contracts.ports import EligibilityRequest

POLYGLOT = Path(__file__).parent / "fixtures" / "transcript-polyglot.md"
TS = "2026-10-19T12:00:00.000+00:00"
PY, SH, SQL, PS1 = ("scripts/disk_audit_python.py", "scripts/disk-audit.sh",
                    "scripts/largest-tables.sql", "scripts/disk-audit-powershell.ps1")
PROMPT = "prompts/summarize-audit.md"


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------
@pytest.fixture
def bindir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d))
    for name in ("bash", "shellcheck", "pwsh"):
        tool = d / name
        tool.write_text("#!/bin/sh\nPATH=/usr/bin:/bin\nexit 0\n", encoding="utf-8")
        tool.chmod(0o755)
    return d


@pytest.fixture
def cfg(tmp_path, bindir, operator_toml) -> SoloctlConfig:
    """manual_verification_required = true (the default), drafts compiled
    through the unaudited core so the ledger starts empty."""
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=TEST_ACTOR)
    init_library(config)
    compile_transcript(config, POLYGLOT, compiled_at=TS)
    return config


@pytest.fixture
def auto(cfg) -> SoloctlConfig:
    """The same library after the operator sets manual_verification_required = false."""
    return replace(cfg, manual_verification_required=False)


def lib(cfg: SoloctlConfig) -> LibraryPaths:
    return LibraryPaths(cfg.library_root)


def approve(cfg: SoloctlConfig, ref: str):
    path = lib(cfg).drafts / ref
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace(f"verify-with: {PLACEHOLDER}", "verify-with: run it"),
                    encoding="utf-8")
    verify_artifact(cfg, ref, verified_at=TS)
    return approve_artifact(cfg, ref)


def publications(cfg: SoloctlConfig) -> list[dict]:
    folder = lib(cfg).root / "canonical" / "artifact-compiler" / "publications"
    return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def entry(cfg: SoloctlConfig, ref: str) -> dict:
    doc = json.loads(lib(cfg).manifest_file.read_text(encoding="utf-8"))
    (found,) = [a for a in doc["artifacts"] if a["ref"] == ref]
    return found


def ledger(cfg: SoloctlConfig) -> list[dict]:
    d = lib(cfg).ledger_dir
    return [json.loads(x) for f in sorted(d.glob("*.jsonl")) if d.is_dir()
            for x in f.read_text(encoding="utf-8").splitlines() if x]


def ucc(cfg: SoloctlConfig) -> list[dict]:
    path = lib(cfg).ucc_events_file
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x] if (
        path.is_file()) else []


def eligible(cfg: SoloctlConfig, ref: str) -> bool:
    item = entry(cfg, ref)
    return SoloctlArtifactPort(cfg.library_root).verify_execution_eligibility(
        EligibilityRequest(revision_id=item["revision_id"], content_hash=item["content_hash"],
                           channel="execution", entrypoint=ref)).eligible


def unpublished_under_auto(cfg: SoloctlConfig, *refs: str) -> None:
    """Approve under manual verification (nothing published), the state
    the policy change leaves behind."""
    for ref in refs:
        assert approve(cfg, ref).publication_id is None
    assert publications(cfg) == []


def withdraw(cfg: SoloctlConfig, publication_id: str) -> None:
    result = SoloctlArtifactPort(cfg.library_root).withdraw_publication({
        "publication_id": publication_id, "created_by": TEST_ACTOR,
        "idempotency_key": f"test:withdraw:{publication_id}", "reason": "test"})
    assert result.ok, result.message


# --------------------------------------------------------------------------
# The gap it closes: true -> false leaves approved scripts unpublished
# --------------------------------------------------------------------------
def test_the_policy_change_leaves_scripts_not_published(cfg, auto):
    unpublished_under_auto(cfg, PY)
    catalog.build_manifest(auto)
    assert entry(auto, PY)["not_runnable_reasons"] == ["not-published"]


def test_publish_all_publishes_them_and_the_manifest_says_runnable(cfg, auto):
    unpublished_under_auto(cfg, PY, SH, PS1)
    out = publish_artifacts(auto, None)
    assert [i.ref for i in out.published] == sorted([PS1, SH, PY])
    assert all(i.publication_id and i.publication_id.startswith("pub_")
               for i in out.published)
    pubs = publications(auto)
    assert {p["id"] for p in pubs} == {i.publication_id for i in out.published}
    assert {p["publication_state"] for p in pubs} == {"published"}
    assert {p["revision_id"] for p in pubs} == {i.revision_id for i in out.published}
    assert out.manifest is not None and out.manifest.written
    for ref in (PY, SH, PS1):
        assert entry(auto, ref)["runnable"] is True
        assert entry(auto, ref)["publication"]["id"] in {p["id"] for p in pubs}
        assert eligible(auto, ref)


def test_publish_one_names_just_that_script(cfg, auto):
    unpublished_under_auto(cfg, PY, SH)
    out = publish_artifacts(auto, PY)
    (item,) = out.items
    assert (item.ref, item.action, item.label) == (PY, "publish", "approved-unverified")
    assert [p["revision_id"] for p in publications(auto)] == [item.revision_id]
    catalog.build_manifest(auto)
    assert entry(auto, SH)["not_runnable_reasons"] == ["not-published"]


def test_a_path_in_the_library_works_as_the_argument(cfg, auto):
    out = approve(cfg, PY)
    (item,) = publish_artifacts(auto, str(out.projection)).items
    assert item.ref == PY and item.action == "publish"


def test_projections_are_not_touched(cfg, auto):
    unpublished_under_auto(cfg, PY)
    before = {k: v for k, v in tree(lib(cfg).root).items() if k.startswith("artifacts/")}
    publish_artifacts(auto, None)
    after = {k: v for k, v in tree(lib(cfg).root).items() if k.startswith("artifacts/")}
    assert after == before


# --------------------------------------------------------------------------
# Idempotency: one publication per revision, shared with approve/confirm
# --------------------------------------------------------------------------
def test_a_second_run_writes_nothing(cfg, auto):
    unpublished_under_auto(cfg, PY)
    publish_artifacts(auto, None)
    before = tree(lib(cfg).root)
    out = publish_artifacts(auto, None)
    assert out.published == () and out.manifest is None
    assert [i.action for i in out.items if i.ref == PY] == ["already-published"]
    assert tree(lib(cfg).root) == before
    (one,) = publish_artifacts(auto, PY).items
    assert one.action == "already-published" and tree(lib(cfg).root) == before


def test_already_published_reports_the_live_publication(cfg, auto):
    out = approve(auto, PY)                      # approve publishes under auto
    (item,) = publish_artifacts(auto, PY).items
    assert item.action == "already-published"
    assert item.publication_id == out.publication_id


def test_confirm_after_publish_reuses_the_same_publication(cfg, auto):
    unpublished_under_auto(cfg, PY)
    (item,) = publish_artifacts(auto, PY).published
    confirmed = confirm_artifact(cfg, PY)        # back under manual verification
    assert confirmed.publication_id == item.publication_id
    assert len(publications(cfg)) == 1


def test_revoke_withdraws_what_publish_published(cfg, auto):
    unpublished_under_auto(cfg, PY)
    (item,) = publish_artifacts(auto, PY).published
    out = revoke_artifact(auto, PY, reason="retired")
    assert out.withdrawn_publication_id == item.publication_id
    assert [p["publication_state"] for p in publications(auto)] == ["withdrawn"]


# --------------------------------------------------------------------------
# What it won't publish
# --------------------------------------------------------------------------
def test_sql_is_refused_by_name_and_skipped_by_all(cfg, auto):
    approve(auto, SQL)
    before = tree(lib(cfg).root)
    with pytest.raises(ApprovalStateError, match="SQL is never published"):
        publish_artifacts(auto, SQL)
    assert tree(lib(cfg).root) == before
    (item,) = publish_artifacts(auto, None).items
    assert (item.ref, item.action, item.reason) == (SQL, "skip", "language-not-runnable")
    assert tree(lib(cfg).root) == before


def test_manual_verification_still_required_points_at_confirm(cfg):
    approve(cfg, PY)
    before = tree(lib(cfg).root)
    with pytest.raises(ApprovalStateError, match="lib confirm"):
        publish_artifacts(cfg, PY)
    (item,) = publish_artifacts(cfg, None).items
    assert (item.action, item.reason) == ("skip", "manual-verification-required")
    assert tree(lib(cfg).root) == before


def test_manually_verified_scripts_count_under_manual_verification(cfg):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)                    # confirm publishes it
    (item,) = publish_artifacts(cfg, None).items
    assert (item.action, item.label) == ("already-published", "approved-verified")


def test_a_withdrawn_publication_is_never_retried(cfg, auto):
    out = approve(auto, PY)
    withdraw(auto, out.publication_id)
    before = tree(lib(cfg).root)
    with pytest.raises(ApprovalStateError, match="never publishes a withdrawn revision"):
        publish_artifacts(auto, PY)
    (item,) = publish_artifacts(auto, None).items
    assert (item.action, item.reason) == ("skip", "publication-withdrawn")
    assert tree(lib(cfg).root) == before


def test_all_skips_a_missing_projection(cfg, auto):
    out = approve(cfg, PY)
    out.projection.unlink()
    before = tree(lib(cfg).root)
    (item,) = publish_artifacts(auto, None).items
    assert (item.action, item.reason) == ("skip", "projection-mismatch")
    assert tree(lib(cfg).root) == before


def test_records_ahead_of_the_projection_are_refused(cfg, auto):
    """An interrupted confirm: the records say approved-verified, the file
    still says approved-unverified. Reproject first."""
    out = approve(cfg, PY)
    port = SoloctlArtifactPort(cfg.library_root)
    port.records.record_verification({
        "revision_id": out.revision_id, "created_by": TEST_ACTOR,
        "verification_state": "passed",
        "evidence": {"soloctl": {"scope": "manual", "ref": PY}},
        "reason": "test: confirm interrupted before the projection"})
    before = tree(lib(cfg).root)
    with pytest.raises(ApprovalStateError, match="lib reproject"):
        publish_artifacts(auto, PY)
    (item,) = publish_artifacts(auto, None).items
    assert (item.action, item.reason) == ("skip", "projection-mismatch")
    assert tree(lib(cfg).root) == before


def test_an_interrupted_revoke_is_refused(cfg, auto):
    """The records say revoked, the file is still in approved/."""
    out = approve(cfg, PY)
    result = SoloctlArtifactPort(cfg.library_root).approve_revision({
        "revision_id": out.revision_id, "created_by": TEST_ACTOR,
        "idempotency_key": "test:revoke", "approval_state": "revoked",
        "reason": "test: revoke interrupted before the move"})
    assert result.ok, result.message
    with pytest.raises(ApprovalStateError, match="the records say revoked"):
        publish_artifacts(auto, PY)
    assert publications(auto) == []


def test_an_edited_projection_is_refused(cfg, auto):
    out = approve(cfg, PY)
    out.projection.write_text(out.projection.read_text() + "# edited\n")
    with pytest.raises(ProjectionMismatchError):
        publish_artifacts(auto, PY)
    assert publications(auto) == []


@pytest.mark.parametrize("setup, ref, error, text", [
    (lambda c: None, PY, ApprovalStateError, "is a draft"),
    (lambda c: None, "scripts/nope.py", UnknownArtifactError, "no artifact"),
    (lambda c: None, PROMPT, UnsupportedApprovalKindError, "stay drafts"),
    (lambda c: (approve(c, PY), revoke_artifact(c, PY, reason="x")), PY,
     ApprovalStateError, "acts only on approved"),
])
def test_only_approved_scripts_can_be_named(cfg, auto, setup, ref, error, text):
    setup(cfg)
    before = tree(lib(cfg).root)
    with pytest.raises(error, match=text):
        publish_artifacts(auto, ref)
    assert tree(lib(cfg).root) == before


def test_all_with_nothing_approved_is_an_empty_no_op(cfg, auto):
    before = tree(lib(cfg).root)
    out = publish_artifacts(auto, None)
    assert out.items == () and out.manifest is None
    assert tree(lib(cfg).root) == before


def test_all_refuses_when_the_records_cant_explain_approved(cfg, auto):
    unpublished_under_auto(cfg, PY)
    (lib(cfg).approved / "scripts" / "stray.sh").write_text("echo\n")
    with pytest.raises(ProjectionMismatchError):
        publish_artifacts(auto, None)
    assert publications(auto) == []


def test_all_plans_everything_before_publishing(cfg, auto, monkeypatch):
    """A failure while reading comes before the first publication."""
    import soloctl.approval as approval_mod
    unpublished_under_auto(cfg, PY, SH)
    real = approval_mod._publish_plan
    seen: list[str] = []

    def flaky(config, store, ref, revision_id, label, *, matches):
        seen.append(ref)
        if len(seen) == 2:
            raise RecordStateError("simulated read failure")
        return real(config, store, ref, revision_id, label, matches=matches)
    monkeypatch.setattr(approval_mod, "_publish_plan", flaky)
    with pytest.raises(RecordStateError):
        publish_artifacts(auto, None)
    assert publications(auto) == []


# --------------------------------------------------------------------------
# Dry run and the actor
# --------------------------------------------------------------------------
def test_dry_run_writes_nothing_and_needs_no_actor(cfg, auto):
    unpublished_under_auto(cfg, PY, SQL)
    before = tree(lib(cfg).root)
    out = publish_artifacts(replace(auto, operator_actor_id=None), None, dry_run=True)
    assert out.dry_run and out.manifest is None
    assert [(i.ref, i.action) for i in out.items] == [(PY, "publish"), (SQL, "skip")]
    assert all(i.publication_id is None for i in out.items)
    assert tree(lib(cfg).root) == before


def test_publishing_needs_the_actor(cfg, auto):
    unpublished_under_auto(cfg, PY)
    with pytest.raises(MissingOperatorActorError):
        publish_artifacts(replace(auto, operator_actor_id=None), None)
    assert publications(auto) == []


def test_every_skip_reason_has_a_hint():
    for reason in PUBLISH_SKIP_REASONS:
        assert skip_hint(reason)
    # The reasons the manifest also uses mean the same thing there.
    assert {"language-not-runnable", "manual-verification-required",
            "projection-mismatch"} <= set(REASON_CODES)


# --------------------------------------------------------------------------
# The ledger (docs/soloctl-ledger-v1.md §3: lib.publish, port events)
# --------------------------------------------------------------------------
def test_one_lib_publish_line_linking_the_port_events(cfg, auto):
    unpublished_under_auto(cfg, PY, SH, SQL)
    before = len(ledger(cfg))
    out = services.perform_publish(auto, None)
    (line,) = ledger(cfg)[before:]
    assert line["action"] == "lib.publish" and line["status"] == "ok"
    assert line["target"] == "library" and "exit" not in line
    assert line["params"] == {"all": True, "published": 2, "already_published": 0,
                              "skipped": {"language-not-runnable": 1},
                              "manifest_rebuilt": True}
    assert line["artifacts"] == [i.ref for i in out.published]
    assert line["links"]["publication_ids"] == [i.publication_id for i in out.published]
    published_events = [e for e in ucc(cfg) if e["event_type"] == "artifact.revision_published"]
    assert line["links"]["event_ids"] == [e["event_id"] for e in published_events]
    assert {e["subject"]["id"] for e in published_events} == {
        i.publication_id for i in out.published}


def test_a_mixed_run_counts_each_outcome_and_links_only_new_events(cfg, auto):
    unpublished_under_auto(cfg, PY)
    already = approve(auto, SH)                  # approve publishes under auto
    approve(auto, SQL)
    events_before = len(ucc(cfg))
    out = services.perform_publish(auto, None)
    line = ledger(cfg)[-1]
    assert line["params"] == {"all": True, "published": 1, "already_published": 1,
                              "skipped": {"language-not-runnable": 1},
                              "manifest_rebuilt": True}
    assert line["artifacts"] == [PY]
    (sh,) = [i for i in out.items if i.ref == SH]
    assert sh.publication_id == already.publication_id
    new_events = ucc(cfg)[events_before:]
    port_events = [e["event_id"] for e in new_events
                   if e["event_type"] == "artifact.revision_published"]
    assert line["links"]["event_ids"] == port_events and len(port_events) == 1
    assert len(publications(cfg)) == 2


def test_publishing_one_targets_the_artifact(cfg, auto):
    unpublished_under_auto(cfg, PY)
    (item,) = services.perform_publish(auto, PY).published
    line = ledger(cfg)[-1]
    assert line["target"] == f"artifact:{PY}"
    assert line["links"]["revision_id"] == item.revision_id
    assert line["links"]["publication_id"] == item.publication_id
    assert line["params"]["all"] is False and line["params"]["published"] == 1


def test_no_op_and_dry_run_write_no_line(cfg, auto):
    unpublished_under_auto(cfg, PY)
    before = tree(lib(cfg).root)
    services.perform_publish(replace(auto, operator_actor_id=None), None, dry_run=True)
    assert tree(lib(cfg).root) == before
    services.perform_publish(auto, None)
    after = tree(lib(cfg).root)
    services.perform_publish(auto, None)
    services.perform_publish(auto, PY)
    assert tree(lib(cfg).root) == after


def test_a_refusal_is_denied(cfg):
    approve(cfg, PY)
    before = len(ledger(cfg))
    with pytest.raises(ApprovalStateError):
        services.perform_publish(cfg, PY)
    (line,) = ledger(cfg)[before:]
    assert (line["action"], line["status"], line["exit"]) == ("lib.publish", "denied", 1)
    assert line["target"] == f"artifact:{PY}"
    assert line["params"] == {"all": False, "refusal": "ApprovalStateError"}


def test_an_argument_refusal_writes_nothing(cfg, auto):
    before = tree(lib(cfg).root)
    with pytest.raises(UnsupportedApprovalKindError):
        services.perform_publish(auto, PROMPT)
    assert tree(lib(cfg).root) == before


def test_manifest_not_rebuilt_is_partial(cfg, auto, monkeypatch):
    unpublished_under_auto(cfg, PY)

    def broken(config):
        raise RecordStateError("simulated")
    monkeypatch.setattr(catalog, "render_manifest", broken)
    out = services.perform_publish(auto, None)
    assert out.published and not out.manifest.written
    line = ledger(cfg)[-1]
    assert (line["status"], line["exit"]) == ("partial", cli.EXIT_MANIFEST_NOT_REBUILT)
    assert line["params"]["manifest_rebuilt"] is False


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def run(cfg: SoloctlConfig, *args: str, auto_policy: bool = True):
    toml = f'operator_actor_id = "{TEST_ACTOR}"\n'
    if auto_policy:
        toml += "manual_verification_required = false\n"
    Path("soloctl.toml").write_text(toml, encoding="utf-8")
    return CliRunner().invoke(cli.app, ["lib", "publish", *args,
                                        "--library", str(cfg.library_root)])


@pytest.mark.parametrize("args", [(), (PY, "--all")])
def test_cli_needs_exactly_one_of_artifact_or_all(cfg, args):
    r = run(cfg, *args)
    assert r.exit_code == 1 and "not both" in r.output


def test_cli_dry_run_then_publish(cfg):
    unpublished_under_auto(cfg, PY, SQL)
    r = run(cfg, "--all", "--dry-run")
    assert r.exit_code == 0, r.output
    assert "would publish 1 (dry run: nothing written)" in r.output
    assert f"would publish: {PY}" in r.output
    assert f"skipped: {SQL} — language-not-runnable" in r.output
    assert publications(cfg) == []
    r = run(cfg, "--all")
    assert r.exit_code == 0, r.output
    assert "published 1" in r.output and "-> pub_" in r.output
    assert "manifest:     rebuilt" in r.output
    r = run(cfg, PY)
    assert r.exit_code == 0 and "already published" in r.output
    assert "nothing to publish" in r.output


def test_cli_refusal_exits_1(cfg):
    approve(cfg, PY)
    r = run(cfg, PY, auto_policy=False)
    assert r.exit_code == 1 and "lib confirm" in r.output


def test_cli_exits_8_when_the_manifest_cannot_be_rebuilt(cfg, monkeypatch):
    unpublished_under_auto(cfg, PY)

    def broken(config):
        raise RecordStateError("simulated")
    monkeypatch.setattr(catalog, "render_manifest", broken)
    r = run(cfg, PY)
    assert r.exit_code == cli.EXIT_MANIFEST_NOT_REBUILT, r.output
    assert len(publications(cfg)) == 1
