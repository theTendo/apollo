"""Local configuration and credentials loaded from environment variables."""

import os
import tomllib
from pathlib import Path


class ConfigError(ValueError):
    pass


def load_config(path: Path) -> dict:
    with path.open("rb") as file:
        data = tomllib.load(file)
    allowed = {"ampache", "musicbrainz", "apollo", "sources", "smtp", "artists", "tour"}
    unexpected = data.keys() - allowed
    if unexpected:
        raise ConfigError(f"Unknown configuration section: {min(unexpected)}")
    for name in allowed:
        section = data.setdefault(name, {})
        if not isinstance(section, dict):
            raise ConfigError(f"[{name}] must be a TOML table.")
    for artist_id, override in data["artists"].items():
        if not artist_id.isdecimal() or not isinstance(override, dict):
            raise ConfigError("Artist overrides must be tables keyed by Ampache artist ID.")
        unexpected = override.keys() - {"country", "mbid", "aliases", "exclude"}
        if unexpected:
            raise ConfigError(f"Unknown override field for Ampache artist {artist_id}: {min(unexpected)}")
    return data


def setting_int(section: dict, name: str, default: int, low: int, high: int) -> int:
    value = section.get(name, default)
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"{name} must be an integer from {low} to {high}.")
    return value


def setting_text(section: dict, name: str, default: str = "") -> str:
    value = section.get(name, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a nonempty string.")
    return value.strip()


def environment(section: dict, name: str, default: str, *, required: bool = True) -> str:
    variable = setting_text(section, name, default)
    if not variable.isascii() or not variable.replace("_", "a").isalnum() or variable[0].isdigit():
        raise ConfigError(f"{name} must name an environment variable.")
    value = os.environ.get(variable, "")
    if required and not value:
        raise ConfigError(f"Set the {variable} environment variable.")
    return value
