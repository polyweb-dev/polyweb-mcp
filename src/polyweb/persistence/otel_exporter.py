"""SQLite span exporter: the database half of the exporter seam.

The exporter maps finished OpenTelemetry spans onto the ``trace_spans`` table
(one row per span; root rows double as the Activity summary). It is deliberately
the only place that knows both OTel span objects and the trace schema, so a
future OTLP/Langfuse/LangSmith exporter is a sibling class registered in
:func:`polyweb.infrastructure.observability.build_span_processors` rather
than a change to routes, services, or adapters.

Export is failure-safe by contract: a locked or unwritable database reports
``SpanExportResult.FAILURE`` and is logged without payload — it never fails (or
even slows) the user request being observed beyond the bounded flush wait. Each
batch uses one short transaction with the repository's busy-timeout discipline,
and rows are upserted by ``span_id`` so a re-export cannot duplicate a span.
"""

import asyncio
import json
import logging
import sqlite3
import threading
import weakref
from collections.abc import Sequence
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import SpanKind, StatusCode

from polyweb.models.observability import (
    INTERNAL_ATTRIBUTES,
    TRACE_CONTENT_ATTRIBUTES,
    TRACE_SAFE_EVENT_ATTRIBUTES,
    ActorType,
    TraceAttribute,
    TraceEventDetail,
    TraceOperation,
    TraceOutcome,
    TraceSpanKind,
    TraceSpanRecord,
    TraceStatusCode,
    trace_outcome_for,
)
from polyweb.models.provider_names import ProviderName
from polyweb.persistence.database_migrations import absolute_database_path
from polyweb.persistence.sqlite_fast import active_fast_executor
from polyweb.persistence.trace_policy import METADATA_ONLY_POLICY, apply_trace_policy

logger = logging.getLogger(__name__)

_SQLITE_TIMEOUT_SECONDS = 30.0

#: Exporters with an open batch connection, by weak reference. Closing the
#: owning repository releases these file handles even when an embedder never
#: shut the trace runtime down (Windows otherwise cannot remove the database).
_EXPORTERS: weakref.WeakSet[Any] = weakref.WeakSet()

_KINDS: dict[SpanKind, TraceSpanKind] = {
    SpanKind.INTERNAL: TraceSpanKind.INTERNAL,
    SpanKind.SERVER: TraceSpanKind.SERVER,
    SpanKind.CLIENT: TraceSpanKind.CLIENT,
    SpanKind.PRODUCER: TraceSpanKind.INTERNAL,
    SpanKind.CONSUMER: TraceSpanKind.INTERNAL,
}

_STATUS_CODES: dict[StatusCode, TraceStatusCode] = {
    StatusCode.UNSET: TraceStatusCode.UNSET,
    StatusCode.OK: TraceStatusCode.OK,
    StatusCode.ERROR: TraceStatusCode.ERROR,
}

# Content-bearing attributes are projected into their own summary columns; they
# are dropped from ``attributes_json`` so one fetch payload is stored once.
_CONTENT_ATTRIBUTES = TRACE_CONTENT_ATTRIBUTES
_COLUMN_CONTENT = _CONTENT_ATTRIBUTES - {TraceAttribute.REQUEST_OPTIONS}
_SKIP_ATTRS = INTERNAL_ATTRIBUTES | {TraceAttribute.ERROR_REASON}

_INSERT = """
INSERT OR REPLACE INTO trace_spans (
    span_id, trace_id, parent_span_id, user_id, project_id, actor_type,
    actor_id, name, kind, started_at, ended_at,
    duration_ms, status_code, status_message, outcome, error_type, operation,
    provider, input_text, output_json, result_count, attributes_json,
    events_json, resource_json
) VALUES (
    :span_id, :trace_id, :parent_span_id, :user_id, :project_id, :actor_type,
    :actor_id, :name, :kind, :started_at,
    :ended_at, :duration_ms, :status_code, :status_message, :outcome,
    :error_type, :operation, :provider, :input_text, :output_json,
    :result_count, :attributes_json, :events_json, :resource_json
)
"""


def _timestamp(nanoseconds: int) -> datetime:
    """Convert an OTel nanosecond timestamp into an aware UTC datetime."""

    return datetime.fromtimestamp(nanoseconds / 1_000_000_000, tz=UTC)


