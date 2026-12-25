"""Canonical ScrapeCreators endpoint inventory and OpenAPI drift verifier.

Aggregates the four family route tables into immutable lookup indexes covering
all 214 operations (211 paths, 39 OpenAPI tags across 34 resource groups, 36
cacheable routes, 3 JSON POST overflow fallbacks, 4 internal account routes,
and 3 deferred routes).
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

from polyweb.models.scrapecreators.descriptor import (
    SCRAPECREATORS_CACHE_MAX_AGE_VALUES,
    SCRAPECREATORS_OPENAPI_SHA256,
    ScrapeCreatorsHttpMethod,
    ScrapeCreatorsRouteDescriptor,
)
from polyweb.models.scrapecreators.routes_creator_media import CREATOR_MEDIA_ROUTES
from polyweb.models.scrapecreators.routes_meta_professional import META_PROFESSIONAL_ROUTES
from polyweb.models.scrapecreators.routes_microblog_search import MICROBLOG_SEARCH_ROUTES
from polyweb.models.scrapecreators.routes_video_social import VIDEO_SOCIAL_ROUTES

_HTTP_METHODS: Final[frozenset[str]] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

ALL_ROUTES: Final[tuple[ScrapeCreatorsRouteDescriptor, ...]] = (
    VIDEO_SOCIAL_ROUTES + META_PROFESSIONAL_ROUTES + MICROBLOG_SEARCH_ROUTES + CREATOR_MEDIA_ROUTES
)


def _register_search_route(
    route: ScrapeCreatorsRouteDescriptor,
    search_routes: dict[tuple[str, str], ScrapeCreatorsRouteDescriptor],
    default_search: dict[str, str],
) -> None:
    s_key = (route.platform, route.resource)
    if s_key in search_routes:
        raise ValueError(f"Duplicate ScrapeCreators search selector: {s_key!r}")
    search_routes[s_key] = route
    if route.default_search_resource:
        if route.platform in default_search:
            raise ValueError(f"Ambiguous default search resource for {route.platform!r}")
        default_search[route.platform] = route.resource


def _register_fetch_route(
    route: ScrapeCreatorsRouteDescriptor,
    fetch_routes: dict[tuple[str, str], ScrapeCreatorsRouteDescriptor],
    host_to_platform: dict[str, str],
) -> None:
    f_key = (route.platform, route.resource)
    if f_key in fetch_routes:
        raise ValueError(f"Duplicate ScrapeCreators fetch selector: {f_key!r}")
    fetch_routes[f_key] = route
    for host in route.matcher.hosts:
        prev = host_to_platform.get(host)
        if prev is not None and prev != route.platform:
            raise ValueError(f"Ambiguous host {host!r}: {prev!r} vs {route.platform!r}")
        host_to_platform[host] = route.platform


def _build_indexes(
    routes: tuple[ScrapeCreatorsRouteDescriptor, ...],
) -> tuple[
    Mapping[tuple[ScrapeCreatorsHttpMethod, str], ScrapeCreatorsRouteDescriptor],
    Mapping[str, ScrapeCreatorsRouteDescriptor],
    Mapping[tuple[str, str], ScrapeCreatorsRouteDescriptor],
    Mapping[str, str],
    Mapping[tuple[str, str], ScrapeCreatorsRouteDescriptor],
    Mapping[str, str],
    Mapping[str, ScrapeCreatorsRouteDescriptor],
]:
    by_method_path: dict[tuple[ScrapeCreatorsHttpMethod, str], ScrapeCreatorsRouteDescriptor] = {}
    by_id: dict[str, ScrapeCreatorsRouteDescriptor] = {}
    search_routes: dict[tuple[str, str], ScrapeCreatorsRouteDescriptor] = {}
    default_search: dict[str, str] = {}
    fetch_routes: dict[tuple[str, str], ScrapeCreatorsRouteDescriptor] = {}
    host_to_platform: dict[str, str] = {}
    post_fallbacks: dict[str, ScrapeCreatorsRouteDescriptor] = {}

    for route in routes:
        key = (route.method, route.path)
        if key in by_method_path:
            raise ValueError(f"Duplicate ScrapeCreators operation: {key!r}")
        if route.route_id in by_id:
            raise ValueError(f"Duplicate ScrapeCreators route_id: {route.route_id!r}")
        by_method_path[key] = route
        by_id[route.route_id] = route
        if route.is_post_fallback:
            post_fallbacks[route.path] = route
        elif route.primitive == "search":
            _register_search_route(route, search_routes, default_search)
        elif route.primitive == "fetch":
            _register_fetch_route(route, fetch_routes, host_to_platform)

    return (
        MappingProxyType(by_method_path),
        MappingProxyType(by_id),
        MappingProxyType(search_routes),
        MappingProxyType(default_search),
        MappingProxyType(fetch_routes),
        MappingProxyType(host_to_platform),
        MappingProxyType(post_fallbacks),
    )


(
    ROUTE_BY_METHOD_PATH,
    ROUTE_BY_ID,
    SEARCH_ROUTES,
    DEFAULT_SEARCH_RESOURCE_BY_PLATFORM,
    FETCH_ROUTES,
    FETCH_HOST_TO_PLATFORM,
    POST_FALLBACK_ROUTES,
) = _build_indexes(ALL_ROUTES)


def _group_fetch_by_platform(
    routes: Mapping[tuple[str, str], ScrapeCreatorsRouteDescriptor],
) -> Mapping[str, tuple[ScrapeCreatorsRouteDescriptor, ...]]:
    grouped: dict[str, list[ScrapeCreatorsRouteDescriptor]] = defaultdict(list)
    for route in routes.values():
        grouped[route.platform].append(route)
    return MappingProxyType({k: tuple(v) for k, v in grouped.items()})


FETCH_ROUTES_BY_PLATFORM: Final[Mapping[str, tuple[ScrapeCreatorsRouteDescriptor, ...]]] = (
    _group_fetch_by_platform(FETCH_ROUTES)
)
CACHEABLE_ROUTES: Final[tuple[ScrapeCreatorsRouteDescriptor, ...]] = tuple(
    route for route in ALL_ROUTES if route.freshness.supports_cache_max_age
)
INTERNAL_ROUTES: Final[tuple[ScrapeCreatorsRouteDescriptor, ...]] = tuple(
    route for route in ALL_ROUTES if route.primitive == "internal"
)
DEFERRED_ROUTES: Final[tuple[ScrapeCreatorsRouteDescriptor, ...]] = tuple(
    route for route in ALL_ROUTES if route.primitive == "deferred"
)
PINNED_OPENAPI_OPERATIONS: Final[frozenset[tuple[str, str]]] = frozenset(ROUTE_BY_METHOD_PATH)


def _record_schema_enum(
    enums: dict[str, tuple[str, ...]],
    name: str,
    schema: object,
) -> None:
    if isinstance(schema, Mapping) and isinstance(schema.get("enum"), list):
        enums[name] = tuple(str(v) for v in schema["enum"])


def _extract_body_params(
    op: Mapping[str, Any],
    names: set[str],
    enums: dict[str, tuple[str, ...]],
    required: set[str],
) -> None:
    request_body = op.get("requestBody")
    if not isinstance(request_body, Mapping):
        return
    content = request_body.get("content")
    app_json = content.get("application/json") if isinstance(content, Mapping) else None
    schema = app_json.get("schema") if isinstance(app_json, Mapping) else None
    if not isinstance(schema, Mapping):
        return
    raw_req = schema.get("required")
    if isinstance(raw_req, list):
        required.update(str(item) for item in raw_req if isinstance(item, str))
    props = schema.get("properties")
    if not isinstance(props, Mapping):
        return
    for prop_name, prop_schema in props.items():
        if isinstance(prop_name, str):
            names.add(prop_name)
            _record_schema_enum(enums, prop_name, prop_schema)


def _extract_openapi_op_params(
    op: Mapping[str, Any],
) -> tuple[set[str], dict[str, tuple[str, ...]], set[str]]:
    """Extract wire parameter names, string enums, and required flags from an OpenAPI op."""
    names: set[str] = set()
    enums: dict[str, tuple[str, ...]] = {}
    required: set[str] = set()
    for param in op.get("parameters", ()):
        if isinstance(param, Mapping) and isinstance(param.get("name"), str):
            name = str(param["name"])
            names.add(name)
            if param.get("required") is True:
                required.add(name)
            _record_schema_enum(enums, name, param.get("schema"))
    _extract_body_params(op, names, enums, required)
    return names, enums, required


def _compare_operation_enums(
    method: str,
    path: str,
    descriptor: ScrapeCreatorsRouteDescriptor,
    op_enums: Mapping[str, tuple[str, ...]],
) -> list[str]:
    findings: list[str] = []
    checked_wires: set[str] = set()
    if descriptor.freshness.supports_cache_max_age:
        checked_wires.add("cache_max_age")
        actual_cache = op_enums.get("cache_max_age")
        if actual_cache != SCRAPECREATORS_CACHE_MAX_AGE_VALUES:
            findings.append(
                f"{method} {path} param 'cache_max_age': enum drift "
                f"(openapi={actual_cache!r}, descriptor={SCRAPECREATORS_CACHE_MAX_AGE_VALUES!r})"
            )
    for opt_name, expected_vals in descriptor.enum_constraints:
        wire_name = descriptor.wire_param_for(opt_name)
        if wire_name is None:
            continue
        checked_wires.add(wire_name)
        actual_vals = op_enums.get(wire_name)
        if actual_vals != expected_vals:
            findings.append(
                f"{method} {path} param {wire_name!r}: enum drift "
                f"(openapi={actual_vals!r}, descriptor={expected_vals!r})"
            )
    if descriptor.exposure == "enabled":
        unreviewed = sorted(set(op_enums) - checked_wires)
        if unreviewed:
            findings.append(f"{method} {path}: OpenAPI added unreviewed enum params {unreviewed}")
    return findings


def _compare_operation_params(
    method: str,
    path: str,
    descriptor: ScrapeCreatorsRouteDescriptor,
    op: Mapping[str, Any],
) -> list[str]:
    """Compare one OpenAPI operation's params, required flags, cache flag, and enums."""
    findings: list[str] = []
    op_params, op_enums, op_required = _extract_openapi_op_params(op)
    expected = set(descriptor.all_openapi_wire_params)
    missing = sorted(expected - op_params)
    extra = sorted(op_params - expected)
    if missing:
        findings.append(f"{method} {path}: descriptor expects removed OpenAPI params {missing}")
    if extra:
        findings.append(f"{method} {path}: OpenAPI added unreviewed params {extra}")
    unexpected_req = sorted(op_required - descriptor.allowed_openapi_required_params)
    if unexpected_req:
        findings.append(f"{method} {path}: OpenAPI newly required params {unexpected_req}")
    has_cache = "cache_max_age" in op_params
    if has_cache != descriptor.freshness.supports_cache_max_age:
        findings.append(
            f"{method} {path}: cache_max_age mismatch "
            f"(openapi={has_cache}, descriptor={descriptor.freshness.supports_cache_max_age})"
        )
    findings.extend(_compare_operation_enums(method, path, descriptor, op_enums))
    return findings


