"""Pure progressive discovery catalog for ``providerOptions`` across MCP and CLI."""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel

from polyweb.infrastructure.schema_compact import compact_json_schema
from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.models.provider_options import FetchProviderOptions, SearchProviderOptions

type Operation = Literal["search", "fetch"]
type Surface = Literal["mcp", "cli"]

_OPERATIONS: dict[Operation, type[BaseModel]] = {
    "search": SearchProviderOptions,
    "fetch": FetchProviderOptions,
}
_REQUEST_MODELS: dict[Operation, type[BaseModel]] = {"search": SearchRequest, "fetch": FetchRequest}

_PROVIDER_SUMMARIES: Mapping[tuple[Operation, str], str] = {
    ("search", "brave"): "Web search & llm_context, freshness, location, goggles, token caps",
    ("search", "exa"): "Neural/deep search, category, published date bounds, inline contents",
    ("search", "firecrawl"): "Web/news/images/alexandria search, tbs recency, scrape_options",
    ("search", "keenable"): "Pro/realtime search, site filter, published/acquired date bounds",
    ("search", "parallel"): "Objective/multi-query search, advanced_settings source/fetch policy",
    ("search", "serper"): "Google verticals (news, scholar, patents, images, videos, maps), tbs",
    ("search", "tavily"): "Topic (general/news/finance), time_range/days/dates, search_depth",
    ("search", "tinyfish"): "recency_minutes or date bounds, domain_type (web/news/research_paper)",
    ("search", "you"): "Freshness, safesearch, boost/include/exclude domains, livecrawl",
    ("fetch", "exa"): "Contents extraction: text, highlights, summary, extras, subpages",
    ("fetch", "firecrawl"): "Scrape formats, only_main_content, browser actions, parsers, proxy",
    ("fetch", "keenable"): "Live fetch toggle and extraction prompt",
    ("fetch", "parallel"): "Objective-guided extraction, full_content, fetch_policy",
    ("fetch", "serper"): "Webpage scrape toggles: include_markdown, include_links/images/videos",
    ("fetch", "tavily"): "extract_depth (basic/advanced), format (markdown/text), query",
    ("fetch", "tinyfish"): "format, CSS include/exclude_selectors, highlights, cache headers",
    ("fetch", "you"): "formats (markdown/html/metadata), crawl_timeout, max_age",
}

_PROVIDER_NOTES: Mapping[tuple[Operation, str], tuple[str, ...]] = {
    ("search", "brave"): (
        "summary=true is only supported when search_type='web' (not 'llm_context').",
        "goggles accepts a string or <=3 items; location latitude/longitude must be paired.",
    ),
    ("search", "exa"): (
        "user_location object requires latitude and longitude together when coordinates are set.",
    ),
    ("search", "firecrawl"): (
        "include_domains and exclude_domains are mutually exclusive.",
        "category 'gov' cannot be combined with other categories.",
    ),
    ("search", "tinyfish"): (
        "recency_minutes cannot be combined with after_date or before_date.",
        "pub_year_min must not exceed pub_year_max.",
    ),
    ("search", "you"): (
        "include_domains cannot be combined with exclude_domains or boost_domains.",
        "extraction.highlights needs mode='highlights'; full_page needs mode='full_page'.",
    ),
}

_QUERY_SYNONYMS: Mapping[str, tuple[str, ...]] = {
    "recency": ("recency", "time_range", "freshness", "tbs", "published", "date", "days"),
    "fresh": ("freshness", "recency", "time_range", "tbs", "live", "livecrawl", "max_age"),
    "date": ("date", "published", "acquired", "time_range", "freshness", "tbs", "days", "year"),
    "domain": ("domain", "site", "source_policy"),
    "vertical": ("search_type", "category", "categories", "topic", "sources", "domain_type"),
    "scrape": ("scrape", "formats", "only_main_content", "actions", "selectors", "markdown"),
    "extract": ("extract", "extraction", "formats", "highlights", "summary", "text", "markdown"),
    "pdf": ("pdf", "parsers", "pages"),
    "browser": ("actions", "wait_for", "mobile", "proxy", "viewport"),
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_DEFAULT_MAX_ROUTES = 5


@dataclass(frozen=True, slots=True)
class ProviderRouteEntry:
    """One route in a high-cardinality provider catalog (e.g. ScrapeCreators)."""

    platform: str
    resource: str | None
    summary: str
    options: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    example: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"platform": self.platform, "summary": self.summary}
        if self.resource is not None:
            out["resource"] = self.resource
        if self.options:
            out["options"] = list(self.options)
        if self.example is not None:
            out["example"] = dict(self.example)
        return out