def _duration_ms(started: int, ended: int, monotonic_ns: object = None) -> int:
    """Return a non-negative whole-millisecond span duration.

    The monotonic duration stamped by the facade wins: wall-clock timestamps can
    step backwards (NTP or VM clock sync), which would invert ``end - start``.
    """

    if isinstance(monotonic_ns, int) and not isinstance(monotonic_ns, bool) and monotonic_ns >= 0:
        return round(monotonic_ns / 1_000_000)
    if ended < started:
        logger.warning("trace span ended before its start timestamp (wall clock stepped back)")
        return 0
    return round((ended - started) / 1_000_000)


def _jsonable(value: object) -> Any:
    """Coerce an OTel attribute value into something JSON can carry."""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return str(value)


def _attributes(span: ReadableSpan) -> dict[str, Any]:
    """Return the span's attributes as JSON-safe primitives."""

    return {str(key): _jsonable(value) for key, value in dict(span.attributes or {}).items()}


def _events(span: ReadableSpan) -> list[TraceEventDetail]:
    """Project span events (attributes included) into the stored event list."""

    return [
        TraceEventDetail(
            name=event.name,
            timestamp=_timestamp(event.timestamp),
            attributes={
                str(key): _jsonable(value) for key, value in dict(event.attributes or {}).items()
            },
        )
        for event in span.events or ()
    ]


def _operation(raw: object) -> TraceOperation | None:
    """Parse the operation attribute, tolerating unknown future operations."""

    try:
        return TraceOperation(str(raw)) if raw else None
    except ValueError:
        return None


def _resource(span: ReadableSpan) -> dict[str, Any]:
    """Project the (secret-free) resource attributes of the span's provider."""

    attributes = getattr(span.resource, "attributes", None) or {}
    return {str(key): _jsonable(value) for key, value in dict(attributes).items()}


def _error_type(span: ReadableSpan) -> str | None:
    value = (span.attributes or {}).get(TraceAttribute.ERROR_TYPE)
    return str(value) if value else None


def _span_kind(span: ReadableSpan) -> TraceSpanKind:
    return _KINDS.get(span.kind, TraceSpanKind.INTERNAL)


def _outcome(
    status: TraceStatusCode, attributes: dict[str, Any], *, is_root: bool, http_status: int | None
) -> TraceOutcome:
    """Project the span (or the whole request) onto ``success|partial|error``.

    A root span counts as failed when it recorded an error, carries a
    low-cardinality ``error.type``, or answered with an HTTP error status — a
    handled failure (``all providers failed``) must not be labelled successful.
    """

    if status is TraceStatusCode.ERROR or attributes.get(TraceAttribute.ERROR_TYPE):
        return TraceOutcome.ERROR
    if not is_root:
        return TraceOutcome.SUCCESS
    if http_status is not None and http_status >= 400:
        return TraceOutcome.ERROR
    return trace_outcome_for(
        status_code=status, partial=bool(attributes.get(TraceAttribute.RESPONSE_PARTIAL))
    )


def _http_status(attributes: dict[str, Any]) -> int | None:
    value = attributes.get(TraceAttribute.HTTP_RESPONSE_STATUS_CODE)
    return value if isinstance(value, int) else None


def _summary_attributes(attributes: dict[str, Any], *, is_root: bool) -> dict[str, Any]:
    """Return the root-summary column values (empty for child spans)."""

    if not is_root:
        return {}
    input_text = attributes.get(TraceAttribute.REQUEST_QUERY)
    if input_text is None:
        input_text = attributes.get(TraceAttribute.REQUEST_URL)
    operation = attributes.get(TraceAttribute.OPERATION)
    output = attributes.get(TraceAttribute.RESPONSE_OUTPUT_JSON)
    result_count = attributes.get(TraceAttribute.RESPONSE_RESULT_COUNT)
    user_id = attributes.get(TraceAttribute.USER_ID)
    return {
        "user_id": str(user_id) if user_id else None,
        "operation": str(operation) if operation else None,
        "input_text": str(input_text) if input_text is not None else None,
        "output_json": output if isinstance(output, str) else None,
        "result_count": int(result_count) if isinstance(result_count, (int, float)) else None,
    }


def _uuid_attribute(attributes: dict[str, Any], key: str) -> UUID | None:
    """Parse one UUID ownership attribute defensively; invalid data is ``None``."""

    raw = attributes.get(key)
    if raw is None:
        return None
    try:
        return UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        return None


