"""`soloctl lib list|search|show` (COMPILER_PLAN §4): read-only browsing
over the library as it is now (docs/soloctl-browse.md).

External tools are faked on an isolated PATH, as in test_manifest.py."""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from soloctl import cli
from soloctl import __version__
from soloctl.approval import approve_artifact, confirm_artifact, revoke_artifact
from soloctl.browse import list_artifacts, search_artifacts, show_artifact
from soloctl.compiler.compile import compile_transcript
from soloctl.config import SoloctlConfig
from soloctl.emitters.base import PLACEHOLDER
from soloctl.errors import (
    CatalogError, InvalidFilterError, ProjectionMismatchError, UnknownArtifactError,
)
from soloctl.library.collections import add_members, create_collection
from soloctl.library.headers import header_items
from soloctl.library.paths import LibraryPaths
from soloctl.library.query import (
    LANGUAGE_FILTERS, STATE_FILTERS, Filters, check_filters, check_terms, matches, select,
)
from soloctl.library.repository import init_library
from soloctl.library.tags import add_tags
from soloctl.verification.service import verify_artifact

POLYGLOT = Path(__file__).parent / "fixtures" / "transcript-polyglot.md"
TS = "2026-10-19T12:00:00.000+00:00"
ACTOR = "act_01JZ0000000000000000000000"
PY, SH, SQL, PS1 = ("scripts/disk_audit_python.py", "scripts/disk-audit.sh",
                    "scripts/largest-tables.sql", "scripts/disk-audit-powershell.ps1")
