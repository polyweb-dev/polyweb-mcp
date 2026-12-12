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
from contextvars import ContextVar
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
_NAME_RE: Final[re.Pattern[str]] = re.compile(PROFILE_NAME_PATTERN.removesuffix("$") + r"\Z")
_O_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_O_NONBLOCK: Final[int] = int(getattr(os, "O_NONBLOCK", 0))
_FALLBACK_LOCK = threading.Lock()
_HELD_LOCKS: ContextVar[frozenset[Path]] = ContextVar("polyweb_cred_locks", default=frozenset())
type LockHandle = tuple[Path, int | None]


class CredentialStoreError(RuntimeError):
    pass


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
    return token.strip().startswith(PROJECT_API_KEY_PREFIX)


def _is_loopback(host: str) -> bool:
    norm = host.strip("[]").lower()
    try:
        return "%" not in norm and (norm == "localhost" or ipaddress.ip_address(norm).is_loopback)
    except ValueError:
        return False


def validate_api_base_url(url: str, *, allow_insecure_http: bool = False) -> str:
    s = url.strip()
    if re.search(r"[\x00-\x1f\x7f\x85\u2028\u2029]", url) or not s or re.search(r"[\s\\;]", s):
        raise ValueError("API URL must be non-empty without control, whitespace, '\\', or ';'")
    p = urlsplit(s)
    bad = p.scheme not in {"http", "https"} or not p.hostname or p.netloc.endswith(":")
    if bad or "%" in p.netloc or p.port == 0:
        raise ValueError("API URL must use http or https with a valid host and port")
    if "@" in p.netloc or p.query or p.fragment or any(x in {".", ".."} for x in p.path.split("/")):
        raise ValueError("API URL must not contain credentials, query, fragment, or dot-segments")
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
    if not _NAME_RE.match(name):
        raise CredentialStoreError("invalid profile name")
    return name


def _check_posix_dir(path: Path, *, create: bool) -> None:
    try:
        dfd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | int(getattr(os, "O_DIRECTORY", 0)))
    except FileNotFoundError:
        if create:
            raise CredentialStoreError("cannot create config directory") from None
        return
    except OSError as exc:
        kind = {errno.ELOOP: "symlink", errno.ENOTDIR: "not a directory"}.get(exc.errno or 0, "dir")
        raise CredentialStoreError(f"refusing {kind}: {path}") from None
    try:
        st = os.fstat(dfd)
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise CredentialStoreError("config directory is not owned by current user")
        if create:
            os.fchmod(dfd, 0o700)
        elif (st.st_mode & 0o022) != 0:
            raise CredentialStoreError(f"config dir is group/other writable; run chmod 700 {path}")
    finally:
        os.close(dfd)


def _check_reg_file(st: os.stat_result, path: Path, label: str, mask: int = 0) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise CredentialStoreError(f"{label} path must be a regular file")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise CredentialStoreError(f"{label} is not owned by current user")
    if mask and os.name == "posix" and (st.st_mode & mask) != 0:
        raise CredentialStoreError(f"{label} has insecure permissions; run chmod 600 {path}")


def _read_json(path: Path, *, mask: int, label: str) -> dict[str, Any] | None:
    if path.is_symlink():
        raise CredentialStoreError(f"refusing symlink at {path}")
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        msg = f"refusing symlink at {path}" if exc.errno == errno.ELOOP else f"cannot open {label}"
        raise CredentialStoreError(msg) from None
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        _check_reg_file(os.fstat(fh.fileno()), path, label, mask)
        try:
            data = json.load(fh)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise CredentialStoreError(f"{label} file is invalid or corrupted") from None
    if not isinstance(data, dict) or type(v := data.get("version", 1)) is not int or v != 1:
        raise CredentialStoreError(f"{label} file is invalid or unsupported version")
    return data


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    if path.is_symlink():
        raise CredentialStoreError(f"refusing symlink at {path}")
    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd: int | None = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = None
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
            if os.name == "posix":
                os.fchmod(fh.fileno(), 0o600)
        os.replace(tmp, path)
    except BaseException as exc:
        with suppress(OSError):
            if fd is not None:
                os.close(fd)
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        if isinstance(exc, OSError):
            raise CredentialStoreError(f"cannot write {path.name}") from None
        raise


