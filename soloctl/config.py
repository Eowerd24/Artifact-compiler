"""Typed configuration, loaded from soloctl.toml with sensible defaults.

Malformed configuration is never silently ignored: every failure mode raises
ConfigError naming the file and the offending key.

Which soloctl.toml (docs/soloctl-live.md), first match wins:
  1. $SOLOCTL_CONFIG, if set: that file, which must exist;
  2. ./soloctl.toml in the current directory (a project-local override);
  3. the user config, $XDG_CONFIG_HOME/soloctl/soloctl.toml (default
     ~/.config/soloctl/soloctl.toml);
  4. none: defaults (library ./library, no operator actor).
A relative `library_root` is relative to the directory holding the file.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import ConfigError

CONFIG_FILENAME = "soloctl.toml"
CONFIG_ENV = "SOLOCTL_CONFIG"

ConfigOrigin = Literal["explicit", "env", "cwd", "user", "defaults"]

# Future emitter/validator names — the config seam exists now so later work
# packages can enable/disable them without touching this module again.
DEFAULT_ENABLED_EMITTERS: tuple[str, ...] = (
    "bash", "python", "powershell", "sql", "prompt", "runbook",
)
DEFAULT_ENABLED_VALIDATORS: tuple[str, ...] = ()

_KNOWN_KEYS = {
    "library_root",
    "default_sql_dialect",
    "enabled_emitters",
    "enabled_validators",
    "manual_verification_required",
    "operator_actor_id",
}

# The vendored ucc-contracts v0.3.5 ID form (`ucc_contracts.ids._ID_RE`)
# with the prefix fixed to `act`. Repeated here rather than imported so
# config stays contract-free: the compile core and `soloctl verify` load it
# without `ucc_contracts` (tests/test_approval.py checks the two agree).
ACTOR_ID_RX = re.compile(r"^act_[0-9A-HJKMNP-TV-Z]{26}$")
# The placeholder HANDOFF_NOTES/README show. It is well-formed (X is a
# Crockford character), so it is refused by value: a copied example must
# never end up as `created_by` on a canonical record.
PLACEHOLDER_ACTOR_ID = "act_01JXXXXXXXXXXXXXXXXXXXXXXX"


@dataclass(frozen=True)
class SoloctlConfig:
    library_root: Path
    default_sql_dialect: str | None = None
    enabled_emitters: tuple[str, ...] = DEFAULT_ENABLED_EMITTERS
    enabled_validators: tuple[str, ...] = DEFAULT_ENABLED_VALIDATORS
    manual_verification_required: bool = True
    # The single operator's canonical actor ID, used as `created_by` on every
    # S2-1 record write (operator-locked 2026-11-29). Optional; never
    # generated, guessed or defaulted. Record-writing commands refuse
    # without it.
    operator_actor_id: str | None = None


def default_config(base_dir: Path | None = None) -> SoloctlConfig:
    base = base_dir or Path.cwd()
    return SoloctlConfig(library_root=(base / "library").resolve())


def user_config_path() -> Path:
    """$XDG_CONFIG_HOME/soloctl/soloctl.toml, or ~/.config/soloctl/soloctl.toml."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "soloctl" / CONFIG_FILENAME


def find_config(base_dir: Path | None = None) -> tuple[Path | None, ConfigOrigin]:
    """Which soloctl.toml applies (module docstring order), and why. A set
    but missing $SOLOCTL_CONFIG is refused rather than silently ignored."""
    env = os.environ.get(CONFIG_ENV)
    if env:
        path = Path(env).expanduser()
        if not path.is_file():
            raise ConfigError(
                f"${CONFIG_ENV} is set to {env!r}, but there is no file there. "
                f"Point it at a soloctl.toml, or unset it.")
        return path.resolve(), "env"
    local = (base_dir or Path.cwd()).resolve() / CONFIG_FILENAME
    if local.exists():
        return local, "cwd"
    user = user_config_path()
    if user.exists():
        return user, "user"
    return None, "defaults"


def load_config_with_origin(path: Path | None = None, *, base_dir: Path | None = None,
                            ) -> tuple[SoloctlConfig, Path | None, ConfigOrigin]:
    """`load_config`, plus the file it read (None for defaults) and how that
    file was found (`soloctl doctor` reports both)."""
    base = (base_dir or Path.cwd()).resolve()
    if path is not None:
        if not path.exists():
            return default_config(base), None, "defaults"
        return _read(path, base), path, "explicit"
    found, origin = find_config(base)
    if found is None:
        return default_config(base), None, "defaults"
    return _read(found, found.parent), found, origin


