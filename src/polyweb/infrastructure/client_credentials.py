"""Hardened XDG profile and credential store with cross-process refresh locking."""

import errno
import ipaddress
import json
import os
import re
import secrets
import stat
import threading
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, SecretStr, ValidationError

from polyweb.models.client import PROFILE_NAME_PATTERN, ProfileConfig, StoredSession
from polyweb.models.projects import PROJECT_API_KEY_PREFIX

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

DEFAULT_PROFILE_NAME: Final[str] = "default"
ENV_CONFIG_DIR: Final[str] = "POLYWEB_CONFIG_DIR"
ENV_PROFILE: Final[str] = "POLYWEB_PROFILE"
ENV_API_URL: Final[str] = "POLYWEB_API_URL"
ENV_API_KEY: Final[str] = "POLYWEB_API_KEY"
ENV_ADMIN_TOKEN: Final[str] = "POLYWEB_ADMIN_TOKEN"
ENV_PROJECT_ID: Final[str] = "POLYWEB_PROJECT_ID"
ENV_ALLOW_INSECURE_HTTP: Final[str] = "POLYWEB_ALLOW_INSECURE_HTTP"

_NAME_RE: Final[re.Pattern[str]] = re.compile(PROFILE_NAME_PATTERN)
_O_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_TRUE_SET: Final[frozenset[str]] = frozenset({"1", "true", "yes"})
_FALSE_SET: Final[frozenset[str]] = frozenset({"0", "false", "no"})
_FALLBACK_LOCK = threading.Lock()


class CredentialStoreError(RuntimeError):
    """Raised when profile or credential storage violates safety or schema invariants."""


@dataclass(frozen=True)
class ResolvedClientTarget:
    profile_name: str
    api_url: str | None
    allow_insecure_http: bool
    project_id: UUID | None
    profile: ProfileConfig | None
    env_admin_token: SecretStr | None = field(default=None, repr=False)
    env_api_key: SecretStr | None = field(default=None, repr=False)


def is_project_api_key(token: str) -> bool:
    return token.startswith(PROJECT_API_KEY_PREFIX)


def _is_loopback(host: str) -> bool:
    norm = host.strip("[]").lower()
    if norm == "localhost":
        return True
    try:
        return ipaddress.ip_address(norm).is_loopback
    except ValueError:
        return False


def validate_api_base_url(url: str, *, allow_insecure_http: bool = False) -> str:
    if re.search(r"[\x00-\x1f\x7f]", url):
        raise ValueError("API URL must not contain control characters")
    s = url.strip()
    if not s or re.search(r"\s", s):
        raise ValueError("API URL must be non-empty and contain no whitespace")
    p = urlsplit(s)
    if p.scheme not in {"http", "https"} or not p.hostname:
        raise ValueError("API URL must use http or https with a non-empty host")
    _ = p.port
    if "@" in p.netloc or p.query or p.fragment:
        raise ValueError("API URL must not contain credentials, query, or fragment")
    if p.scheme == "http" and not allow_insecure_http and not _is_loopback(p.hostname):
        raise ValueError("API URL must use https outside loopback unless explicitly allowed")
    return f"{p.scheme}://{p.netloc}{p.path.rstrip('/')}"


def default_config_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    if override := (env.get(ENV_CONFIG_DIR) or "").strip():
        return Path(override).expanduser()
    xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
    return (Path(xdg).expanduser() if xdg else Path.home() / ".config") / "polyweb"


def _parse_name(name: str) -> str:
    cleaned = name.strip()
    if not _NAME_RE.match(cleaned):
        raise CredentialStoreError("invalid profile name")
    return cleaned