def _parse_entries[T: BaseModel](raw: dict[str, Any], cls: type[T], label: str) -> dict[str, T]:
    if not isinstance(entries := raw.get("profiles", {}), dict):
        raise CredentialStoreError(f"{label} file is invalid or corrupted")
    try:
        return {_parse_name(str(k)): cls.model_validate(v) for k, v in entries.items()}
    except (ValidationError, TypeError, ValueError):
        raise CredentialStoreError(f"{label} file is invalid or corrupted") from None


def _open_lock_fd(path: Path) -> int:
    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW | _O_NONBLOCK, 0o600)
        _check_reg_file(os.fstat(fd), path, "credential lock")
        os.fchmod(fd, 0o600)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except BaseException as exc:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
        if isinstance(exc, OSError):
            msg = "refusing symlink at lock" if exc.errno == errno.ELOOP else "cannot acquire lock"
            raise CredentialStoreError(msg) from None
        raise


class FileCredentialStore:
    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = d = config_dir if config_dir is not None else default_config_dir()
        self.profiles_path, self.credentials_path = d / "profiles.json", d / "credentials.json"
        self.lock_path = d / ".credentials.lock"

    def _dir(self, *, create: bool = False) -> None:
        if self.config_dir.is_symlink():
            raise CredentialStoreError(f"refusing symlink at {self.config_dir}")
        if create:
            try:
                self.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            except OSError as exc:
                if not isinstance(exc, FileExistsError):
                    raise CredentialStoreError("cannot create config directory") from None
        if os.name == "posix":
            _check_posix_dir(self.config_dir, create=create)
        elif self.config_dir.exists() and not self.config_dir.is_dir():
            raise CredentialStoreError(f"config path is not a directory: {self.config_dir}")

    def _load_profiles(self) -> tuple[str, dict[str, ProfileConfig]]:
        self._dir()
        if (raw := _read_json(self.profiles_path, mask=0o022, label="profiles")) is None:
            return DEFAULT_PROFILE_NAME, {}
        active = raw.get("active_profile", DEFAULT_PROFILE_NAME)
        profiles = _parse_entries(raw, ProfileConfig, "profiles")
        try:
            if not isinstance(active, str) or any(k != p.name for k, p in profiles.items()):
                raise ValueError
            for p in profiles.values():
                validate_api_base_url(p.api_url, allow_insecure_http=p.allow_insecure_http)
        except ValueError:
            raise CredentialStoreError("profiles file is invalid or corrupted") from None
        return _parse_name(active), profiles

    def _save_profiles(self, active: str, profiles: dict[str, ProfileConfig]) -> None:
        self._dir(create=True)
        body = {k: v.model_dump(mode="json") for k, v in sorted(profiles.items())}
        doc = {"version": 1, "active_profile": active, "profiles": body}
        _write_json_atomic(self.profiles_path, doc)

    def _load_sessions(self) -> dict[str, StoredSession]:
        self._dir()
        raw = _read_json(self.credentials_path, mask=0o077, label="credentials")
        return {} if raw is None else _parse_entries(raw, StoredSession, "credentials")

    def _save_sessions(self, sessions: dict[str, StoredSession]) -> None:
        self._dir(create=True)
        sec = ("access_token", "refresh_token", "api_key")
        body = {
            k: s.model_dump(mode="json")
            | {f: v.get_secret_value() if (v := getattr(s, f)) is not None else None for f in sec}
            for k, s in sorted(sessions.items())
        }
        _write_json_atomic(self.credentials_path, {"version": 1, "profiles": body})

    def list_profiles(self) -> list[ProfileConfig]:
        return [v for _, v in sorted(self._load_profiles()[1].items())]

    def active_profile_name(self) -> str:
        return self._load_profiles()[0]

    def set_active_profile(self, name: str) -> None:
        cleaned = _parse_name(name)
        with self.refresh_lock():
            if cleaned not in (profiles := self._load_profiles()[1]):
                raise CredentialStoreError(f"profile {cleaned!r} does not exist")
            self._save_profiles(cleaned, profiles)

    def get_profile(self, name: str | None = None) -> ProfileConfig | None:
        active, profiles = self._load_profiles()
        return profiles.get(_parse_name(name) if name is not None else active)

    def upsert_profile(self, profile: ProfileConfig, *, activate: bool = False) -> ProfileConfig:
        p = profile
        url = validate_api_base_url(p.api_url, allow_insecure_http=p.allow_insecure_http)
        norm = p.model_copy(update={"api_url": url})
        with self.refresh_lock():
            active, profiles = self._load_profiles()
            profiles[norm.name] = norm
            self._save_profiles(norm.name if activate else active, profiles)
        return norm

    def delete_profile(self, name: str) -> bool:
        cleaned = _parse_name(name)
        with self.refresh_lock():
            active, profiles = self._load_profiles()
            if rem_p := (profiles.pop(cleaned, None) is not None):
                fb = next(iter(sorted(profiles)), DEFAULT_PROFILE_NAME)
                self._save_profiles(fb if active == cleaned else active, profiles)
            if rem_s := ((sessions := self._load_sessions()).pop(cleaned, None) is not None):
                self._save_sessions(sessions)
        return rem_p or rem_s

    def load_session(self, name: str | None = None) -> StoredSession | None:
        target = _parse_name(name) if name is not None else self.active_profile_name()
        return self._load_sessions().get(target)

    def save_session(self, name: str, session: StoredSession) -> None:
        with self.refresh_lock():
            sessions = self._load_sessions()
            sessions[_parse_name(name)] = session
            self._save_sessions(sessions)

    def clear_session(self, name: str, *, clear_api_key: bool = False) -> None:
        cleaned = _parse_name(name)
        with self.refresh_lock():
            if (cur := (sessions := self._load_sessions()).get(cleaned)) is None:
                return
            if clear_api_key or cur.api_key is None:
                sessions.pop(cleaned, None)
            else:
                sessions[cleaned] = StoredSession(api_key=cur.api_key, updated_at=datetime.now(UTC))
            self._save_sessions(sessions)

    def acquire_lock(self, profile_name: str | None = None) -> LockHandle | None:
        if profile_name is not None:
            _parse_name(profile_name)
        self._dir(create=True)
        if self.lock_path.is_symlink():
            raise CredentialStoreError(f"refusing symlink at {self.lock_path}")
        if (key := self.config_dir.resolve() / ".credentials.lock") in _HELD_LOCKS.get():
            return None
        if fcntl is None:
            _FALLBACK_LOCK.acquire()
            return key, None
        return key, _open_lock_fd(self.lock_path)

    @staticmethod
    def release_lock(handle: LockHandle | None) -> None:
        if handle is None:
            return
        if (fd := handle[1]) is None:
            _FALLBACK_LOCK.release()
            return
        with suppress(OSError):
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)

    @staticmethod
    @contextmanager
    def hold_lock_context(key: Path) -> Generator[None]:
        tok = _HELD_LOCKS.set(_HELD_LOCKS.get() | {key})
        try:
            yield
        finally:
            _HELD_LOCKS.reset(tok)

    @contextmanager
    def refresh_lock(self, profile_name: str | None = None) -> Generator[None]:
        if (handle := self.acquire_lock(profile_name)) is None:
            yield
            return
        try:
            with self.hold_lock_context(handle[0]):
                yield
        finally:
            self.release_lock(handle)

    @staticmethod
    def _parse_bool(explicit: bool | None, raw: str | None, default: bool) -> bool:
        if explicit is not None or not (val := (raw or "").strip().lower()):
            return default if explicit is None else explicit
        if val in {"1", "true", "yes", "0", "false", "no"}:
            return val in {"1", "true", "yes"}
        raise CredentialStoreError(f"invalid boolean value for {ENV_ALLOW_INSECURE_HTTP}")

    @staticmethod
    def _parse_uuid(val: UUID | str | None, raw: str | None, default: UUID | None) -> UUID | None:
        if (v := val if val is not None else ((raw or "").strip() or default)) is None:
            return None
        try:
            return v if isinstance(v, UUID) else UUID(v)
        except ValueError:
            raise CredentialStoreError("invalid project_id UUID") from None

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
        active, profiles = self._load_profiles()
        name = _parse_name(raw_p) if raw_p else active
        saved = profiles.get(name)
        over = (api_url or "").strip() or (env.get(ENV_API_URL) or "").strip()
        fb_in = bool(saved and not over and saved.allow_insecure_http)
        insec = self._parse_bool(allow_insecure_http, env.get(ENV_ALLOW_INSECURE_HTTP), fb_in)
        raw_url = over or (saved.api_url if saved else "")
        url = validate_api_base_url(raw_url, allow_insecure_http=insec) if raw_url else None
        fb_pid = saved.default_project_id if saved else None
        pid = self._parse_uuid(project_id, env.get(ENV_PROJECT_ID), fb_pid)
        tok = SecretStr(v) if (v := (env.get(ENV_ADMIN_TOKEN) or "").strip()) else None
        key = SecretStr(v) if (v := (env.get(ENV_API_KEY) or "").strip()) else None
        return ResolvedClientTarget(name, url, insec, pid, saved, tok, key)