_ROUTE_CATALOG_LOCK = threading.Lock()
_ROUTE_CATALOGS: dict[tuple[Operation, str], tuple[ProviderRouteEntry, ...]] = {}


def register_route_catalog(
    operation: Operation, provider: str, routes: Sequence[ProviderRouteEntry]
) -> None:
    """Register route metadata for progressive discovery of a high-cardinality provider."""
    clean = provider.strip().lower()
    if not clean:
        raise ValueError("provider name must not be empty")
    with _ROUTE_CATALOG_LOCK:
        _ROUTE_CATALOGS[(operation, clean)] = tuple(routes)


def unregister_route_catalog(operation: Operation, provider: str) -> None:
    """Remove a previously registered route catalog (useful for test isolation)."""
    with _ROUTE_CATALOG_LOCK:
        _ROUTE_CATALOGS.pop((operation, provider.strip().lower()), None)


def _snapshot_route_catalogs(
    extra: Mapping[tuple[Operation, str], Sequence[ProviderRouteEntry]] | None = None,
) -> dict[tuple[Operation, str], Sequence[ProviderRouteEntry]]:
    with _ROUTE_CATALOG_LOCK:
        snap: dict[tuple[Operation, str], Sequence[ProviderRouteEntry]] = dict(_ROUTE_CATALOGS)
    return {**snap, **extra} if extra else snap


def _is_object_type(node: Mapping[str, Any]) -> bool:
    t = node.get("type")
    return (isinstance(t, str) and t == "object") or (isinstance(t, list) and "object" in t)


