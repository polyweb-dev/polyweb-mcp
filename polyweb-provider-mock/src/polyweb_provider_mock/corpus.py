"""ClickHouse-ready replay corpus seam and local recordings path resolution.

Local provider and classifier replay corpora live in the gitignored
``.local-data/`` directory (overridable via ``POLYWEB_MOCK_DATA_DIR``) until a
ClickHouse backend replaces the JSONL reader behind :class:`ReplayCorpusLoader`.
Missing directories and corrupt JSONL lines fail open so CI stays clean.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

from polyweb_provider_mock.content import normalize_query, normalize_url

__all__ = [
    "DEFAULT_MOCK_DATA_DIR_NAME",
    "JsonlReplayCorpusLoader",
    "ReplayCorpusLoader",
    "ReplayCorpusRecord",
    "default_mock_data_dir",
    "normalize_corpus_key",
    "resolve_mock_data_dir",
    "resolve_recordings_dir",
]

DEFAULT_MOCK_DATA_DIR_NAME = ".local-data"
_PROJECT_DIR = Path(__file__).resolve().parents[2]
_URL_OPERATIONS = frozenset({"fetch", "extract", "scrape"})


@dataclass(frozen=True, slots=True)
class ReplayCorpusRecord:
    """One recorded search, fetch, or classifier exchange for local replay."""

    provider: str
    operation: str
    key: str
    status_code: int
    payload: Any
    recorded_at: str | None = None


@runtime_checkable
class ReplayCorpusLoader(Protocol):
    """Storage-agnostic replay corpus loader (local JSONL now, ClickHouse later)."""

    def load_records(self, provider: str, operation: str) -> tuple[ReplayCorpusRecord, ...]:
        """Return all recorded exchanges for ``(provider, operation)``."""
        ...

    def find_match(self, provider: str, operation: str, key: str) -> ReplayCorpusRecord | None:
        """Return the first recorded exchange matching ``(provider, operation, key)``."""
        ...


def default_mock_data_dir() -> Path:
    """Return ``<repo>/.local-data`` for a source checkout, else ``./.local-data``."""

    if (_PROJECT_DIR / "pyproject.toml").is_file():
        return _PROJECT_DIR.parent / DEFAULT_MOCK_DATA_DIR_NAME
    return Path.cwd() / DEFAULT_MOCK_DATA_DIR_NAME


def resolve_mock_data_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the local corpus root from ``POLYWEB_MOCK_DATA_DIR`` or default."""

    env = os.environ if environ is None else environ
    override = env.get("POLYWEB_MOCK_DATA_DIR", "").strip()
    return Path(override).expanduser() if override else default_mock_data_dir()