def _actor_type(attributes: dict[str, Any]) -> ActorType | None:
    """Parse the actor-type ownership attribute, tolerating unknown values."""

    raw = attributes.get(TraceAttribute.ACTOR_TYPE)
    try:
        return ActorType(str(raw)) if raw else None
    except ValueError:
        return None


def _provider(attributes: dict[str, Any]) -> str | None:
    """Return the provider identity a span recorded, or ``None`` when absent.

    Every span that talks to one provider (root summary and provider children
    alike) attaches ``polyweb.provider.name``, so this reads the attribute
    for all spans rather than only the root: a fanout child must keep its own
    identity independently of the request-level summary provider.
    """

    value = attributes.get(TraceAttribute.PROVIDER)
    return str(value) if value else None


def span_record(span: ReadableSpan) -> TraceSpanRecord:
    """Project one finished OTel span into its persisted row."""

    started = span.start_time or 0
    ended = span.end_time or started
    attributes = _attributes(span)
    context = span.context
    status = _STATUS_CODES.get(span.status.status_code, TraceStatusCode.UNSET)
    is_root = span.parent is None
    summary = _summary_attributes(attributes, is_root=is_root)
    reason = attributes.get(TraceAttribute.ERROR_REASON)
    return TraceSpanRecord(
        span_id=format(context.span_id, "016x"),
        trace_id=format(context.trace_id, "032x"),
        parent_span_id=format(span.parent.span_id, "016x") if span.parent else None,
        name=span.name,
        kind=_span_kind(span),
        started_at=_timestamp(started),
        ended_at=_timestamp(ended),
        duration_ms=_duration_ms(
            started, ended, attributes.get(TraceAttribute.MONOTONIC_DURATION_NS)
        ),
        status_code=status,
        # No exception text is ever persisted: the safe projection is the
        # low-cardinality ``error_type`` that the facade records.
        status_message=reason if isinstance(reason, str) and reason else None,
        outcome=_outcome(status, attributes, is_root=is_root, http_status=_http_status(attributes)),
        error_type=_error_type(span),
        user_id=summary.get("user_id"),
        project_id=_uuid_attribute(attributes, TraceAttribute.PROJECT_ID),
        actor_type=_actor_type(attributes),
        actor_id=_uuid_attribute(attributes, TraceAttribute.ACTOR_ID),
        operation=_operation(summary.get("operation")),
        provider=_provider(attributes),
        input_text=summary.get("input_text"),
        output_json=summary.get("output_json"),
        result_count=summary.get("result_count"),
        attributes={
            key: value
            for key, value in attributes.items()
            if key not in _SKIP_ATTRS and not (is_root and key in _COLUMN_CONTENT)
        },
        events=_events(span),
        resource=_resource(span),
    )


_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%f+00:00"


def _stored_timestamp(value: datetime) -> str:
    """Render one instant as a fixed-width UTC string.

    The stored columns are read with lexicographic ordering, so every timestamp
    must have the same shape: always microseconds, always a ``+00:00`` offset.
    Without that, ``...T09:15:00Z`` sorts after ``...T09:15:00.004000Z``
    (``.`` < ``Z``) and a stage timeline would come back out of order.
    """

    return value.astimezone(UTC).strftime(_TIMESTAMP_FORMAT)


def _row(record: TraceSpanRecord) -> dict[str, Any]:
    """Render one record as SQL parameters with stable JSON serialization."""

    payload = record.model_dump(mode="json")
    payload["started_at"] = _stored_timestamp(record.started_at)
    payload["ended_at"] = _stored_timestamp(record.ended_at)
    payload["attributes_json"] = json.dumps(
        record.attributes, separators=(",", ":"), allow_nan=False, default=str
    )
    payload["events_json"] = json.dumps(
        [
            {
                "name": event.name,
                "timestamp": _stored_timestamp(event.timestamp),
                "attributes": event.attributes,
            }
            for event in record.events
        ],
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    )
    payload["resource_json"] = json.dumps(
        record.resource, separators=(",", ":"), allow_nan=False, default=str
    )
    payload["operation"] = record.operation.value if record.operation else None
    return payload


def _record_rows(records: Sequence[TraceSpanRecord]) -> list[dict[str, Any]]:
    """Validate ownership, then render every record as SQL parameters."""

    if not records:
        return []
    for record in records:
        if record.project_id is None or record.actor_type is None or record.actor_id is None:
            raise ValueError(
                "trace span records must carry project ownership and actor attribution"
            )
    return [_row(record) for record in records]