def load_config(path: Path | None = None, *,
                base_dir: Path | None = None) -> SoloctlConfig:
    """Load configuration. With `path`, that file (defaults if it doesn't
    exist); otherwise the first soloctl.toml in the module docstring's
    order, or defaults if there is none. A fresh checkout with no
    soloctl.toml anywhere is a valid starting state."""
    return load_config_with_origin(path, base_dir=base_dir)[0]


def _read(cfg_path: Path, base: Path) -> SoloctlConfig:
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(
            f"cannot read configuration file {cfg_path}: {exc}. "
            f"Check the file exists and is readable."
        ) from exc

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            f"{cfg_path} is not valid TOML: {exc}. Fix the syntax error and re-run."
        ) from exc

    return _parse(data, cfg_path, base)


def _parse(data: dict, cfg_path: Path, base: Path) -> SoloctlConfig:
    unknown = set(data) - _KNOWN_KEYS
    if unknown:
        raise ConfigError(
            f"{cfg_path}: unknown configuration key(s) {sorted(unknown)}. "
            f"Valid keys are {sorted(_KNOWN_KEYS)}."
        )

    library_root = _parse_library_root(data.get("library_root", "library"), cfg_path, base)
    default_sql_dialect = _parse_optional_str(
        data, "default_sql_dialect", cfg_path)
    enabled_emitters = _parse_str_tuple(
        data, "enabled_emitters", DEFAULT_ENABLED_EMITTERS, cfg_path)
    enabled_validators = _parse_str_tuple(
        data, "enabled_validators", DEFAULT_ENABLED_VALIDATORS, cfg_path)
    manual_verification_required = _parse_bool(
        data, "manual_verification_required", True, cfg_path)
    operator_actor_id = _parse_actor_id(data, cfg_path)

    return SoloctlConfig(
        library_root=library_root,
        default_sql_dialect=default_sql_dialect,
        enabled_emitters=enabled_emitters,
        enabled_validators=enabled_validators,
        manual_verification_required=manual_verification_required,
        operator_actor_id=operator_actor_id,
    )


def _parse_actor_id(data: dict, cfg_path: Path) -> str | None:
    """`operator_actor_id`: absent means "not configured" (None). Present, it
    must be a canonical `act_` ID; anything else is refused, never coerced."""
    if "operator_actor_id" not in data:
        return None
    value = data["operator_actor_id"]
    if not isinstance(value, str) or not ACTOR_ID_RX.match(value):
        raise ConfigError(
            f"{cfg_path}: 'operator_actor_id' must be a canonical actor ID: "
            f"'act_' followed by 26 upper-case Crockford base32 characters "
            f"(0-9, A-Z without I, L, O, U), got {value!r}. Use the actor ID "
            f"you were issued; soloctl never generates one.")
    if value == PLACEHOLDER_ACTOR_ID:
        raise ConfigError(
            f"{cfg_path}: 'operator_actor_id' is still the documentation "
            f"placeholder {value!r}. Replace it with the actor ID you were "
            f"issued; soloctl never generates one.")
    return value


def _parse_library_root(raw: object, cfg_path: Path, base: Path) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(
            f"{cfg_path}: 'library_root' must be a non-empty string path, got {raw!r}."
        )
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.resolve()


def _parse_optional_str(data: dict, key: str, cfg_path: Path) -> str | None:
    if key not in data:
        return None
    value = data[key]
    if value is not None and not isinstance(value, str):
        raise ConfigError(f"{cfg_path}: '{key}' must be a string or omitted, got {value!r}.")
    return value


def _parse_str_tuple(data: dict, key: str, default: tuple[str, ...],
                     cfg_path: Path) -> tuple[str, ...]:
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(
            f"{cfg_path}: '{key}' must be a list of strings, got {value!r}."
        )
    return tuple(value)


def _parse_bool(data: dict, key: str, default: bool, cfg_path: Path) -> bool:
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, bool):
        raise ConfigError(f"{cfg_path}: '{key}' must be true or false, got {value!r}.")
    return value