def _unwrap_model_type(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    if get_origin(annotation) in (Union, UnionType):
        return next(
            (a for a in get_args(annotation) if isinstance(a, type) and issubclass(a, BaseModel)),
            None,
        )
    return None


@lru_cache(maxsize=4)
def provider_option_models(operation: Operation) -> dict[str, type[BaseModel]]:
    """Return canonical ``{provider_id: PydanticModel}`` for ``search`` or ``fetch``."""
    return {
        name: model
        for name, field in _OPERATIONS[operation].model_fields.items()
        if (model := _unwrap_model_type(field.annotation)) is not None
    }


def request_model_for(operation: Operation) -> type[BaseModel]:
    return _REQUEST_MODELS[operation]


def valid_provider_ids(
    operation: Operation,
    *,
    route_catalogs: Mapping[tuple[Operation, str], Sequence[ProviderRouteEntry]] | None = None,
) -> tuple[str, ...]:
    """Canonical provider IDs supporting ``providerOptions`` or route catalogs for ``operation``."""
    catalogs = _snapshot_route_catalogs(route_catalogs)
    declared = list(provider_option_models(operation))
    extra = sorted(p for op, p in catalogs if op == operation and p not in declared)
    return tuple([*declared, *extra])


@lru_cache(maxsize=32)
def compacted_provider_schema(operation: Operation, provider: str) -> dict[str, Any]:
    """Return the compacted JSON Schema for one declared provider option model."""
    model = provider_option_models(operation)[provider]
    schema = compact_json_schema(model.model_json_schema(), drop_object_defaults=True)
    schema.pop("description", None)
    return schema


def build_compact_tool_schema(
    operation: Operation, raw_schema: Mapping[str, Any], *, discovery_hint: str
) -> dict[str, Any]:
    """Build the compacted advertised MCP ``inputSchema`` for ``search`` or ``fetch``."""
    compacted = compact_json_schema(dict(raw_schema), drop_object_defaults=True)
    request = compacted.get("properties", {}).get("request")
    if isinstance(request, dict) and isinstance(props := request.get("properties"), dict):
        providers = ", ".join(valid_provider_ids(operation))
        props["providerOptions"] = {
            "type": "object",
            "additionalProperties": True,
            "description": (
                f"Provider-native {operation} options keyed by ID ({providers}). {discovery_hint}"
            ),
        }
        if isinstance(props.get("project_id"), dict):
            props["project_id"]["description"] = (
                "Optional; project API keys default to their own project."
            )
        if isinstance(props.get("routing"), dict):
            props["routing"].pop("description", None)
    return compacted


def _provider_summary(operation: Operation, provider: str) -> str:
    if (operation, provider) in _PROVIDER_SUMMARIES:
        return _PROVIDER_SUMMARIES[(operation, provider)]
    doc = (provider_option_models(operation)[provider].__doc__ or "").strip()
    return doc.splitlines()[0] if doc else f"{provider} {operation} options"


def _query_terms(query: str) -> tuple[set[str], set[str]]:
    raw_tokens: set[str] = {str(t) for t in _TOKEN_RE.findall(query.lower())}
    expanded: set[str] = set(raw_tokens)
    for token in raw_tokens:
        for key, syns in _QUERY_SYNONYMS.items():
            if token == key or token.startswith(key):
                expanded.update(syns)
    return raw_tokens, expanded


def _collect_schema_text(node: Any) -> str:
    parts: list[str] = []

    def walk(val: Any) -> None:
        if isinstance(val, dict):
            for key, item in val.items():
                if key in ("description", "const") and isinstance(item, str):
                    parts.append(item)
                elif key == "enum" and isinstance(item, list):
                    parts.extend(str(x) for x in item if x is not None)
                elif key == "properties" and isinstance(item, dict):
                    parts.extend(item)
                    for sub in item.values():
                        walk(sub)
                else:
                    walk(item)
        elif isinstance(val, list):
            for item in val:
                walk(item)

    walk(node)
    return " ".join(parts).lower()


def _obj_schema(props: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "properties": dict(props)}


def _score_term(term: str, exact: bool, partial: bool, toks: set[str], hay: str, hi: int) -> int:
    if exact:
        return hi
    if partial:
        return hi - 2 if hi == 6 else 6
    return 3 if term in toks else (2 if term in hay else 0)


def _field_score(name: str, fschema: Mapping[str, Any], raw: set[str], exp: set[str]) -> int:
    name_l, text = name.lower(), _collect_schema_text(fschema)
    name_toks, text_toks = set(_TOKEN_RE.findall(name_l)), set(_TOKEN_RE.findall(text))
    score = sum(
        _score_term(t, t == name_l or t in name_toks, t in name_l, text_toks, text, 6) for t in raw
    )
    return score + sum(
        3 if (t in name_toks or t in name_l) else (1 if t in text else 0) for t in exp - raw
    )


def _prune_object_schema(
    fschema: Mapping[str, Any], raw: set[str], exp: set[str]
) -> dict[str, Any]:
    props = fschema.get("properties")
    if not isinstance(props, dict) or len(props) <= 4:
        return dict(fschema)
    kept = {k: v for k, v in props.items() if _field_score(k, v, raw, exp) > 0}
    return {**fschema, "properties": kept} if 0 < len(kept) < len(props) else dict(fschema)


def _filter_schema_properties(
    props: Mapping[str, Any], raw: set[str], exp: set[str]
) -> dict[str, Any]:
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for fname, fschema in props.items():
        if (score := _field_score(fname, fschema, raw, exp)) <= 0:
            continue
        prune = (
            isinstance(fschema, dict)
            and _is_object_type(fschema)
            and not any(t in fname.lower() for t in raw)
        )
        scored.append((score, fname, _prune_object_schema(fschema, raw, exp) if prune else fschema))
    return {fname: fschema for _, fname, fschema in sorted(scored, key=lambda x: (-x[0], x[1]))}


def _route_score(route: ProviderRouteEntry, raw: set[str], exp: set[str]) -> int:
    plat, res = route.platform.lower(), (route.resource or "").lower()
    hay = " ".join((plat, res, route.summary.lower(), *route.options, *route.tags)).lower()
    hay_toks = set(_TOKEN_RE.findall(hay))
    score = sum(
        _score_term(t, t in (plat, res), t in plat or t in res, hay_toks, hay, 10) for t in raw
    )
    return score + sum(1 for term in exp - raw if term in hay)


def _filter_routes(
    routes: Sequence[ProviderRouteEntry], query: str | None, max_routes: int
) -> tuple[list[ProviderRouteEntry], int]:
    if not query:
        return list(routes[:max_routes]), len(routes)
    raw, exp = _query_terms(query)
    scored = [(s, i, r) for i, r in enumerate(routes) if (s := _route_score(r, raw, exp)) > 0]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [r for _, _, r in scored[:max_routes]], len(scored)


@dataclass(frozen=True, slots=True)
class _DescribeCtx:
    operation: Operation
    surface: Surface
    catalogs: Mapping[tuple[Operation, str], Sequence[ProviderRouteEntry]]
    models: Mapping[str, type[BaseModel]]
    known: tuple[str, ...]
    max_routes: int


def _usage_hint(provider: str, surface: Surface, *, with_route: bool) -> str:
    if surface == "mcp":
        base = f"Pass under request.providerOptions.{provider}"
        route = f' (route via request.routing={{"mode":"require","providers":["{provider}"]}}).'
        return base + route if with_route else base
    base = f"Pass via --provider-options '{{\"{provider}\": {{...}}}}'"
    route = f" (add --routing-mode require --provider {provider} to target it)."
    return base + route if with_route else base


def _describe_route_provider(
    ctx: _DescribeCtx,
    provider: str,
    routes: Sequence[ProviderRouteEntry],
    query: str | None,
    schema: Mapping[str, Any] | None,
) -> dict[str, Any]:
    op, usage = ctx.operation, _usage_hint(provider, ctx.surface, with_route=False)
    base: dict[str, Any] = {"operation": op, "provider": provider, "usage": usage}
    if not query:
        platforms: dict[str, list[str]] = {}
        for entry in routes:
            rs = platforms.setdefault(entry.platform, [])
            if entry.resource is not None and entry.resource not in rs:
                rs.append(entry.resource)
        hint = (
            f"Call describe_provider_options(operation={op!r}, provider={provider!r}, "
            "query='<platform or topic>') to inspect matching routes and options."
            if ctx.surface == "mcp"
            else f"Run 'polyweb options {op} {provider} --query <platform or topic>' "
            "to inspect matching routes and options."
        )
        return {
            **base,
            "route_count": len(routes),
            "platforms": {p: sorted(rs) for p, rs in sorted(platforms.items())},
            "hint": hint,
        }
    matched, total = _filter_routes(routes, query, ctx.max_routes)
    payload: dict[str, Any] = {
        **base,
        "query": query,
        "total_matches": total,
        "routes": [e.to_dict() for e in matched],
    }
    if total > len(matched):
        payload["truncated"] = True
    if schema is not None:
        needed = {"platform", "resource"} | {opt for r in matched for opt in r.options}
        if sub_props := {k: v for k, v in schema.get("properties", {}).items() if k in needed}:
            payload["options_schema"] = _obj_schema(sub_props)
    return payload


def _describe_single_provider(
    ctx: _DescribeCtx, provider: str, query: str | None
) -> dict[str, Any]:
    op = ctx.operation
    if provider not in ctx.known:
        other_op: Operation = "fetch" if op == "search" else "search"
        extra = (
            f" Note: {provider!r} supports '{other_op}', not '{op}'."
            if provider in valid_provider_ids(other_op, route_catalogs=ctx.catalogs)
            else ""
        )
        raise ValueError(
            f"Unknown {op} provider {provider!r}. Valid providers: {', '.join(ctx.known)}.{extra}"
        )
    routes = ctx.catalogs.get((op, provider))
    base_schema = compacted_provider_schema(op, provider) if provider in ctx.models else None
    if routes is not None:
        return _describe_route_provider(ctx, provider, routes, query, base_schema)
    assert base_schema is not None
    notes = _PROVIDER_NOTES.get((op, provider), ())
    common: dict[str, Any] = {
        "operation": op,
        "provider": provider,
        "usage": _usage_hint(provider, ctx.surface, with_route=True),
        **({"notes": list(notes)} if notes else {}),
    }
    if query is None:
        return {**common, "summary": _provider_summary(op, provider), "schema": base_schema}
    raw, exp = _query_terms(query)
    props = base_schema.get("properties", {})
    matched_props = _filter_schema_properties(props, raw, exp)
    extra_keys: dict[str, Any] = {} if matched_props else {"all_options": list(props)}
    return {
        **common,
        "query": query,
        "matched_options": list(matched_props),
        "schema": _obj_schema(matched_props),
        **extra_keys,
    }


def _describe_overview(ctx: _DescribeCtx) -> dict[str, Any]:
    op = ctx.operation
    overview: dict[str, Any] = {}
    for prov in ctx.known:
        if (op, prov) in ctx.catalogs:
            routes = ctx.catalogs[(op, prov)]
            plats = sorted({r.platform for r in routes})
            overview[prov] = {
                "summary": f"{len(routes)} routes across {len(plats)} platforms (pass query)",
                "platforms": plats[:12],
                "route_count": len(routes),
            }
        else:
            overview[prov] = {
                "summary": _provider_summary(op, prov),
                "options": list(compacted_provider_schema(op, prov).get("properties", {})),
            }
    hint = (
        f"Call describe_provider_options(operation={op!r}, provider='<id>') for schema, "
        "or pass query='<keyword>' to search across providers."
        if ctx.surface == "mcp"
        else f"Run 'polyweb options {op} <provider>' for details, or '--query <keyword>'."
    )
    return {"operation": op, "providers": overview, "hint": hint}


def _describe_cross_provider_query(ctx: _DescribeCtx, query: str) -> dict[str, Any]:
    op, (raw, exp) = ctx.operation, _query_terms(query)
    matches: dict[str, Any] = {}
    for prov in ctx.known:
        if (op, prov) in ctx.catalogs:
            matched_r, total_r = _filter_routes(ctx.catalogs[(op, prov)], query, ctx.max_routes)
            if matched_r:
                matches[prov] = {
                    "total_matches": total_r,
                    "routes": [r.to_dict() for r in matched_r],
                    **({"truncated": True} if total_r > len(matched_r) else {}),
                }
        elif prov in ctx.models:
            props = compacted_provider_schema(op, prov).get("properties", {})
            if hits := _filter_schema_properties(props, raw, exp):
                matches[prov] = {"properties": hits}
    return {"operation": op, "query": query, "matches": matches, "providers": list(ctx.known)}


def describe_provider_options(
    operation: Operation,
    provider: str | None = None,
    query: str | None = None,
    *,
    surface: Surface = "mcp",
    route_catalogs: Mapping[tuple[Operation, str], Sequence[ProviderRouteEntry]] | None = None,
    max_routes: int = _DEFAULT_MAX_ROUTES,
) -> dict[str, Any]:
    """Progressive discovery of ``providerOptions`` for ``search`` or ``fetch``."""
    if operation not in _OPERATIONS:
        raise ValueError(f"Unsupported operation {operation!r}; choose 'search' or 'fetch'.")
    catalogs = _snapshot_route_catalogs(route_catalogs)
    models = provider_option_models(operation)
    known = tuple(sorted(set(models) | {p for op, p in catalogs if op == operation}))
    ctx = _DescribeCtx(operation, surface, catalogs, models, known, max_routes)
    clean_q = query.strip() if isinstance(query, str) and query.strip() else None
    clean_p = provider.strip().lower() if isinstance(provider, str) and provider.strip() else None
    if clean_p is not None:
        return _describe_single_provider(ctx, clean_p, clean_q)
    return (
        _describe_overview(ctx) if clean_q is None else _describe_cross_provider_query(ctx, clean_q)
    )