def _collect_openapi_ops(raw_paths: Mapping[str, Any]) -> dict[tuple[str, str], Mapping[str, Any]]:
    seen: dict[tuple[str, str], Mapping[str, Any]] = {}
    for path, path_item in raw_paths.items():
        if not isinstance(path, str) or not isinstance(path_item, Mapping):
            continue
        for method, operation in path_item.items():
            upper = method.upper()
            if upper in _HTTP_METHODS and isinstance(operation, Mapping):
                seen[(upper, path)] = operation
    return seen


def verify_openapi_snapshot(
    openapi_doc: Mapping[str, Any],
    *,
    raw_bytes: bytes | None = None,
) -> tuple[str, ...]:
    """Verify a ScrapeCreators OpenAPI document against the pinned inventory.

    Returns an empty tuple when the snapshot matches the pinned SHA-256 (when
    ``raw_bytes`` is supplied), operation set, ``cache_max_age`` flags and
    enum buckets, parameter names, required flags, and declared enums.
    """
    findings: list[str] = []
    if raw_bytes is not None:
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if digest != SCRAPECREATORS_OPENAPI_SHA256:
            findings.append(
                f"OpenAPI SHA-256 drift: expected {SCRAPECREATORS_OPENAPI_SHA256}, got {digest}"
            )

    raw_paths = openapi_doc.get("paths")
    if not isinstance(raw_paths, Mapping):
        findings.append("OpenAPI document is missing a valid 'paths' object")
        return tuple(findings)

    seen_ops = _collect_openapi_ops(raw_paths)
    expected_ops: set[tuple[str, str]] = set(ROUTE_BY_METHOD_PATH)
    actual_ops = set(seen_ops)
    for method, path in sorted(actual_ops - expected_ops):
        findings.append(f"Unreviewed OpenAPI operation added: {method} {path}")
    for method, path in sorted(expected_ops - actual_ops):
        findings.append(f"Pinned OpenAPI operation removed: {method} {path}")

    for (method, path), descriptor in sorted(ROUTE_BY_METHOD_PATH.items()):
        op = seen_ops.get((method, path))
        if op is not None:
            findings.extend(_compare_operation_params(method, path, descriptor, op))

    return tuple(findings)
