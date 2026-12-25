"""Pure ScrapeCreators route and option resolution helpers.

Shared by strict Pydantic option validators, FetchRequest validation, and
future adapter/service layers. Performs no I/O, no hidden lookups, and no
vendor SDK imports.
"""

from __future__ import annotations

from collections.abc import Mapping

from polyweb.models.scrapecreators.descriptor import (
    TIKTOK_AD_LIBRARY_AGES,
    TIKTOK_AD_LIBRARY_EU_REGIONS,
    TIKTOK_AD_LIBRARY_MAX_SAFE_INT,
    TIKTOK_AD_LIBRARY_REACH,
    CursorSpec,
    ScrapeCreatorsRouteDescriptor,
)
from polyweb.models.scrapecreators.inventory import (
    DEFAULT_SEARCH_RESOURCE_BY_PLATFORM,
    FETCH_ROUTES,
    FETCH_ROUTES_BY_PLATFORM,
    SEARCH_ROUTES,
)
from polyweb.models.scrapecreators.url_matchers import (
    infer_default_fetch_resource,
    resolve_fetch_platform_for_url,
    validate_raw_fetch_url,
    validate_url_for_fetch_descriptor,
)

__all__ = [
    "infer_default_fetch_resource",
    "resolve_fetch_descriptor",
    "resolve_fetch_platform_for_url",
    "resolve_search_descriptor",
    "resolve_search_request_filters",
    "validate_options_for_descriptor",
    "validate_raw_fetch_url",
    "validate_standalone_fetch_options",
]

_SEARCH_GEO_OPTIONS: tuple[str, ...] = ("region", "country", "countries")


def _parse_int_cursor(raw: str, spec: CursorSpec) -> None:
    if not raw or not (raw.isascii() and raw.isdigit()):
        raise ValueError(f"cursor must be an integer for wire parameter {spec.wire_param!r}")
    value = int(raw)
    if spec.min_value is not None and value < spec.min_value:
        raise ValueError(f"cursor must be >= {spec.min_value}")
    if spec.max_value is not None and value > spec.max_value:
        raise ValueError(f"cursor must be <= {spec.max_value}")


def _validate_page_bounds(page_val: object, spec: CursorSpec) -> None:
    if not isinstance(page_val, int) or isinstance(page_val, bool):
        return
    if spec.min_value is not None and page_val < spec.min_value:
        raise ValueError(f"page must be >= {spec.min_value}")
    if spec.max_value is not None and page_val > spec.max_value:
        raise ValueError(f"page must be <= {spec.max_value}")


def _validate_cursor_and_page(
    descriptor: ScrapeCreatorsRouteDescriptor,
    values: Mapping[str, object],
    *,
    check_required: bool = True,
) -> None:
    cursor_val = values.get("cursor")
    page_val = values.get("page")
    if cursor_val is not None and page_val is not None:
        raise ValueError("cursor and page cannot both be provided")
    spec = descriptor.cursor
    if spec is None:
        return
    if check_required and spec.required and cursor_val is None:
        raise ValueError(
            f"route {descriptor.route_id!r} requires an explicit 'cursor' "
            f"(wire parameter {spec.wire_param!r})"
        )
    if isinstance(cursor_val, str) and spec.wire_type == "integer":
        _parse_int_cursor(cursor_val, spec)
    _validate_page_bounds(page_val, spec)


def _validate_csv_buckets(
    raw: object,
    *,
    allowed: frozenset[str],
    option_name: str,
    case_insensitive: bool,
) -> None:
    if not isinstance(raw, str):
        return
    norm = raw.strip()
    if norm.lower() == "all":
        return
    parts = [part.strip() for part in norm.split(",")]
    seen: set[str] = set()
    for part in parts:
        token = part.upper() if case_insensitive else part
        if not token or token == "ALL" or token not in allowed or token in seen:
            raise ValueError(
                f"invalid value for {option_name!r}; use 'all' or non-repeating comma-separated "
                f"values from: {', '.join(sorted(allowed))}"
            )
        seen.add(token)