_RESOURCE_JSON_CACHE: dict[int, tuple[weakref.ref[Any], str]] = {}
_RESOURCE_JSON_CACHE_LIMIT = 128


def _resource_json(span: ReadableSpan) -> str:
    resource = getattr(span, "resource", None)
    if resource is None:
        return "{}"
    key = id(resource)
    entry = _RESOURCE_JSON_CACHE.get(key)
    if entry is not None and entry[0]() is resource:
        return entry[1]
    encoded = json.dumps(_resource(span), separators=(",", ":"), allow_nan=False, default=str)
    with suppress(TypeError):
        if len(_RESOURCE_JSON_CACHE) >= _RESOURCE_JSON_CACHE_LIMIT:
            _RESOURCE_JSON_CACHE.clear()
        _RESOURCE_JSON_CACHE[key] = (weakref.ref(resource), encoded)
    return encoded


def _events_json_direct(span: ReadableSpan, *, captures_payload: bool) -> str:
    raw_events = span.events
    if not raw_events:
        return "[]"
    rendered: list[dict[str, Any]] = []
    for event in raw_events:
        raw_attrs = event.attributes or {}
        if captures_payload:
            attrs = {str(k): _jsonable(v) for k, v in raw_attrs.items()}
        else:
            attrs = {
                str(k): _jsonable(v)
                for k, v in raw_attrs.items()
                if str(k) in TRACE_SAFE_EVENT_ATTRIBUTES
            }
        rendered.append(
            {
                "name": event.name,
                "timestamp": _stored_timestamp(_timestamp(event.timestamp)),
                "attributes": attrs,
            }
        )
    return json.dumps(rendered, separators=(",", ":"), allow_nan=False, default=str)


def _span_row_direct(
    span: ReadableSpan,
    *,
    captures_payload: bool,
    drop_status_message: bool = False,
) -> dict[str, Any] | None:
    """Project one finished span straight into SQLite parameters without Pydantic round-trips."""

    raw_attrs = span.attributes
    attributes = {str(k): _jsonable(v) for k, v in raw_attrs.items()} if raw_attrs else {}
    project_id = _uuid_attribute(attributes, TraceAttribute.PROJECT_ID)
    actor_type = _actor_type(attributes)
    actor_id = _uuid_attribute(attributes, TraceAttribute.ACTOR_ID)
    if project_id is None or actor_type is None or actor_id is None:
        return None
    started = span.start_time or 0
    ended = span.end_time or started
    context = span.context
    status = _STATUS_CODES.get(span.status.status_code, TraceStatusCode.UNSET)
    is_root = span.parent is None
    summary = _summary_attributes(attributes, is_root=is_root)
    operation = _operation(summary.get("operation"))
    filtered_attrs = {
        key: value
        for key, value in attributes.items()
        if key not in INTERNAL_ATTRIBUTES
        and key != TraceAttribute.ERROR_REASON
        and not (is_root and key in _COLUMN_CONTENT)
        and (captures_payload or key not in _CONTENT_ATTRIBUTES)
    }
    if not captures_payload:
        filtered_attrs[TraceAttribute.PAYLOAD_SUPPRESSED] = True
    reason = None if drop_status_message else attributes.get(TraceAttribute.ERROR_REASON)
    return {
        "span_id": format(context.span_id, "016x"),
        "trace_id": format(context.trace_id, "032x"),
        "parent_span_id": format(span.parent.span_id, "016x") if span.parent else None,
        "user_id": summary.get("user_id"),
        "project_id": str(project_id),
        "actor_type": actor_type.value,
        "actor_id": str(actor_id),
        "name": span.name,
        "kind": _span_kind(span).value,
        "started_at": _stored_timestamp(_timestamp(started)),
        "ended_at": _stored_timestamp(_timestamp(ended)),
        "duration_ms": _duration_ms(
            started, ended, attributes.get(TraceAttribute.MONOTONIC_DURATION_NS)
        ),
        "status_code": status.value,
        "status_message": reason if isinstance(reason, str) and reason else None,
        "outcome": _outcome(
            status, attributes, is_root=is_root, http_status=_http_status(attributes)
        ).value,
        "error_type": _error_type(span),
        "operation": operation.value if operation is not None else None,
        "provider": _provider(attributes),
        "input_text": summary.get("input_text") if captures_payload else None,
        "output_json": summary.get("output_json") if captures_payload else None,
        "result_count": summary.get("result_count"),
        "attributes_json": json.dumps(
            filtered_attrs, separators=(",", ":"), allow_nan=False, default=str
        ),
        "events_json": _events_json_direct(span, captures_payload=captures_payload),
        "resource_json": _resource_json(span),
    }