PROMPT, RUNBOOK = "prompts/summarize-audit.md", "runbooks/disk-full-runbook.md"
ALL = tuple(sorted((PROMPT, RUNBOOK, PS1, SH, PY, SQL)))


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------
@pytest.fixture
def tools(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    for name in ("bash", "shellcheck", "pwsh"):
        (d / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (d / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(d))
    return d


@pytest.fixture
def cfg(tmp_path, tools) -> SoloctlConfig:
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=ACTOR)
    init_library(config)
    compile_transcript(config, POLYGLOT, compiled_at=TS)
    return config


def lib(cfg: SoloctlConfig) -> LibraryPaths:
    return LibraryPaths(cfg.library_root)


def approve(cfg: SoloctlConfig, ref: str) -> None:
    path = lib(cfg).drafts / ref
    path.write_text(path.read_text(encoding="utf-8").replace(
        f"verify-with: {PLACEHOLDER}", "verify-with: run it"), encoding="utf-8")
    verify_artifact(cfg, ref, verified_at=TS)
    approve_artifact(cfg, ref)


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def refs(result) -> list[str]:
    return [e["ref"] for e in result.entries]


def _entry(**over) -> dict:
    base = {"ref": "scripts/disk-audit.sh", "kind": "scripts", "language": "bash",
            "state": "draft", "description": "Audit disk usage", "tags": ["disk"],
            "collections": ["kit"], "risk_flags": ["sudo"]}
    return {**base, **over}


# --------------------------------------------------------------------------
# Pure filtering (library/query.py)
# --------------------------------------------------------------------------
@pytest.mark.parametrize("filters", [
    Filters(kind="script"), Filters(language="shell"), Filters(state="revoked"),
    Filters(state="approve"), Filters(tag="Bad Tag"), Filters(collection="a/b"),
    Filters(risk=""), Filters(risk="  "),
])
def test_filters_that_can_never_match_are_refused(filters):
    with pytest.raises(InvalidFilterError):
        check_filters(filters)


def test_valid_filters_pass_unchanged():
    f = Filters("scripts", "bash", "approved", "disk", "kit", "sudo")
    assert check_filters(f) is f
    for state in STATE_FILTERS:
        check_filters(Filters(state=state))
    for language in LANGUAGE_FILTERS:
        check_filters(Filters(language=language))
    assert LANGUAGE_FILTERS == ("bash", "markdown", "powershell", "python", "sql")


def test_terms_are_case_folded_and_blank_terms_refused():
    assert check_terms(["Disk", " FLEET "]) == ("disk", "fleet")
    for bad in ([], [""], ["disk", "  "]):
        with pytest.raises(InvalidFilterError):
            check_terms(bad)


@pytest.mark.parametrize("field,good,bad", [
    ("kind", "scripts", "prompts"), ("language", "bash", "python"),
    ("state", "draft", "approved-verified"), ("tag", "disk", "linux"),
    ("collection", "kit", "other"), ("risk", "sudo", "curl-pipe-shell"),
])
def test_each_filter_selects_on_its_own_field(field, good, bad):
    entry = _entry()
    assert matches(entry, Filters(**{field: good}))
    assert not matches(entry, Filters(**{field: bad}))


def test_approved_state_filter_matches_both_approved_labels_only():
    f = Filters(state="approved")
    assert matches(_entry(state="approved-unverified"), f)
    assert matches(_entry(state="approved-verified"), f)
    assert not matches(_entry(state="draft"), f)
    assert not matches(_entry(state="approved-verified"), Filters(state="approved-unverified"))


@pytest.mark.parametrize("term", ["disk-audit", "scripts", "bash", "draft", "usage",
                                  "disk", "kit", "sudo"])
def test_a_term_matches_any_single_field(term):
    other = _entry(ref="prompts/x.md", kind="prompts", language="markdown",
                   state="approved-verified", description="Summarize", tags=["ops"],
                   collections=["notes"], risk_flags=[])
    assert matches(_entry(), Filters(), (term,))
    assert not matches(other, Filters(), (term,))


def test_terms_are_anded_and_never_span_two_fields():
    entry = _entry()
    assert matches(entry, Filters(), ("disk", "sudo"))
    assert not matches(entry, Filters(), ("disk", "nope"))
    assert not matches(entry, Filters(), ("bash draft",))   # two fields, one term
    assert matches(entry, Filters(), ("disk usage",))       # one field, one term
    assert matches(_entry(description=None), Filters(), ("sudo",))


def test_fields_are_case_folded_too():
    entry = _entry(description="Audit DISK Usage")
    assert matches(entry, Filters(), ("disk usage",))
    assert matches(entry, Filters(), check_terms(["Disk", "USAGE"]))


def test_select_keeps_index_order_and_combines_filters_and_terms():
    doc = {"artifacts": [_entry(ref="scripts/b.sh"), _entry(ref="scripts/a.sh", tags=[]),
                         _entry(ref="scripts/c.sh")]}
    assert [e["ref"] for e in select(doc, Filters())] == [
        "scripts/b.sh", "scripts/a.sh", "scripts/c.sh"]
    assert [e["ref"] for e in select(doc, Filters(tag="disk"), ("c.sh",))] == ["scripts/c.sh"]
    out = select(doc, Filters())
    out[0]["ref"] = "changed"
    assert doc["artifacts"][0]["ref"] == "scripts/b.sh"


# --------------------------------------------------------------------------
# header_items
# --------------------------------------------------------------------------
def test_header_items_for_a_script_stop_at_the_body():
    text = ("#!/usr/bin/env bash\n# name:        a.sh\n# risk-flags:  sudo, rm-rf\n"
            "# name:        b.sh\nset -e\n# description: in the body\n")
    assert header_items(text) == (("name", "a.sh"), ("risk-flags", "sudo, rm-rf"))


def test_header_items_for_front_matter_decode_values():
    text = ('---\nkind: "prompt"\nrisk-flags: ["sudo", "rm-rf"]\nplaceholders: []\n'
            'kind: "again"\n---\ndescription: "body"\n')
    assert header_items(text) == (("kind", "prompt"), ("risk-flags", "sudo, rm-rf"),
                                  ("placeholders", "none"))
    assert header_items('---\nkind: "prompt"\n') == ()          # never closed


# --------------------------------------------------------------------------
# lib list / lib search
# --------------------------------------------------------------------------
def test_list_shows_every_draft_with_the_index_entry_shape(cfg):
    result = list_artifacts(cfg)
    assert refs(result) == list(ALL) and result.total == 6
    assert set(result.entries[0]) == {"ref", "kind", "language", "state", "description",
                                      "tags", "collections", "risk_flags"}


def test_list_filters(cfg):
    add_tags(cfg, SH, ["disk"])
    create_collection(cfg, "kit")
    add_members(cfg, "kit", [PY, RUNBOOK])
    assert refs(list_artifacts(cfg, Filters(kind="prompts"))) == [PROMPT]
    assert refs(list_artifacts(cfg, Filters(language="markdown"))) == [PROMPT, RUNBOOK]
    assert refs(list_artifacts(cfg, Filters(tag="disk"))) == [SH]
    assert refs(list_artifacts(cfg, Filters(collection="kit"))) == [RUNBOOK, PY]
    assert refs(list_artifacts(cfg, Filters(risk="sudo"))) == [RUNBOOK]
    assert refs(list_artifacts(cfg, Filters(kind="scripts", language="sql"))) == [SQL]
    empty = list_artifacts(cfg, Filters(tag="nothing-here"))
    assert empty.entries == () and empty.total == 6


def test_list_follows_the_records_not_index_json(cfg):
    lib(cfg).index_file.write_text('{"schema": "soloctl.index/1", "artifacts": []}\n')
    approve(cfg, PY)
    approve(cfg, SH)
    confirm_artifact(cfg, PY)
    approve(cfg, SQL)
    revoke_artifact(cfg, SQL, reason="retired")
    by = {e["ref"]: e["state"] for e in list_artifacts(cfg).entries}
    assert SQL not in by                       # revoked: outside the index's scope
    assert (by[PY], by[SH], by[PS1]) == ("approved-verified", "approved-unverified", "draft")
    assert refs(list_artifacts(cfg, Filters(state="approved"))) == [SH, PY]
    assert refs(list_artifacts(cfg, Filters(state="approved-verified"))) == [PY]
    assert refs(list_artifacts(cfg, Filters(state="draft"))) == [PROMPT, RUNBOOK, PS1]
    assert lib(cfg).index_file.read_text() == '{"schema": "soloctl.index/1", "artifacts": []}\n'


def test_search_matches_metadata_case_insensitively(cfg):
    add_tags(cfg, PS1, ["windows"])
    assert refs(search_artifacts(cfg, ["WINDOWS"])) == [PS1]
    assert refs(search_artifacts(cfg, ["fleet"])) == list(ALL)          # description
    assert refs(search_artifacts(cfg, ["disk", "sudo"])) == [RUNBOOK]
    assert refs(search_artifacts(cfg, ["audit"], Filters(language="sql"))) == [SQL]
    assert search_artifacts(cfg, ["no-such-thing"]).entries == ()


def test_search_is_not_full_text(cfg):
    body_only = "shutil"                 # in the Python draft's body, not its metadata
    assert body_only in (lib(cfg).drafts / PY).read_text()
    assert search_artifacts(cfg, [body_only]).entries == ()


def test_list_refuses_where_reindex_would(cfg):
    (lib(cfg).drafts / "scripts" / "notes.sh").write_text("echo hi\n")
    with pytest.raises(CatalogError):
        list_artifacts(cfg)
    with pytest.raises(CatalogError):
        search_artifacts(cfg, ["disk"])


def test_bad_filters_are_refused_before_reading_the_library(tmp_path):
    missing = SoloctlConfig(library_root=tmp_path / "nowhere")
    with pytest.raises(InvalidFilterError):
        list_artifacts(missing, Filters(state="bogus"))
    with pytest.raises(InvalidFilterError):
        search_artifacts(missing, [""])


# --------------------------------------------------------------------------
# lib show
# --------------------------------------------------------------------------
def test_show_a_draft(cfg):
    add_tags(cfg, RUNBOOK, ["ops"])
    out = show_artifact(cfg, RUNBOOK)
    assert (out.ref, out.kind, out.language, out.state) == (
        RUNBOOK, "runbooks", "markdown", "draft")
    assert out.path == f"artifacts/drafts/{RUNBOOK}"
    assert out.records is None and out.execution is None
    assert out.tags == ("ops",) and out.risk_flags == ("sudo",)
    header = dict(out.header)
    assert header["compiled"] == f"soloctl {__version__} {TS}"
    assert header["verify-with"] == PLACEHOLDER and header["risk-flags"] == "sudo"
    assert show_artifact(cfg, f"artifacts/drafts/{RUNBOOK}") == out


def test_show_an_approved_script_follows_the_lifecycle(cfg):
    approve(cfg, PY)
    out = show_artifact(cfg, PY)
    assert out.state == "approved-unverified"
    assert out.path == f"artifacts/approved/{PY}"
    assert out.records["artifact_id"].startswith("art_")
    assert out.records["revision_id"].startswith("rev_")
    assert (out.records["approval_state"], out.records["verification_state"]) == (
        "approved", "passed")
    assert out.execution == {"runnable": False, "launcher": ["python3", "{artifact}"],
                             "not_runnable_reasons": ["manual-verification-required",
                                                      "not-published"],
                             "publication": None}
    confirm_artifact(cfg, PY)
    out = show_artifact(cfg, PY)
    assert out.state == "approved-verified" and out.execution["runnable"] is True
    assert out.execution["publication"]["channel"] == "execution"
    assert out.records["verification_scope"] == "manual"


def test_show_an_approved_sql_script_is_never_runnable(cfg):
    approve(cfg, SQL)
    x = show_artifact(cfg, SQL).execution
    assert x["launcher"] is None and "language-not-runnable" in x["not_runnable_reasons"]


def test_show_revoked_and_superseded_artifacts(cfg):
    approve(cfg, SH)
    create_collection(cfg, "kit")
    add_members(cfg, "kit", [SH])
    revoke_artifact(cfg, SH, reason="retired")
    out = show_artifact(cfg, SH)
    assert out.state == "revoked" and out.path == f"artifacts/revoked/{SH}"
    assert out.records["approval_state"] == "revoked" and out.execution is None
    assert out.collections == ("kit",)


def test_show_leaves_stale_tags_and_memberships_out(cfg):
    add_tags(cfg, SH, ["disk"])
    create_collection(cfg, "kit")
    add_members(cfg, "kit", [SH])
    for f in (lib(cfg).tags_file, lib(cfg).collection_file("kit")):
        f.write_text(f.read_text().replace(TS, "2026-01-01T00:00:00.000+00:00"))
    out = show_artifact(cfg, SH)
    assert out.tags == () and out.collections == ()


def test_show_refuses_what_lib_status_refuses(cfg):
    with pytest.raises(UnknownArtifactError):
        show_artifact(cfg, "scripts/nope.sh")
    approve(cfg, PY)
    path = lib(cfg).approved / PY
    path.write_text(path.read_text() + "print('injected')\n", encoding="utf-8")
    with pytest.raises(ProjectionMismatchError):
        show_artifact(cfg, PY)


def test_as_dict_is_json_ready(cfg):
    approve(cfg, PY)
    doc = json.loads(json.dumps(show_artifact(cfg, PY).as_dict()))
    assert set(doc) == {"ref", "kind", "language", "state", "path", "header", "risk_flags",
                        "tags", "collections", "records", "execution"}
    assert doc["header"]["verify-with"] == "run it"
    listed = json.loads(json.dumps(list_artifacts(cfg).as_dict()))
    assert listed["total"] == 6 and len(listed["artifacts"]) == 6


# --------------------------------------------------------------------------
# Read-only, no actor
# --------------------------------------------------------------------------
def test_browsing_writes_nothing_and_needs_no_actor(cfg):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    approve(cfg, SH)
    revoke_artifact(cfg, SH, reason="retired")
    add_tags(cfg, PY, ["disk"])
    before = tree(lib(cfg).root)
    anonymous = replace(cfg, operator_actor_id=None)
    list_artifacts(anonymous, Filters(state="approved"))
    search_artifacts(anonymous, ["disk"])
    for ref in (PY, SH, PROMPT):
        show_artifact(anonymous, ref)
    assert tree(lib(cfg).root) == before


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _invoke(cfg: SoloctlConfig, monkeypatch, *args: str):
    monkeypatch.chdir(cfg.library_root.parent)        # no soloctl.toml: no actor
    return CliRunner().invoke(cli.app, [*args, "--library", str(cfg.library_root)])


def test_cli_list_and_filters(cfg, monkeypatch):
    add_tags(cfg, SH, ["disk"])
    r = _invoke(cfg, monkeypatch, "lib", "list")
    assert r.exit_code == 0, r.output
    assert "6 of 6 artifacts" in r.output and "tags: disk" in r.output
    assert "risk: sudo" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "list", "--kind", "prompts")
    assert r.exit_code == 0 and "1 of 6" in r.output and PROMPT in r.output
    assert SH not in r.output
    r = _invoke(cfg, monkeypatch, "lib", "list", "--tag", "nope")
    assert r.exit_code == 0 and "(no matches)" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "list", "--state", "bogus")
    assert r.exit_code == 1 and "unknown state" in r.output