def _validate_tiktok_ad_library(values: Mapping[str, object], provided: set[str]) -> None:
    if "region" in provided:
        _validate_csv_buckets(
            values["region"],
            allowed=TIKTOK_AD_LIBRARY_EU_REGIONS,
            option_name="region",
            case_insensitive=True,
        )
    if "ages" in provided:
        _validate_csv_buckets(
            values["ages"],
            allowed=TIKTOK_AD_LIBRARY_AGES,
            option_name="ages",
            case_insensitive=False,
        )
    if "ad_reach" in provided:
        _validate_csv_buckets(
            values["ad_reach"],
            allowed=TIKTOK_AD_LIBRARY_REACH,
            option_name="ad_reach",
            case_insensitive=True,
        )


def _check_safe_timestamp(name: str, value: object) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        return
    if value < 1 or value > TIKTOK_AD_LIBRARY_MAX_SAFE_INT:
        raise ValueError(f"{name} must be a positive safe integer")


def _validate_ranges(values: Mapping[str, object]) -> None:
    min_price = values.get("min_price")
    max_price = values.get("max_price")
    if (
        isinstance(min_price, (int, float))
        and isinstance(max_price, (int, float))
        and min_price > max_price
    ):
        raise ValueError("min_price must not exceed max_price")
    start_time = values.get("start_time")
    end_time = values.get("end_time")
    _check_safe_timestamp("start_time", start_time)
    _check_safe_timestamp("end_time", end_time)
    if isinstance(start_time, int) and isinstance(end_time, int) and start_time > end_time:
        raise ValueError("start_time must not exceed end_time")


def _validate_required_groups(
    descriptor: ScrapeCreatorsRouteDescriptor,
    provided: set[str],
) -> None:
    missing = [name for name in descriptor.required_options if name not in provided]
    if missing:
        raise ValueError(f"route {descriptor.route_id!r} requires option(s): {', '.join(missing)}")
    for group in descriptor.any_of_options:
        if not any(name in provided for name in group):
            raise ValueError(
                f"route {descriptor.route_id!r} requires at least one of: {', '.join(group)}"
            )


def _is_active(values: Mapping[str, object], provided: set[str], opt: str) -> bool:
    return opt in provided and values.get(opt) is not False


def _validate_pairs_and_exclusions(
    descriptor: ScrapeCreatorsRouteDescriptor,
    provided: set[str],
    values: Mapping[str, object],
) -> None:
    for left, right in descriptor.paired_options:
        if (left in provided) != (right in provided):
            raise ValueError(
                f"options {left!r} and {right!r} on route {descriptor.route_id!r} "
                "must be provided together"
            )
    for left, right in descriptor.mutually_exclusive_options:
        if _is_active(values, provided, left) and _is_active(values, provided, right):
            raise ValueError(
                f"options {left!r} and {right!r} cannot be combined on "
                f"route {descriptor.route_id!r}"
            )


def _validate_option_relations(
    descriptor: ScrapeCreatorsRouteDescriptor,
    provided: set[str],
    values: Mapping[str, object],
) -> None:
    for opt_name, companion in descriptor.companion_options:
        if _is_active(values, provided, opt_name) and companion not in provided:
            raise ValueError(
                f"option {opt_name!r} on route {descriptor.route_id!r} requires {companion!r}"
            )
    _validate_pairs_and_exclusions(descriptor, provided, values)
    for opt_name, trigger_val, req_opt in descriptor.conditional_required_options:
        if values.get(opt_name) == trigger_val and req_opt not in provided:
            raise ValueError(
                f"option {opt_name!r}={trigger_val!r} on route {descriptor.route_id!r} "
                f"requires {req_opt!r}"
            )