def _is_non_empty_dir(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def resolve_recordings_dir(default_dir: Path, environ: Mapping[str, str] | None = None) -> Path:
    """Resolve contract recordings root: env override -> local data dir -> default."""

    env = os.environ if environ is None else environ
    override = env.get("POLYWEB_RECORDINGS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    candidate = resolve_mock_data_dir(env) / "provider-recordings"
    return candidate if _is_non_empty_dir(candidate) else default_dir


def normalize_corpus_key(operation: str, key: str) -> str:
    """Normalize a corpus lookup key (URL or query) consistently with mock fixtures."""

    stripped = key.strip()
    if not stripped:
        return ""
    parts = urlsplit(stripped)
    if (parts.scheme.lower() in {"http", "https"} and parts.netloc) or (
        operation.strip().lower() in _URL_OPERATIONS
    ):
        return normalize_url(stripped)
    return normalize_query(stripped)


def _non_empty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _build_record(
    provider: str | None,
    operation: str | None,
    raw_key: str | None,
    raw_status: object,
    payload: object,
    recorded_at: object,
) -> ReplayCorpusRecord | None:
    if (
        provider is None
        or operation is None
        or raw_key is None
        or isinstance(raw_status, bool)
        or not isinstance(raw_status, int)
    ):
        return None
    op_norm = operation.lower()
    return ReplayCorpusRecord(
        provider=provider.lower(),
        operation=op_norm,
        key=normalize_corpus_key(op_norm, raw_key),
        status_code=raw_status,
        payload=payload,
        recorded_at=_non_empty_str(recorded_at),
    )


def _first_capture(captures: object) -> tuple[object, object] | None:
    if not isinstance(captures, list):
        return None
    for entry in captures:
        if isinstance(entry, Mapping) and "raw_body" in entry:
            return entry["raw_body"], entry.get("status_code")
    return None


def _extract_provider_payload(row: Mapping[str, Any]) -> tuple[object, object] | None:
    if "payload" in row:
        return row["payload"], row.get("status_code", row.get("status"))
    capture = _first_capture(row.get("http_captures"))
    if capture is not None:
        return capture[0], row.get("status_code", capture[1])
    if row.get("normalized_response") is not None:
        return row["normalized_response"], row.get("status_code")
    if row.get("error") is not None:
        return {"error": row["error"]}, row.get("status_code")
    return None


def _parse_provider_row(row: Mapping[str, Any]) -> ReplayCorpusRecord | None:
    raw_key = (
        _non_empty_str(row.get("key"))
        or _non_empty_str(row.get("url"))
        or _non_empty_str(row.get("query"))
    )
    extracted = _extract_provider_payload(row)
    if extracted is None:
        return None
    return _build_record(
        _non_empty_str(row.get("provider")),
        _non_empty_str(row.get("operation")),
        raw_key,
        extracted[1],
        extracted[0],
        row.get("recorded_at"),
    )


def _parse_jev_row(row: Mapping[str, Any]) -> ReplayCorpusRecord | None:
    request, response = row.get("request"), row.get("response")
    if not isinstance(request, Mapping) or not isinstance(response, Mapping):
        return None
    req_body = request.get("body")
    state = req_body.get("state") if isinstance(req_body, Mapping) else None
    if not isinstance(state, Mapping) or "body" not in response:
        return None
    raw_key = _non_empty_str(state.get("url")) or _non_empty_str(state.get("query"))
    return _build_record(
        _non_empty_str(row.get("provider")) or "systemone-jev",
        _non_empty_str(row.get("operation")) or "classify",
        raw_key,
        response.get("status"),
        response["body"],
        row.get("recorded_at"),
    )


def _iter_jsonl_records(path: Path) -> Iterator[ReplayCorpusRecord]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, Mapping):
            continue
        record = (
            _parse_provider_row(parsed)
            if isinstance(parsed.get("provider"), str) and isinstance(parsed.get("operation"), str)
            else _parse_jev_row(parsed)
        )
        if record is not None:
            yield record


class JsonlReplayCorpusLoader:
    """Fail-open JSONL implementation of :class:`ReplayCorpusLoader`."""

    def __init__(
        self, data_dir: Path | None = None, *, environ: Mapping[str, str] | None = None
    ) -> None:
        self.data_dir: Path = data_dir if data_dir is not None else resolve_mock_data_dir(environ)

    def _jsonl_files(self) -> tuple[Path, ...]:
        try:
            if not self.data_dir.is_dir():
                return ()
            return tuple(sorted(p for p in self.data_dir.rglob("*.jsonl") if p.is_file()))
        except OSError:
            return ()

    def load_records(self, provider: str, operation: str) -> tuple[ReplayCorpusRecord, ...]:
        """Return all valid records for ``(provider, operation)`` in deterministic order."""

        provider_norm = provider.strip().lower()
        operation_norm = operation.strip().lower()
        if not provider_norm or not operation_norm:
            return ()
        return tuple(
            record
            for path in self._jsonl_files()
            for record in _iter_jsonl_records(path)
            if record.provider == provider_norm and record.operation == operation_norm
        )

    def find_match(self, provider: str, operation: str, key: str) -> ReplayCorpusRecord | None:
        """Return the first matching record for ``(provider, operation, key)``, or ``None``."""

        target_key = normalize_corpus_key(operation, key)
        if not target_key:
            return None
        for record in self.load_records(provider, operation):
            if record.key == target_key:
                return record
        return None