def _write_rows(connection: sqlite3.Connection, rows: Sequence[dict[str, Any]]) -> None:
    """Upsert one batch in one transaction on an already-open connection."""

    if not rows:
        return
    connection.executemany(_INSERT, rows)
    connection.commit()


_DEFAULT_SPAN_RECORD = span_record
_DEFAULT_RECORD_ROWS = _record_rows
_DEFAULT_WRITE_ROWS = _write_rows


def _close_connection(connection: sqlite3.Connection) -> None:
    """Best-effort close for interpreter/finalizer teardown."""

    with suppress(Exception):
        connection.close()


def write_trace_spans(database: Path, records: Sequence[TraceSpanRecord]) -> None:
    """Upsert span rows in one short transaction (also the fixture seed path).

    This is the raw storage path: the caller supplies the rows to persist.
    Project trace detail policy is applied by
    :class:`SQLiteSpanExporter` before it reaches this function, so fixture
    seeds can intentionally write rows of a project whose current policy is
    narrower.

    Every record must carry project ownership and actor attribution; an
    unattributed record raises ``ValueError`` before any write. The connection
    is closed explicitly: seed callers are one-shot, so a leaked handle would
    keep the database file locked (and on Windows block its owner from removing
    it).
    """

    rows = _record_rows(records)
    if not rows:
        return
    with closing(sqlite3.connect(database, timeout=_SQLITE_TIMEOUT_SECONDS)) as connection:
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = NORMAL")
        _write_rows(connection, rows)


def _capture_decision(span: ReadableSpan) -> bool:
    """Return the stamped trusted payload capture decision.

    A missing decision fails closed to metadata-only capture.
    """

    attributes = span.attributes or {}
    return attributes.get(TraceAttribute.CAPTURE_PAYLOAD) is True


def _routing_includes_scrapecreators(raw: object) -> bool:
    sc = ProviderName.SCRAPECREATORS.value
    if isinstance(raw, str):
        if sc not in raw:
            return False
        if raw == sc:
            return True
        with suppress(json.JSONDecodeError, TypeError):
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return any(str(item) == sc for item in parsed)
        return False
    if isinstance(raw, (list, tuple, set, frozenset)):
        return any(str(item) == sc for item in raw)
    return False


def _span_is_scrapecreators(span: ReadableSpan) -> bool:
    attributes = span.attributes or {}
    provider = attributes.get(TraceAttribute.PROVIDER)
    if isinstance(provider, str) and provider == ProviderName.SCRAPECREATORS.value:
        return True
    return _routing_includes_scrapecreators(attributes.get(TraceAttribute.ROUTING_PROVIDERS))


def _span_suppresses_trace(span: ReadableSpan) -> bool:
    """Return whether ``span`` mandates metadata-only storage for its entire trace."""

    attributes = span.attributes or {}
    return attributes.get(TraceAttribute.CAPTURE_PAYLOAD) is False or _span_is_scrapecreators(span)


def _suppressed_trace_ids(spans: Sequence[ReadableSpan]) -> frozenset[int]:
    return frozenset(span.context.trace_id for span in spans if _span_suppresses_trace(span))


def _sc_trace_ids_int(spans: Sequence[ReadableSpan]) -> frozenset[int]:
    return frozenset(span.context.trace_id for span in spans if _span_is_scrapecreators(span))


def _scrub_trace_ids(spans: Sequence[ReadableSpan]) -> frozenset[str]:
    return frozenset(
        format(span.context.trace_id, "032x") for span in spans if _span_suppresses_trace(span)
    )


def _parse_attrs_dict(raw_attrs_json: str) -> dict[str, Any]:
    with suppress(json.JSONDecodeError, TypeError):
        loaded = json.loads(raw_attrs_json)
        if isinstance(loaded, dict):
            return loaded
    return {}