def test_cli_search_prints_descriptions(cfg, monkeypatch):
    r = _invoke(cfg, monkeypatch, "lib", "search", "SUDO")
    assert r.exit_code == 0, r.output
    assert "1 of 6" in r.output and RUNBOOK in r.output
    assert "Give me tooling" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "search", "")
    assert r.exit_code == 1 and "empty search term" in r.output


def test_cli_json_matches_the_service(cfg, monkeypatch):
    r = _invoke(cfg, monkeypatch, "lib", "list", "--json", "--language", "python")
    assert r.exit_code == 0
    assert json.loads(r.output) == list_artifacts(cfg, Filters(language="python")).as_dict()
    r = _invoke(cfg, monkeypatch, "lib", "search", "fleet", "--json")
    assert json.loads(r.output) == search_artifacts(cfg, ["fleet"]).as_dict()
    r = _invoke(cfg, monkeypatch, "lib", "show", PROMPT, "--json")
    assert json.loads(r.output) == show_artifact(cfg, PROMPT).as_dict()


def test_cli_show(cfg, monkeypatch):
    approve(cfg, PY)
    r = _invoke(cfg, monkeypatch, "lib", "show", PY)
    assert r.exit_code == 0, r.output
    assert f"{PY}: approved-unverified" in r.output
    assert "runnable:     no — manual-verification-required, not-published" in r.output
    assert "verify-with: run it" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "show", PROMPT)
    assert "records:      none" in r.output and "runnable" not in r.output
    r = _invoke(cfg, monkeypatch, "lib", "show", "scripts/nope.sh")
    assert r.exit_code == 1 and "ERROR" in r.output


# --------------------------------------------------------------------------
# Boundaries
# --------------------------------------------------------------------------
def test_query_module_stays_contract_free():
    edge = {"ucc_contracts", "ucc_events", "artifact_store", "artifact_port",
            "idempotency_store", "idempotent_import", "approval", "catalog", "browse"}
    code = ("import sys\nimport soloctl.library.query\n"
            "print(','.join(sorted(m for m in sys.modules "
            f"if set(m.split('.')) & set({sorted(edge)!r}))))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, check=True)
    assert out.stdout.strip() == ""