def _read_json(path: Path, *, require_private: bool, label: str) -> dict[str, Any] | None:
    if path.is_symlink():
        raise CredentialStoreError(f"refusing symlink at {path}")
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        msg = f"refusing symlink at {path}" if exc.errno == errno.ELOOP else f"cannot open {label}"
        raise CredentialStoreError(msg) from exc
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise CredentialStoreError(f"{label} path must be a regular file")
        if require_private and os.name == "posix" and (st.st_mode & 0o077) != 0:
            raise CredentialStoreError(
                f"credentials file has insecure permissions; run chmod 600 {path}"
            )
        try:
            data = json.load(fh)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CredentialStoreError(f"{label} file is invalid or corrupted") from exc
    if not isinstance(data, dict):
        raise CredentialStoreError(f"{label} file must contain a JSON object")
    return data


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    if path.is_symlink():
        raise CredentialStoreError(f"refusing symlink at {path}")
    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
            if os.name == "posix":
                os.fchmod(fh.fileno(), 0o600)
        os.replace(tmp, path)
    except Exception:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _parse_entries[ModelT: BaseModel](
    raw: dict[str, Any], model_cls: type[ModelT], label: str
) -> dict[str, ModelT]:
    entries = raw.get("profiles", {})
    if not isinstance(entries, dict):
        raise CredentialStoreError(f"{label} file is invalid or corrupted")
    try:
        return {_parse_name(str(k)): model_cls.model_validate(v) for k, v in entries.items()}
    except (ValidationError, TypeError, ValueError) as exc:
        raise CredentialStoreError(f"{label} file is invalid or corrupted") from exc


def _parse_bool(explicit: bool | None, raw: str | None, default: bool) -> bool:
    if explicit is not None:
        return explicit
    val = (raw or "").strip().lower()
    if not val:
        return default
    if val in _TRUE_SET:
        return True
    if val in _FALSE_SET:
        return False
    raise CredentialStoreError(f"invalid boolean value for {ENV_ALLOW_INSECURE_HTTP}")


def _parse_uuid(explicit: UUID | str | None, raw: str | None, default: UUID | None) -> UUID | None:
    val = explicit if explicit is not None else ((raw or "").strip() or default)
    if val is None or isinstance(val, UUID):
        return val
    try:
        return UUID(val)
    except ValueError as exc:
        raise CredentialStoreError("invalid project_id UUID") from exc


def _env_secret(env: Mapping[str, str], key: str) -> SecretStr | None:
    val = (env.get(key) or "").strip()
    return SecretStr(val) if val else None