def _validate_allowed_values(
    descriptor: ScrapeCreatorsRouteDescriptor,
    provided: set[str],
    values: Mapping[str, object],
) -> None:
    for opt_name in sorted(provided):
        allowed = descriptor.allowed_values(opt_name)
        if allowed is not None and values[opt_name] not in allowed:
            raise ValueError(
                f"invalid value for {opt_name!r} on {descriptor.route_id!r}; "
                f"allowed: {', '.join(allowed)}"
            )


def validate_options_for_descriptor(
    descriptor: ScrapeCreatorsRouteDescriptor,
    values: Mapping[str, object],
    *,
    check_required: bool = True,
) -> None:
    """Validate caller option values against one exact route descriptor."""
    if values.get("allow_long_transcription") is True:
        raise ValueError(
            "allow_long_transcription=true is disabled because paid AI transcription "
            "has no enforceable upstream duration cap"
        )
    provided = {k for k, v in values.items() if v is not None}
    unsupported = sorted(provided - descriptor.allowed_options)
    if unsupported:
        raise ValueError(
            f"option(s) {', '.join(unsupported)} are not supported by route {descriptor.route_id!r}"
        )
    _validate_allowed_values(descriptor, provided, values)
    if check_required:
        _validate_required_groups(descriptor, provided)
    _validate_option_relations(descriptor, provided, values)
    _validate_cursor_and_page(descriptor, values, check_required=check_required)
    _validate_ranges(values)
    if descriptor.route_id == "tiktok.ad_library.search":
        _validate_tiktok_ad_library(values, provided)


def resolve_search_request_filters(
    descriptor: ScrapeCreatorsRouteDescriptor,
    values: Mapping[str, object],
    *,
    country_code: str | None = None,
    language: str | None = None,
) -> dict[str, object]:
    """Merge top-level ``SearchRequest`` locale filters fail-closed for one route."""
    effective: dict[str, object] = {k: v for k, v in values.items() if v is not None}
    changed = False
    if country_code is not None:
        geo_opt = next(
            (opt for opt in _SEARCH_GEO_OPTIONS if opt in descriptor.allowed_options), None
        )
        if geo_opt is None:
            raise ValueError(
                f"country_code filter is not supported by route {descriptor.route_id!r}"
            )
        if geo_opt not in effective:
            effective[geo_opt] = country_code.upper()
            changed = True
    if language is not None:
        if "language" not in descriptor.allowed_options:
            raise ValueError(f"language filter is not supported by route {descriptor.route_id!r}")
        if "language" not in effective:
            effective["language"] = language
            changed = True
    if changed:
        validate_options_for_descriptor(descriptor, effective)
    return effective


def resolve_search_descriptor(
    platform: str = "google",
    resource: str | None = None,
    values: Mapping[str, object] | None = None,
) -> ScrapeCreatorsRouteDescriptor:
    """Resolve and validate one Search route descriptor from platform, resource, and options."""
    resolved_resource = resource or DEFAULT_SEARCH_RESOURCE_BY_PLATFORM.get(platform)
    if resolved_resource is None:
        valid = sorted(res for plat, res in SEARCH_ROUTES if plat == platform)
        if not valid:
            raise ValueError(f"unsupported ScrapeCreators search platform {platform!r}")
        raise ValueError(
            f"platform {platform!r} requires an explicit search resource; choose one of: "
            f"{', '.join(valid)}"
        )
    descriptor = SEARCH_ROUTES.get((platform, resolved_resource))
    if descriptor is None:
        valid = sorted(res for plat, res in SEARCH_ROUTES if plat == platform)
        raise ValueError(
            f"resource {resolved_resource!r} is not supported for ScrapeCreators search "
            f"platform {platform!r}; allowed: {', '.join(valid)}"
        )
    if values is not None:
        validate_options_for_descriptor(descriptor, values)
    return descriptor


