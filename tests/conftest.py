"""Shared fixtures.

Step 23 (docs/soloctl-ledger-v1.md §5) made `operator_actor_id` required for
every event-writing command. CLI tests that run such a command use
`operator_toml`: it changes into the test's tmp directory and writes a
soloctl.toml naming a test actor there (`--library` still picks the library).

`_no_user_config` (autouse) keeps every test away from the operator's real
configuration: config lookup also reads $SOLOCTL_CONFIG and
$XDG_CONFIG_HOME/soloctl/soloctl.toml (docs/soloctl-live.md), so each test
gets an empty XDG directory and no $SOLOCTL_CONFIG.
"""
from __future__ import annotations

from pathlib import Path

import pytest

TEST_ACTOR = "act_01JZ0000000000000000000000"


@pytest.fixture(autouse=True)
def _no_user_config(tmp_path_factory: pytest.TempPathFactory,
                    monkeypatch: pytest.MonkeyPatch) -> Path:
    xdg = tmp_path_factory.mktemp("xdg-config")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.delenv("SOLOCTL_CONFIG", raising=False)
    return xdg


@pytest.fixture
def operator_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "soloctl.toml").write_text(f'operator_actor_id = "{TEST_ACTOR}"\n',
                                           encoding="utf-8")
    return TEST_ACTOR
