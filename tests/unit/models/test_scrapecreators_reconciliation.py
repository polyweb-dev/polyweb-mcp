"""Full 214-operation ScrapeCreators reconciliation across backend, UI, mock, and docs.

Verifies zero drift between the pinned OpenAPI inventory (``inventory.py``),
UI Playground catalog (``scrapecreatorsCatalogData.json``), provider-mock route
table (``polyweb-provider-mock``), documentation (``scrapecreators.md``,
``PROVIDER_API.md``, ``LIMITS.md``, ``.env.example``), and default installation
enablement (``enable_mask=7``, kill switch ``enable_mask=6``).
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

from polyweb.configuration.provider_config import (
    ProviderConfig,
    ProviderName,
    default_enable_mask,
)
from polyweb.models.scrapecreators.descriptor import (
    SCRAPECREATORS_OPENAPI_DATE,
    SCRAPECREATORS_OPENAPI_GROUP_COUNT,
    SCRAPECREATORS_OPENAPI_OPERATION_COUNT,
    SCRAPECREATORS_OPENAPI_PATH_COUNT,
    SCRAPECREATORS_OPENAPI_SHA256,
    SCRAPECREATORS_OPENAPI_TAG_COUNT,
    ScrapeCreatorsRouteDescriptor,
)
from polyweb.models.scrapecreators.inventory import (
    ALL_ROUTES,
    CACHEABLE_ROUTES,
    DEFAULT_SEARCH_RESOURCE_BY_PLATFORM,
    DEFERRED_ROUTES,
    FETCH_HOST_TO_PLATFORM,
    FETCH_ROUTES,
    INTERNAL_ROUTES,
    POST_FALLBACK_ROUTES,
    ROUTE_BY_ID,
    ROUTE_BY_METHOD_PATH,
    SEARCH_ROUTES,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
UI_CATALOG_PATH = (
    REPO_ROOT / "polyweb-ui/src/features/playground/model/scrapecreatorsCatalogData.json"
)
MOCK_PLUGIN_PATH = (
    REPO_ROOT / "polyweb-provider-mock/src/polyweb_provider_mock/providers/scrapecreators.py"
)
DOCS_CATALOG_PATH = REPO_ROOT / "polyweb-docs/src/content/docs/providers/scrapecreators.md"
_DOC_OP_RE = re.compile(r"^\| `([^`]+)` \|(?:.*\|)? `(GET|POST) (/v\d+/[^`]+)` \|")
_IMPLICIT_OPTIONS = frozenset({"platform", "resource", "cursor", "page", "cache_max_age"})


def _parse_mock_operations(source: str) -> dict[tuple[str, str], bool]:
    """Extract every mock ``(method, path) -> supports_cache_max_age`` via AST without imports."""
    tree = ast.parse(source, filename=str(MOCK_PLUGIN_PATH))
    ops: dict[tuple[str, str], bool] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "_RAW_ROUTES" and isinstance(node.value, ast.Tuple):
                for elt in node.value.elts:
                    assert isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    head, _, _, cache_flag, _, _ = elt.value.split("|")
                    method, path = head.split(" ", 1)
                    ops[(method.upper(), path)] = cache_flag == "1"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Operation"
            and len(node.args) >= 3
        ):
            args = [
                arg.value
                for arg in node.args[:3]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ]
            if len(args) == 3 and args[1] in {"GET", "POST"} and args[2].startswith("/v"):
                ops[(args[1], args[2])] = False
    return ops


def _assert_ui_route_matches(raw: dict[str, Any], route: ScrapeCreatorsRouteDescriptor) -> None:
    assert raw["p"] == route.platform
    assert raw["r"] == route.resource
    assert raw.get("cr", 1) == route.pricing.base_credits
    assert raw.get("ai", "none") == route.pricing.ai_mode
    assert [(m[0], m[1]) for m in raw.get("mult", [])] == [
        (m.option, m.credits) for m in route.pricing.multipliers
    ]
    assert (raw.get("cache") == 1) is route.freshness.supports_cache_max_age
    assert (raw.get("dl") == "transcript") is (route.deadline.profile == "transcript")
    assert (raw.get("cur") == 1) is (route.cursor is not None)
    assert (raw.get("pg") == 1) is bool(route.cursor and route.cursor.accepts_page_option)
    expected_opts = set(route.allowed_options) - _IMPLICIT_OPTIONS
    assert set(raw.get("opts", [])) == expected_opts
    assert set(raw.get("req", [])) == set(route.required_options)
    assert raw.get("any", []) == [list(g) for g in route.any_of_options]
    assert raw.get("excl", []) == [list(pair) for pair in route.mutually_exclusive_options]
    expected_enums = {
        k: list(v) for k, v in (*route.enum_constraints, *route.documented_value_constraints)
    }
    assert raw.get("en", {}) == expected_enums
    assert (raw.get("def") == 1) is route.matcher.default_for_url


def test_default_enablement_and_dev_compose_safety() -> None:
    """ScrapeCreators defaults globally enabled (enable_mask=7) and stays blanked in dev."""
    mask = default_enable_mask(ProviderName.SCRAPECREATORS)
    assert mask == 7
    cfg = ProviderConfig(enable_mask=mask)
    assert cfg.enabled is True
    assert cfg.enable_mask == 7
    assert cfg.support_mask == 7

    dev_compose = (REPO_ROOT / "docker/dev/compose.yaml").read_text(encoding="utf-8")
    assert 'POLYWEB_SCRAPECREATORS_API_KEY: ""' in dev_compose
    assert 'POLYWEB_SERPER_API_KEY: ""' in dev_compose

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "POLYWEB_SCRAPECREATORS_API_KEY" in env_example
    assert "POLYWEB_SCRAPECREATORS_MAX_CONCURRENCY" in env_example
    assert "enable_mask=7" in env_example


def test_full_214_operation_inventory_reconciliation_across_backend_ui_mock_and_docs() -> None:
    """Reconcile all 214 operations across inventory.py, UI catalog, mock plugin, and docs."""
    # 1. Backend canonical counts (40 Search + 164 Fetch + 3 POST + 4 internal + 3 deferred = 214)
    assert len(ALL_ROUTES) == SCRAPECREATORS_OPENAPI_OPERATION_COUNT == 214
    assert len({r.path for r in ALL_ROUTES}) == SCRAPECREATORS_OPENAPI_PATH_COUNT == 211
    assert SCRAPECREATORS_OPENAPI_GROUP_COUNT == 34
    assert SCRAPECREATORS_OPENAPI_TAG_COUNT == 39
    assert len(SEARCH_ROUTES) == 40
    assert len(FETCH_ROUTES) == 164
    assert len(POST_FALLBACK_ROUTES) == 3
    assert len(INTERNAL_ROUTES) == 4
    assert len(DEFERRED_ROUTES) == 3
    assert (
        len(SEARCH_ROUTES)
        + len(FETCH_ROUTES)
        + len(POST_FALLBACK_ROUTES)
        + len(INTERNAL_ROUTES)
        + len(DEFERRED_ROUTES)
        == 214
    )
    assert len(CACHEABLE_ROUTES) == 36
    assert sum(1 for r in CACHEABLE_ROUTES if r.exposure == "enabled") == 34

    # 2. UI Playground catalog exact 1:1 parity on all 40 Search + 164 Fetch routes
    ui_catalog = json.loads(UI_CATALOG_PATH.read_text(encoding="utf-8"))
    assert ui_catalog["defaultSearchResources"] == dict(DEFAULT_SEARCH_RESOURCE_BY_PLATFORM)
    assert ui_catalog["hostToPlatform"] == dict(FETCH_HOST_TO_PLATFORM)
    assert len(ui_catalog["searchRoutes"]) == 40
    assert len(ui_catalog["fetchRoutes"]) == 164
    assert {r["id"] for r in ui_catalog["searchRoutes"]} == {
        r.route_id for r in SEARCH_ROUTES.values()
    }
    assert {r["id"] for r in ui_catalog["fetchRoutes"]} == {
        r.route_id for r in FETCH_ROUTES.values()
    }
    for raw in (*ui_catalog["searchRoutes"], *ui_catalog["fetchRoutes"]):
        _assert_ui_route_matches(raw, ROUTE_BY_ID[raw["id"]])

    # 3. Provider-mock coverage reconciliation (zero phantom routes, full Search/POST/account)
    mock_ops = _parse_mock_operations(MOCK_PLUGIN_PATH.read_text(encoding="utf-8"))
    assert len(mock_ops) == 125
    assert ("GET", "/v1/reddit/post") in mock_ops
    assert set(mock_ops) <= set(ROUTE_BY_METHOD_PATH)
    for route in (*SEARCH_ROUTES.values(), *POST_FALLBACK_ROUTES.values(), *INTERNAL_ROUTES):
        assert (route.method, route.path) in mock_ops, f"Mock missing {route.method} {route.path}"
    for route in DEFERRED_ROUTES:
        assert (route.method, route.path) not in mock_ops
    for (method, path), mock_cacheable in mock_ops.items():
        desc = ROUTE_BY_METHOD_PATH[(method, path)]
        assert mock_cacheable is desc.freshness.supports_cache_max_age, f"{method} {path}"

    # 4. Documentation reconciliation: all 214 operations and key release contracts documented
    docs_text = DOCS_CATALOG_PATH.read_text(encoding="utf-8")
    assert SCRAPECREATORS_OPENAPI_SHA256 in docs_text
    assert SCRAPECREATORS_OPENAPI_DATE in docs_text
    documented_ops: dict[tuple[str, str], str] = {}
    for line in docs_text.splitlines():
        if match := _DOC_OP_RE.match(line):
            route_id, method, path = match.groups()
            key = (method, path)
            assert key not in documented_ops, f"Duplicate documented op: {key}"
            documented_ops[key] = route_id
            expected_route = ROUTE_BY_METHOD_PATH[key]
            assert route_id == expected_route.route_id
    assert set(documented_ops) == set(ROUTE_BY_METHOD_PATH)

    provider_api = (REPO_ROOT / "PROVIDER_API.md").read_text(encoding="utf-8")
    limits_doc = (REPO_ROOT / "LIMITS.md").read_text(encoding="utf-8")
    for text_doc in (provider_api, limits_doc, docs_text):
        assert SCRAPECREATORS_OPENAPI_SHA256 in text_doc
        assert "enable_mask=7" in text_doc
        assert "enable_mask=6" in text_doc
        assert "allow_long_transcription" in text_doc
        assert "api_key_credit_limit_exceeded" in text_doc
        assert "/v1/account/credit-balance" in text_doc
