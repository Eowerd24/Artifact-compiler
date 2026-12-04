from __future__ import annotations

from pathlib import Path

import pytest

from soloctl.config import (
    SoloctlConfig, find_config, load_config, load_config_with_origin, user_config_path,
)
from soloctl.errors import ConfigError


def test_defaults_load_when_no_toml_present(tmp_path: Path):
    config = load_config(base_dir=tmp_path)
    assert isinstance(config, SoloctlConfig)
    assert config.library_root == (tmp_path / "library").resolve()
    assert config.default_sql_dialect is None
    assert config.manual_verification_required is True
    assert "bash" in config.enabled_emitters


def test_valid_toml_overrides_defaults(tmp_path: Path):
    (tmp_path / "soloctl.toml").write_text(
        'library_root = "custom-library"\n'
        'default_sql_dialect = "postgres"\n'
        'enabled_emitters = ["bash", "python"]\n'
        'enabled_validators = ["shellcheck"]\n'
        'manual_verification_required = false\n',
        encoding="utf-8",
    )
    config = load_config(base_dir=tmp_path)
    assert config.library_root == (tmp_path / "custom-library").resolve()
    assert config.default_sql_dialect == "postgres"
    assert config.enabled_emitters == ("bash", "python")
    assert config.enabled_validators == ("shellcheck",)
    assert config.manual_verification_required is False


def test_invalid_toml_fails_clearly(tmp_path: Path):
    bad = tmp_path / "soloctl.toml"
    bad.write_text("this is not [ valid toml", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(base_dir=tmp_path)
    assert str(bad) in str(exc_info.value)


def test_invalid_library_path_fails_clearly(tmp_path: Path):
    (tmp_path / "soloctl.toml").write_text('library_root = ""\n', encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(base_dir=tmp_path)
    assert "library_root" in str(exc_info.value)


def test_library_root_wrong_type_fails_clearly(tmp_path: Path):
    (tmp_path / "soloctl.toml").write_text("library_root = 42\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(base_dir=tmp_path)


def test_unknown_key_fails_clearly(tmp_path: Path):
    (tmp_path / "soloctl.toml").write_text('made_up_key = "x"\n', encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(base_dir=tmp_path)
    assert "made_up_key" in str(exc_info.value)


def test_explicit_config_path(tmp_path: Path):
    cfg_path = tmp_path / "elsewhere.toml"
    cfg_path.write_text('library_root = "lib"\n', encoding="utf-8")
    config = load_config(cfg_path, base_dir=tmp_path)
    assert config.library_root == (tmp_path / "lib").resolve()


# --------------------------------------------------------------------------
# Which soloctl.toml applies (docs/soloctl-live.md)
# --------------------------------------------------------------------------
def _user_toml(xdg: Path, text: str) -> Path:
    path = xdg / "soloctl" / "soloctl.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_user_config_is_used_from_any_directory(tmp_path, _no_user_config):
    lib = tmp_path / "live-library"
    user = _user_toml(_no_user_config, f'library_root = "{lib}"\n')
    elsewhere = tmp_path / "somewhere"
    elsewhere.mkdir()
    config, path, origin = load_config_with_origin(base_dir=elsewhere)
    assert (config.library_root, path, origin) == (lib.resolve(), user, "user")
    assert user_config_path() == user


def test_relative_library_root_is_relative_to_the_user_config(tmp_path, _no_user_config):
    user = _user_toml(_no_user_config, 'library_root = "lib"\n')
    config = load_config(base_dir=tmp_path)
    assert config.library_root == (user.parent / "lib").resolve()


def test_a_local_soloctl_toml_overrides_the_user_config(tmp_path, _no_user_config):
    _user_toml(_no_user_config, 'library_root = "/user/lib"\n')
    (tmp_path / "soloctl.toml").write_text('library_root = "here"\n', encoding="utf-8")
    config, path, origin = load_config_with_origin(base_dir=tmp_path)
    assert origin == "cwd" and path == tmp_path.resolve() / "soloctl.toml"
    assert config.library_root == (tmp_path / "here").resolve()


def test_soloctl_config_env_wins(tmp_path, _no_user_config, monkeypatch):
    _user_toml(_no_user_config, 'library_root = "/user/lib"\n')
    (tmp_path / "soloctl.toml").write_text('library_root = "here"\n', encoding="utf-8")
    chosen = tmp_path / "cfg" / "chosen.toml"
    chosen.parent.mkdir()
    chosen.write_text('library_root = "lib"\n', encoding="utf-8")
    monkeypatch.setenv("SOLOCTL_CONFIG", str(chosen))
    config, path, origin = load_config_with_origin(base_dir=tmp_path)
    assert (path, origin) == (chosen.resolve(), "env")
    assert config.library_root == (chosen.parent / "lib").resolve()


def test_a_missing_soloctl_config_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLOCTL_CONFIG", str(tmp_path / "nope.toml"))
    with pytest.raises(ConfigError, match="SOLOCTL_CONFIG"):
        load_config(base_dir=tmp_path)


def test_no_file_anywhere_means_defaults(tmp_path):
    assert find_config(tmp_path) == (None, "defaults")
    config, path, origin = load_config_with_origin(base_dir=tmp_path)
    assert (path, origin) == (None, "defaults")
    assert config.library_root == (tmp_path / "library").resolve()


def test_xdg_unset_falls_back_to_home(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert user_config_path() == tmp_path / ".config" / "soloctl" / "soloctl.toml"


def test_a_bad_user_config_names_the_file(tmp_path, _no_user_config):
    user = _user_toml(_no_user_config, "not toml [\n")
    with pytest.raises(ConfigError, match=str(user)):
        load_config(base_dir=tmp_path)
