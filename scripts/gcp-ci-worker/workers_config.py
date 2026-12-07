"""GCP Spot worker settings: non-secret values from workers.toml, secrets from .env.

workers.toml is committed and reviewed like code. The private .env next to the
installed scripts holds only SECRET_KEYS; any other key there is ignored and
reported, so a stale copy cannot silently override the committed settings.

Python standard library only (tomllib needs Python 3.11 or later).
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "workers.toml"
ENV_FILE = SCRIPT_DIR / ".env"
SECRET_KEYS = frozenset(
    {"WOODPECKER_API_TOKEN", "WOODPECKER_AGENT_SECRET", "GCP_SERVICE_ACCOUNT_KEY"}
)
# A combined worker accepts every size; no workflow requests it by label.
WILDCARD_SIZE = "*"
# VM lifetime from boot: GCP deletes the VM then (--max-run-duration), and no CI job on
# it can run longer. Profiles default to an hour; a profile may set up to two hours.
DEFAULT_LIFETIME_MINUTES = 60
MAX_LIFETIME_MINUTES = 120


@dataclass(frozen=True)
class Profile:
    name: str
    size_label: str
    vcpus: int
    candidates: tuple[tuple[str, str], ...]
    # Run one workflow, then delete the VM. A VM lives a fixed time from boot, so a
    # reused one can cut off a long second workflow (pipeline 440).
    single_use: bool = False
    lifetime_minutes: int = DEFAULT_LIFETIME_MINUTES

    @property
    def labels(self) -> str:
        return f"size={self.size_label},provider=gcp,spot=true"


@dataclass(frozen=True)
class Settings:
    project: str
    image_project: str
    image_family: str
    boot_disk_size: str
    server_url: str
    poll_interval_seconds: int
    idle_timeout_seconds: int
    worker_startup_timeout_seconds: int
    max_workers: int
    max_total_cpus: int
    profiles: dict[str, Profile]

    def lifetime_minutes(self) -> dict[str, int]:
        return {name: profile.lifetime_minutes for name, profile in self.profiles.items()}

    def single_use_profiles(self) -> set[str]:
        return {name for name, profile in self.profiles.items() if profile.single_use}

    def profile_cpus(self) -> dict[str, int]:
        return {name: profile.vcpus for name, profile in self.profiles.items()}

    def size_profiles(self) -> dict[str, str]:
        """Workflow `size` label -> profile name."""
        return {
            profile.size_label: name
            for name, profile in self.profiles.items()
            if profile.size_label != WILDCARD_SIZE
        }


def machine_vcpus(machine: str) -> int | None:
    """vCPUs encoded in a machine type name, or None when the name does not say."""
    match = re.search(r"-custom-(\d+)-\d+$", machine) or re.search(r"-(\d+)$", machine)
    return int(match.group(1)) if match else None


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name)
    if not isinstance(value, dict):
        raise ValueError(f"workers.toml needs a [{name}] table")
    return value


def _text(table: dict[str, Any], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}.{key} must be a non-empty string")
    return value.strip()


def _positive(table: dict[str, Any], key: str, where: str) -> int:
    value = table.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{where}.{key} must be a whole number of at least 1")
    return value


def _candidates(entries: Any, where: str, vcpus: int) -> tuple[tuple[str, str], ...]:
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{where}.candidates must be a non-empty list of machine@region")
    pairs: list[tuple[str, str]] = []
    for entry in entries:
        machine, separator, region = str(entry).strip().partition("@")
        if not separator or not machine or not region:
            raise ValueError(f"{where}.candidates entry {entry!r} is not machine@region")
        # The autoscaler budgets the profile's vCPUs, not the machine it created.
        if (actual := machine_vcpus(machine)) is not None and actual != vcpus:
            raise ValueError(f"{where}: {machine} has {actual} vCPUs, the profile has {vcpus}")
        pairs.append((machine, region))
    return tuple(pairs)


def parse_settings(data: dict[str, Any]) -> Settings:
    """Validate a parsed workers.toml; raise ValueError naming the bad setting."""
    gcp = _section(data, "gcp")
    woodpecker = _section(data, "woodpecker")
    autoscaler = _section(data, "autoscaler")
    raw_profiles = _section(data, "profiles")
    profiles: dict[str, Profile] = {}
    sizes: dict[str, str] = {}
    for name, table in raw_profiles.items():
        where = f"profiles.{name}"
        if not isinstance(table, dict):
            raise ValueError(f"[{where}] must be a table")
        vcpus = _positive(table, "vcpus", where)
        size = _text(table, "size_label", where)
        if size != WILDCARD_SIZE and size in sizes:
            raise ValueError(f"{where}.size_label {size!r} is also used by {sizes[size]}")
        sizes[size] = name
        single_use = table.get("single_use", False)
        if not isinstance(single_use, bool):
            raise ValueError(f"{where}.single_use must be true or false")
        lifetime = table.get("lifetime_minutes", DEFAULT_LIFETIME_MINUTES)
        if (
            isinstance(lifetime, bool)
            or not isinstance(lifetime, int)
            or not 0 < lifetime <= MAX_LIFETIME_MINUTES
        ):
            raise ValueError(
                f"{where}.lifetime_minutes must be a whole number from 1 to {MAX_LIFETIME_MINUTES}"
            )
        profiles[name] = Profile(
            name,
            size,
            vcpus,
            _candidates(table.get("candidates"), where, vcpus),
            single_use,
            lifetime,
        )
    if "standard" not in profiles:
        raise ValueError("workers.toml needs a [profiles.standard] table (the CLI default)")
    return Settings(
        project=_text(gcp, "project", "gcp"),
        image_project=_text(gcp, "image_project", "gcp"),
        image_family=_text(gcp, "image_family", "gcp"),
        boot_disk_size=_text(gcp, "boot_disk_size", "gcp"),
        server_url=_text(woodpecker, "server_url", "woodpecker"),
        poll_interval_seconds=_positive(autoscaler, "poll_interval_seconds", "autoscaler"),
        idle_timeout_seconds=_positive(autoscaler, "idle_timeout_seconds", "autoscaler"),
        worker_startup_timeout_seconds=_positive(
            autoscaler, "worker_startup_timeout_seconds", "autoscaler"
        ),
        max_workers=_positive(autoscaler, "max_workers", "autoscaler"),
        max_total_cpus=_positive(autoscaler, "max_total_cpus", "autoscaler"),
        profiles=profiles,
    )


def load_settings(path: Path = CONFIG_FILE) -> Settings:
    with open(path, "rb") as f:
        return parse_settings(tomllib.load(f))


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE or KEY="VALUE" file; a missing file is empty."""
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    with open(path, encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            env[key.strip()] = value.strip().strip("'\"")
    return env


def load_secrets(path: Path = ENV_FILE) -> tuple[dict[str, str], list[str]]:
    """Secrets from .env, and the names of other keys there, which are ignored."""
    env = parse_env_file(path)
    secrets = {key: value for key, value in env.items() if key in SECRET_KEYS}
    return secrets, sorted(key for key in env if key not in SECRET_KEYS)


def ignored_keys_message(keys: list[str], path: Path = ENV_FILE) -> str:
    return (
        f"Ignoring non-secret keys in {path}: {', '.join(keys)}. "
        f"Settings live in {CONFIG_FILE.name}; delete these lines from .env."
    )