def _attrs_include_scrapecreators(raw_attrs_json: str) -> bool:
    sc = ProviderName.SCRAPECREATORS.value
    if sc not in raw_attrs_json:
        return False
    attrs = _parse_attrs_dict(raw_attrs_json)
    return bool(attrs.get(TraceAttribute.PROVIDER) == sc) or _routing_includes_scrapecreators(
        attrs.get(TraceAttribute.ROUTING_PROVIDERS)
    )


def _attrs_marked_suppressed(raw_attrs_json: str) -> bool:
    if (
        TraceAttribute.PAYLOAD_SUPPRESSED not in raw_attrs_json
        and TraceAttribute.CAPTURE_PAYLOAD not in raw_attrs_json
    ):
        return False
    attrs = _parse_attrs_dict(raw_attrs_json)
    return (
        attrs.get(TraceAttribute.PAYLOAD_SUPPRESSED) is True
        or attrs.get(TraceAttribute.CAPTURE_PAYLOAD) is False
    )


def _row_is_scrapecreators(row: dict[str, Any]) -> bool:
    return bool(
        row.get("provider") == ProviderName.SCRAPECREATORS.value
    ) or _attrs_include_scrapecreators(str(row.get("attributes_json") or "{}"))


def _prior_suppressed_trace_ids(
    connection: sqlite3.Connection, trace_ids: frozenset[str]
) -> tuple[frozenset[str], frozenset[str]]:
    """Return trace IDs already persisted with a metadata-only or ScrapeCreators span."""

    if not trace_ids:
        return frozenset(), frozenset()
    placeholders = ",".join("?" for _ in trace_ids)
    rows = connection.execute(
        "SELECT trace_id, provider, attributes_json FROM trace_spans "
        f"WHERE trace_id IN ({placeholders})",
        tuple(trace_ids),
    ).fetchall()
    payload_ids: set[str] = set()
    sc_ids: set[str] = set()
    for tid_raw, provider, attrs_json in rows:
        tid = str(tid_raw)
        attrs_text = str(attrs_json or "{}")
        is_sc = provider == ProviderName.SCRAPECREATORS.value or _attrs_include_scrapecreators(
            attrs_text
        )
        if is_sc:
            sc_ids.add(tid)
            payload_ids.add(tid)
        elif _attrs_marked_suppressed(attrs_text):
            payload_ids.add(tid)
    return frozenset(payload_ids), frozenset(sc_ids)


_SCRUB_ATTR_DROP = _CONTENT_ATTRIBUTES | frozenset({TraceAttribute.ERROR_REASON})


def _scrub_row_dict(row: dict[str, Any], *, drop_status_message: bool) -> dict[str, Any]:
    return {
        **row,
        "input_text": None,
        "output_json": None,
        "status_message": None if drop_status_message else row["status_message"],
        "attributes_json": _scrub_attr_payloads(row["attributes_json"]),
        "events_json": _scrub_event_payloads(row["events_json"]),
    }


def _scrub_attr_payloads(raw_attrs_json: str) -> str:
    attrs = _parse_attrs_dict(raw_attrs_json)
    safe = {str(k): v for k, v in attrs.items() if str(k) not in _SCRUB_ATTR_DROP}
    safe[TraceAttribute.PAYLOAD_SUPPRESSED] = True
    return json.dumps(safe, separators=(",", ":"), allow_nan=False, default=str)


def _scrub_event_payloads(raw_events_json: str) -> str:
    events = json.loads(raw_events_json)
    if not isinstance(events, list):
        return "[]"
    scrubbed = [
        {
            **event,
            "attributes": {
                str(k): v
                for k, v in (event.get("attributes") or {}).items()
                if str(k) in TRACE_SAFE_EVENT_ATTRIBUTES
            },
        }
        for event in events
        if isinstance(event, dict)
    ]
    return json.dumps(scrubbed, separators=(",", ":"), allow_nan=False, default=str)


def _scrub_prior_trace_rows(
    connection: sqlite3.Connection,
    trace_ids: frozenset[str],
    sc_trace_ids: frozenset[str],
    written_span_ids: set[str],
) -> None:
    """Scrub sibling spans already persisted in an earlier batch for a suppressed trace."""

    if not trace_ids:
        return
    placeholders = ",".join("?" for _ in trace_ids)
    prior = connection.execute(
        "SELECT span_id, trace_id, status_message, attributes_json, events_json FROM trace_spans "
        f"WHERE trace_id IN ({placeholders})",
        tuple(trace_ids),
    ).fetchall()
    updates = [
        (
            None if str(tid) in sc_trace_ids else status_msg,
            _scrub_attr_payloads(attrs_json),
            _scrub_event_payloads(events_json),
            span_id,
        )
        for span_id, tid, status_msg, attrs_json, events_json in prior
        if span_id not in written_span_ids
    ]
    if updates:
        connection.executemany(
            "UPDATE trace_spans SET input_text = NULL, output_json = NULL, "
            "status_message = ?, attributes_json = ?, events_json = ? WHERE span_id = ?",
            updates,
        )