def resolve_fetch_descriptor(
    url: str,
    *,
    platform: str | None = None,
    resource: str | None = None,
    values: Mapping[str, object] | None = None,
) -> ScrapeCreatorsRouteDescriptor:
    """Resolve and validate one Fetch route descriptor from URL + options."""
    url_platform = resolve_fetch_platform_for_url(url)
    if platform is not None and platform != url_platform:
        raise ValueError(
            f"providerOptions.scrapecreators.platform {platform!r} conflicts with "
            f"URL platform {url_platform!r}"
        )
    resolved_resource = resource or infer_default_fetch_resource(url_platform, url)
    if resolved_resource is None:
        raise ValueError(
            f"cannot infer default ScrapeCreators Fetch resource for {url_platform!r} URL; "
            "provide providerOptions.scrapecreators.resource or a canonical resource URL"
        )
    descriptor = FETCH_ROUTES.get((url_platform, resolved_resource))
    if descriptor is None:
        valid = sorted(r.resource for r in FETCH_ROUTES_BY_PLATFORM.get(url_platform, ()))
        raise ValueError(
            f"resource {resolved_resource!r} is not supported for ScrapeCreators fetch "
            f"platform {url_platform!r}; allowed: {', '.join(valid)}"
        )
    validate_url_for_fetch_descriptor(descriptor, url, values)
    if values is not None:
        validate_options_for_descriptor(descriptor, values)
    return descriptor


def _filter_compatible_fetch_routes(
    candidates: list[ScrapeCreatorsRouteDescriptor],
    values: Mapping[str, object],
) -> tuple[list[ScrapeCreatorsRouteDescriptor], ValueError | None]:
    compatible: list[ScrapeCreatorsRouteDescriptor] = []
    last_error: ValueError | None = None
    for candidate in candidates:
        try:
            validate_options_for_descriptor(candidate, values, check_required=False)
            compatible.append(candidate)
        except ValueError as exc:
            last_error = exc
    return compatible, last_error


def _match_fetch_candidates(
    platform: str | None,
    resource: str | None,
) -> list[ScrapeCreatorsRouteDescriptor]:
    candidates = [
        route
        for route in FETCH_ROUTES.values()
        if (platform is None or route.platform == platform)
        and (resource is None or route.resource == resource)
    ]
    if not candidates:
        raise ValueError(
            f"no ScrapeCreators Fetch route matches platform={platform!r}, resource={resource!r}"
        )
    return candidates


def _validate_exact_fetch_pair(
    platform: str,
    resource: str,
    values: Mapping[str, object],
) -> None:
    descriptor = FETCH_ROUTES.get((platform, resource))
    if descriptor is None:
        valid = sorted(r.resource for r in FETCH_ROUTES_BY_PLATFORM.get(platform, ()))
        raise ValueError(
            f"resource {resource!r} is not supported for ScrapeCreators fetch "
            f"platform {platform!r}; allowed: {', '.join(valid)}"
        )
    validate_options_for_descriptor(descriptor, values)


def validate_standalone_fetch_options(
    platform: str | None,
    resource: str | None,
    values: Mapping[str, object],
) -> None:
    """Validate Fetch options before a URL is bound (catching invalid combos early)."""
    if values.get("allow_long_transcription") is True:
        raise ValueError(
            "allow_long_transcription=true is disabled because paid AI transcription "
            "has no enforceable upstream duration cap"
        )
    if values.get("cursor") is not None and values.get("page") is not None:
        raise ValueError("cursor and page cannot both be provided")
    if platform is not None and resource is not None:
        _validate_exact_fetch_pair(platform, resource, values)
        return
    candidates = _match_fetch_candidates(platform, resource)
    compatible, last_error = _filter_compatible_fetch_routes(candidates, values)
    if not compatible:
        raise ValueError(
            str(last_error)
            if last_error is not None
            else "incompatible ScrapeCreators Fetch options"
        )
    if len(compatible) == 1:
        validate_options_for_descriptor(compatible[0], values, check_required=True)
