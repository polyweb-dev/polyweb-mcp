"""ClickHouse-ready replay corpus seam and local recordings path resolution.

Local provider and classifier replay corpora live in the gitignored
``.local-data/`` directory (overridable via ``POLYWEB_MOCK_DATA_DIR``) until a
ClickHouse backend replaces the JSONL reader behind :class:`ReplayCorpusLoader`.
Missing directories, external symlinks, and corrupt JSONL lines fail open so CI
stays clean.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeGuard, runtime_checkable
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


def _with_provider(base: Path, provider: str) -> Path:
    return base / provider if provider else base


def _has_recording_files(path: Path, pattern: str) -> bool:
    try:
        return path.is_dir() and any(p.is_file() for p in path.glob(pattern))
    except OSError:
        return False


def resolve_recordings_dir(
    default_dir: Path,
    environ: Mapping[str, str] | None = None,
    *,
    provider: str | None = None,
) -> Path:
    """Resolve contract recordings root or provider subdir: env -> local data -> default."""
    env = os.environ if environ is None else environ
    subpath = provider.strip() if provider is not None else ""
    override = env.get("POLYWEB_RECORDINGS_DIR", "").strip()
    if override:
        return _with_provider(Path(override).expanduser(), subpath)
    local_root = resolve_mock_data_dir(env) / "provider-recordings"
    candidate = _with_provider(local_root, subpath)
    pattern = "*.json" if subpath else "*/*.json"
    if _has_recording_files(candidate, pattern):
        return candidate
    return _with_provider(default_dir, subpath)


def _classify_url(text: str) -> bool | None:
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    return parts.scheme.lower() in {"http", "https"} and bool(parts.netloc)


def normalize_corpus_key(operation: str, key: str) -> str:
    """Normalize a corpus lookup key (URL or query) consistently with mock fixtures."""
    stripped = key.strip()
    if not stripped:
        return ""
    is_url_op = operation.strip().lower() in _URL_OPERATIONS
    is_http = _classify_url(stripped)
    if is_http is None:
        return stripped if is_url_op else normalize_query(stripped)
    return normalize_url(stripped) if (is_url_op or is_http) else normalize_query(stripped)


def _first_str(*values: object) -> str | None:
    return next((v.strip() for v in values if isinstance(v, str) and v.strip()), None)


def _first_present(*values: object) -> object:
    return next((v for v in values if v is not None), None)


def _is_int_status(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _build_record(
    provider: str | None,
    operation: str | None,
    raw_key: str | None,
    raw_status: object,
    payload: object,
    recorded_at: object,
) -> ReplayCorpusRecord | None:
    if provider is None or operation is None or raw_key is None or not _is_int_status(raw_status):
        return None
    op_norm = operation.lower()
    return ReplayCorpusRecord(
        provider=provider.lower(),
        operation=op_norm,
        key=normalize_corpus_key(op_norm, raw_key),
        status_code=raw_status,
        payload=payload,
        recorded_at=_first_str(recorded_at),
    )


def _first_capture(captures: object) -> tuple[object, object] | None:
    if not isinstance(captures, list):
        return None
    for entry in captures:
        if isinstance(entry, Mapping) and "raw_body" in entry:
            return entry["raw_body"], entry.get("status_code")
    return None


def _extract_provider_payload(row: Mapping[str, Any]) -> tuple[object, object] | None:
    raw_status, fallback = row.get("status_code"), row.get("status")
    if "payload" in row:
        return row["payload"], _first_present(raw_status, fallback)
    if isinstance(resp := row.get("response"), Mapping) and "body" in resp:
        return resp["body"], _first_present(
            raw_status, resp.get("status"), resp.get("status_code"), fallback
        )
    if (capture := _first_capture(row.get("http_captures"))) is not None:
        return capture[0], _first_present(raw_status, capture[1], fallback)
    if row.get("normalized_response") is not None:
        return row["normalized_response"], _first_present(raw_status, fallback)
    if row.get("error") is not None:
        return {"error": row["error"]}, _first_present(raw_status, fallback)
    return None


def _request_key(request: object) -> str | None:
    if not isinstance(request, Mapping) or not isinstance(body := request.get("body"), Mapping):
        return None
    if (key := _first_str(body.get("query"), body.get("input"))) is not None:
        return key
    raw_input: object = body.get("input")
    if isinstance(raw_input, list):
        items: list[str] = [s.strip() for s in raw_input if isinstance(s, str) and s.strip()]
        return "||".join(items) if items else None
    return None


def _parse_provider_row(row: Mapping[str, Any]) -> ReplayCorpusRecord | None:
    extracted = _extract_provider_payload(row)
    if extracted is None:
        return None
    key = _first_str(
        row.get("key"), row.get("url"), row.get("query"), _request_key(row.get("request"))
    )
    return _build_record(
        _first_str(row.get("provider")),
        _first_str(row.get("operation")),
        key,
        extracted[1],
        extracted[0],
        row.get("recorded_at"),
    )


def _jev_state(request: object) -> Mapping[str, Any] | None:
    if not isinstance(request, Mapping) or not isinstance(request.get("body"), Mapping):
        return None
    state = request["body"].get("state")
    return state if isinstance(state, Mapping) else None


def _parse_jev_row(row: Mapping[str, Any]) -> ReplayCorpusRecord | None:
    state, response = _jev_state(row.get("request")), row.get("response")
    if state is None or not isinstance(response, Mapping) or "body" not in response:
        return None
    return _build_record(
        _first_str(row.get("provider"), "systemone-jev"),
        _first_str(row.get("operation"), "classify"),
        _first_str(state.get("url"), state.get("query")),
        response.get("status"),
        response["body"],
        row.get("recorded_at"),
    )


def _parse_jsonl_line(raw_line: str) -> ReplayCorpusRecord | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    return _parse_provider_row(parsed) or _parse_jev_row(parsed)


def _iter_jsonl_records(path: Path) -> Iterator[ReplayCorpusRecord]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            for raw_line in fh:
                record = _parse_jsonl_line(raw_line)
                if record is not None:
                    yield record
    except (OSError, UnicodeDecodeError):
        return


def _is_contained_file(path: Path, root_resolved: Path) -> bool:
    try:
        resolved = path.resolve()
        return resolved.is_relative_to(root_resolved) and resolved.is_file()
    except (OSError, RuntimeError):
        return False


class JsonlReplayCorpusLoader:
    """Fail-open JSONL implementation of :class:`ReplayCorpusLoader`."""

    def __init__(
        self, data_dir: Path | None = None, *, environ: Mapping[str, str] | None = None
    ) -> None:
        self.data_dir: Path = data_dir if data_dir is not None else resolve_mock_data_dir(environ)

    def _jsonl_files(self) -> tuple[Path, ...]:
        try:
            root = self.data_dir.resolve()
            if not root.is_dir():
                return ()
            return tuple(sorted(p for p in root.rglob("*.jsonl") if _is_contained_file(p, root)))
        except (OSError, RuntimeError):
            return ()

    def _iter_matching_records(self, provider: str, operation: str) -> Iterator[ReplayCorpusRecord]:
        target = (provider.strip().lower(), operation.strip().lower())
        if not all(target):
            return
        for path in self._jsonl_files():
            for record in _iter_jsonl_records(path):
                if (record.provider, record.operation) == target:
                    yield record

    def load_records(self, provider: str, operation: str) -> tuple[ReplayCorpusRecord, ...]:
        """Return all valid records for ``(provider, operation)`` in deterministic order."""
        return tuple(self._iter_matching_records(provider, operation))

    def find_match(self, provider: str, operation: str, key: str) -> ReplayCorpusRecord | None:
        """Return the first matching record for ``(provider, operation, key)``, or ``None``."""
        target_key = normalize_corpus_key(operation, key)
        if not target_key:
            return None
        return next(
            (r for r in self._iter_matching_records(provider, operation) if r.key == target_key),
            None,
        )