def _write_rows_and_scrub(
    connection: sqlite3.Connection,
    rows: Sequence[dict[str, Any]],
    scrub_traces: frozenset[str],
) -> None:
    incoming_traces = frozenset(str(r["trace_id"]) for r in rows)
    incoming_sc = frozenset(str(r["trace_id"]) for r in rows if _row_is_scrapecreators(r))
    prior_payload, prior_sc = _prior_suppressed_trace_ids(connection, incoming_traces)
    effective_payload = scrub_traces | incoming_sc | prior_payload
    effective_sc = incoming_sc | prior_sc
    final_rows = [
        _scrub_row_dict(r, drop_status_message=str(r["trace_id"]) in effective_sc)
        if str(r["trace_id"]) in effective_payload
        else r
        for r in rows
    ]
    connection.executemany(_INSERT, final_rows)
    if effective_payload:
        _scrub_prior_trace_rows(
            connection, effective_payload, effective_sc, {r["span_id"] for r in final_rows}
        )


class SQLiteSpanExporter(SpanExporter):
    """Persist finished spans into the local ``trace_spans`` table.

    One sqlite connection is reused across batches. Opening a fresh connection
    for every flushed request re-parses the schema and re-applies the pragmas
    on the batch thread; measured on the latency harness that cost dominated
    the MCP flush. Each batch still runs its own short transaction and commit,
    so the durability and one-batch-one-transaction contract is unchanged.
    """

    def __init__(self, database: Path) -> None:
        """Resolve the trace database once so exports cannot retarget it."""

        self._database = absolute_database_path(database)
        self._lock = threading.Lock()
        self._connection: sqlite3.Connection | None = None
        self._finalizer: weakref.finalize[Any, Any] | None = None
        _EXPORTERS.add(self)

    @property
    def database_path(self) -> Path:
        """Return the database this exporter writes to."""

        return self._database

    def _connection_locked(self) -> sqlite3.Connection:
        """Return the exporter's batch-thread connection, opening it once."""

        if self._connection is None:
            connection = sqlite3.connect(
                self._database,
                timeout=_SQLITE_TIMEOUT_SECONDS,
                check_same_thread=False,
            )
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA synchronous = NORMAL")
            # Match the repository's WAL checkpoint policy: the exporter is a
            # separate long-lived connection, and its commits must not trigger
            # frequent whole-WAL checkpoints either.
            connection.execute("PRAGMA cache_size = -64000")
            connection.execute("PRAGMA mmap_size = 268435456")
            connection.execute("PRAGMA temp_store = MEMORY")
            connection.execute("PRAGMA wal_autocheckpoint = 8000")
            connection.execute("PRAGMA journal_size_limit = 67108864")
            self._connection = connection
            # A provider that is never shut down must still release the file
            # handle when the exporter becomes garbage, or Windows cannot
            # remove the temporary database.
            self._finalizer = weakref.finalize(self, _close_connection, connection)
        return self._connection

    def _discard_connection_locked(self) -> None:
        """Close and forget the connection after a failed batch or shutdown."""

        connection = self._connection
        self._connection = None
        finalizer = self._finalizer
        self._finalizer = None
        if finalizer is not None:
            finalizer.detach()
        if connection is not None:
            _close_connection(connection)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Write one batch using each span's stamped capture decision.

        Spans without trusted ownership (for example a root opened before the
        handler bound its execution scope) are dropped from the batch and
        logged by count only — never with payload. A span whose payload capture is disabled is
        projected to metadata before persistence. Failures are reported, never
        raised.
        """

        try:
            rows, skipped = self._render_rows(spans)
            if skipped:
                logger.warning("trace export skipped %d unattributed span(s)", skipped)
            if not rows:
                return SpanExportResult.SUCCESS
            self._persist_rows(rows, scrub_traces=_scrub_trace_ids(spans))
        except Exception as error:
            logger.warning(
                "trace export failed for %d span(s): %s",
                len(spans),
                type(error).__name__,
                exc_info=False,
            )
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    async def aexport(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Persist one batch in a single hop on the active fast writer when available."""

        if not spans:
            return SpanExportResult.SUCCESS
        if _write_rows is _DEFAULT_WRITE_ROWS:
            executor = active_fast_executor(self._database)
            if executor is not None:
                try:
                    scrub_traces = _scrub_trace_ids(spans)

                    def _render_and_write(conn: sqlite3.Connection) -> int:
                        rows, skipped = self._render_rows(spans)
                        if rows:
                            _write_rows_and_scrub(conn, rows, scrub_traces)
                        return skipped

                    skipped = await executor.write_tx(_render_and_write)
                    if skipped:
                        logger.warning("trace export skipped %d unattributed span(s)", skipped)
                    return SpanExportResult.SUCCESS
                except RuntimeError:
                    pass
                except Exception as error:
                    logger.warning(
                        "trace export failed for %d span(s): %s",
                        len(spans),
                        type(error).__name__,
                        exc_info=False,
                    )
                    return SpanExportResult.FAILURE
        return await asyncio.to_thread(self.export, spans)

    @staticmethod
    def _render_rows(spans: Sequence[ReadableSpan]) -> tuple[list[dict[str, Any]], int]:
        suppressed = _suppressed_trace_ids(spans)
        sc_traces = _sc_trace_ids_int(spans)
        if span_record is _DEFAULT_SPAN_RECORD and _record_rows is _DEFAULT_RECORD_ROWS:
            rows: list[dict[str, Any]] = []
            skipped = 0
            for span in spans:
                tid = span.context.trace_id
                captures = _capture_decision(span) and tid not in suppressed
                row = _span_row_direct(
                    span,
                    captures_payload=captures,
                    drop_status_message=tid in sc_traces,
                )
                if row is None:
                    skipped += 1
                else:
                    rows.append(row)
            return rows, skipped
        retained: list[TraceSpanRecord] = []
        skipped = 0
        for span in spans:
            tid = span.context.trace_id
            captures = _capture_decision(span) and tid not in suppressed
            record = span_record(span)
            if record.project_id is None or record.actor_type is None or record.actor_id is None:
                skipped += 1
                continue
            if captures:
                retained.append(record)
            else:
                stripped = apply_trace_policy(record, METADATA_ONLY_POLICY)
                attrs = {**stripped.attributes, TraceAttribute.PAYLOAD_SUPPRESSED: True}
                status_msg = None if tid in sc_traces else stripped.status_message
                retained.append(
                    stripped.model_copy(update={"attributes": attrs, "status_message": status_msg})
                )
        return _record_rows(retained), skipped

    def _persist_rows(
        self,
        rows: Sequence[dict[str, Any]],
        *,
        scrub_traces: frozenset[str] = frozenset(),
    ) -> None:
        if _write_rows is _DEFAULT_WRITE_ROWS:
            executor = active_fast_executor(self._database)
            if executor is not None:
                try:
                    executor.write_tx_sync(
                        lambda conn: _write_rows_and_scrub(conn, rows, scrub_traces)
                    )
                    return
                except RuntimeError:
                    pass
        with self._lock:
            try:
                conn = self._connection_locked()
                if _write_rows is _DEFAULT_WRITE_ROWS:
                    _write_rows_and_scrub(conn, rows, scrub_traces)
                    conn.commit()
                else:
                    _write_rows(conn, rows)
            except BaseException:
                # Discard the failed transaction before another batch can
                # use this connection and commit any of its partial rows.
                self._discard_connection_locked()
                raise

    def shutdown(self) -> None:
        """Close the batch connection; every batch already committed."""

        with self._lock:
            self._discard_connection_locked()


def close_trace_exporters(database: Path) -> None:
    """Close every exporter connection bound to one database path.

    The repository calls this as it closes. An embedder can forget to shut an
    injected trace runtime down, and a persistent SQLite connection would then
    keep the file handle open (Windows refuses to remove or replace the file).
    Closing here is safe: the next export reopens the connection.
    """

    resolved = absolute_database_path(database)
    for exporter in list(_EXPORTERS):
        if exporter.database_path == resolved:
            exporter.shutdown()


__all__ = [
    "SQLiteSpanExporter",
    "close_trace_exporters",
    "span_record",
    "write_trace_spans",
]