class FileCredentialStore:
    """Hardened filesystem store for Polyweb client profiles and secret sessions."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = config_dir if config_dir is not None else default_config_dir()
        self.profiles_path = self.config_dir / "profiles.json"
        self.credentials_path = self.config_dir / "credentials.json"
        self.lock_path = self.config_dir / ".credentials.lock"

    def _dir(self, *, create: bool = False) -> None:
        if self.config_dir.is_symlink():
            raise CredentialStoreError(f"refusing symlink at {self.config_dir}")
        if self.config_dir.exists() and not self.config_dir.is_dir():
            raise CredentialStoreError(f"config path is not a directory: {self.config_dir}")
        if create:
            self.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.config_dir.is_symlink():
                raise CredentialStoreError(f"refusing symlink at {self.config_dir}")
            if os.name == "posix":
                os.chmod(self.config_dir, 0o700)

    def _load_profiles(self) -> tuple[str, dict[str, ProfileConfig]]:
        self._dir()
        raw = _read_json(self.profiles_path, require_private=False, label="profiles")
        if raw is None:
            return DEFAULT_PROFILE_NAME, {}
        active = raw.get("active_profile", DEFAULT_PROFILE_NAME)
        if not isinstance(active, str):
            raise CredentialStoreError("profiles file is invalid or corrupted")
        return _parse_name(active), _parse_entries(raw, ProfileConfig, "profiles")

    def _save_profiles(self, active: str, profiles: dict[str, ProfileConfig]) -> None:
        self._dir(create=True)
        body = {k: v.model_dump(mode="json") for k, v in sorted(profiles.items())}
        doc = {"version": 1, "active_profile": active, "profiles": body}
        _write_json_atomic(self.profiles_path, doc)

    def _load_sessions(self) -> dict[str, StoredSession]:
        self._dir()
        raw = _read_json(self.credentials_path, require_private=True, label="credentials")
        return {} if raw is None else _parse_entries(raw, StoredSession, "credentials")

    def _save_sessions(self, sessions: dict[str, StoredSession]) -> None:
        self._dir(create=True)
        body: dict[str, Any] = {}
        for k, s in sorted(sessions.items()):
            d = s.model_dump(mode="json")
            for f in ("access_token", "refresh_token", "api_key"):
                v: SecretStr | None = getattr(s, f)
                d[f] = v.get_secret_value() if v is not None else None
            body[k] = d
        _write_json_atomic(self.credentials_path, {"version": 1, "profiles": body})

    def list_profiles(self) -> list[ProfileConfig]:
        _, profiles = self._load_profiles()
        return [profiles[k] for k in sorted(profiles)]

    def active_profile_name(self) -> str:
        return self._load_profiles()[0]

    def set_active_profile(self, name: str) -> None:
        cleaned, (_, profiles) = _parse_name(name), self._load_profiles()
        if cleaned not in profiles:
            raise CredentialStoreError(f"profile {cleaned!r} does not exist")
        self._save_profiles(cleaned, profiles)

    def get_profile(self, name: str | None = None) -> ProfileConfig | None:
        active, profiles = self._load_profiles()
        return profiles.get(_parse_name(name) if name is not None else active)

    def upsert_profile(self, profile: ProfileConfig, *, activate: bool = False) -> ProfileConfig:
        url = validate_api_base_url(
            profile.api_url, allow_insecure_http=profile.allow_insecure_http
        )
        norm = profile.model_copy(update={"api_url": url})
        active, profiles = self._load_profiles()
        profiles[norm.name] = norm
        self._save_profiles(norm.name if activate else active, profiles)
        return norm

    def delete_profile(self, name: str) -> bool:
        cleaned = _parse_name(name)
        active, profiles = self._load_profiles()
        removed_p = profiles.pop(cleaned, None) is not None
        if removed_p:
            fallback = next(iter(sorted(profiles)), DEFAULT_PROFILE_NAME)
            self._save_profiles(fallback if active == cleaned else active, profiles)
        sessions = self._load_sessions()
        removed_s = sessions.pop(cleaned, None) is not None
        if removed_s:
            self._save_sessions(sessions)
        return removed_p or removed_s

    def load_session(self, name: str | None = None) -> StoredSession | None:
        target = _parse_name(name) if name is not None else self.active_profile_name()
        return self._load_sessions().get(target)

    def save_session(self, name: str, session: StoredSession) -> None:
        sessions = self._load_sessions()
        sessions[_parse_name(name)] = session
        self._save_sessions(sessions)

    def clear_session(self, name: str, *, clear_api_key: bool = False) -> None:
        cleaned, sessions = _parse_name(name), self._load_sessions()
        if (existing := sessions.get(cleaned)) is None:
            return
        if clear_api_key or existing.api_key is None:
            sessions.pop(cleaned, None)
        else:
            sessions[cleaned] = StoredSession(
                api_key=existing.api_key, updated_at=datetime.now(UTC)
            )
        self._save_sessions(sessions)

    @contextmanager
    def refresh_lock(self, profile_name: str | None = None) -> Generator[None]:
        if profile_name is not None:
            _parse_name(profile_name)
        self._dir(create=True)
        if self.lock_path.is_symlink():
            raise CredentialStoreError(f"refusing symlink at {self.lock_path}")
        if fcntl is None:
            with _FALLBACK_LOCK:
                yield
            return
        try:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
        except OSError as exc:
            err = (
                "refusing symlink at lock file"
                if exc.errno == errno.ELOOP
                else "cannot open lock file"
            )
            raise CredentialStoreError(err) from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise CredentialStoreError(f"lock path must be a regular file: {self.lock_path}")
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with suppress(OSError):
                os.close(fd)

    def resolve_target(
        self,
        *,
        profile_name: str | None = None,
        api_url: str | None = None,
        allow_insecure_http: bool | None = None,
        project_id: UUID | str | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> ResolvedClientTarget:
        env = os.environ if environ is None else environ
        raw_p = profile_name or (env.get(ENV_PROFILE) or "").strip() or None
        name = _parse_name(raw_p) if raw_p else self.active_profile_name()
        saved = self.get_profile(name)
        saved_insecure = saved.allow_insecure_http if saved else False
        insecure = _parse_bool(
            allow_insecure_http, env.get(ENV_ALLOW_INSECURE_HTTP), saved_insecure
        )
        fallback_url = saved.api_url if saved else ""
        raw_url = (api_url or "").strip() or (env.get(ENV_API_URL) or "").strip() or fallback_url
        url = validate_api_base_url(raw_url, allow_insecure_http=insecure) if raw_url else None
        saved_pid = saved.default_project_id if saved else None
        pid = _parse_uuid(project_id, env.get(ENV_PROJECT_ID), saved_pid)
        tok, key = _env_secret(env, ENV_ADMIN_TOKEN), _env_secret(env, ENV_API_KEY)
        return ResolvedClientTarget(name, url, insecure, pid, saved, tok, key)
