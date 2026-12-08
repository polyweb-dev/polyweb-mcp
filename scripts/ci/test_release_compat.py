"""Unit tests for version sync, PR release compatibility checks, and docs bundle checks."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.ci.check_docs_bundle import check_docs_bundle
from scripts.ci.check_release_compat import (
    check_migration_immutability,
    compare_mcp_schemas,
    compare_openapi,
    parse_pr_declaration,
)
from scripts.ci.check_version_sync import check_version_sync


def test_version_sync_checks_all_manifests_and_tag(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "0.1.0-beta.1"\n', encoding="utf-8"
    )
    (tmp_path / "polyweb-ui").mkdir()
    (tmp_path / "polyweb-docs/src/content/docs/releases").mkdir(parents=True)
    (tmp_path / "polyweb-ui/package.json").write_text(
        '{"version": "0.1.0-beta.1"}\n', encoding="utf-8"
    )
    (tmp_path / "polyweb-docs/package.json").write_text(
        '{"version": "0.1.0-beta.1"}\n', encoding="utf-8"
    )

    # Missing release notes page for the tag must fail
    assert check_version_sync(tmp_path, expected_tag="v0.1.0-beta.1") != []

    (tmp_path / "polyweb-docs/src/content/docs/releases/v0-1-0-beta-1.md").write_text(
        "# v0.1.0-beta.1\n", encoding="utf-8"
    )
    assert check_version_sync(tmp_path, expected_tag="v0.1.0-beta.1") == []
    assert check_version_sync(tmp_path, expected_tag="v0.2.0") != []

    (tmp_path / "polyweb-ui/package.json").write_text('{"version": "0.0.0"}\n', encoding="utf-8")
    assert check_version_sync(tmp_path) != []


def test_pr_declaration_parsing() -> None:
    body = """
    ## Release Compatibility Declaration
    - Release impact: feature
    - Affected surfaces: rest_api, mcp, docs
    - Upgrade and docs impact: none
    """
    decl, errors = parse_pr_declaration(body)
    assert errors == []
    assert decl is not None
    assert decl.release_impact == "feature"
    assert decl.affected_surfaces == frozenset({"rest_api", "mcp", "docs"})

    bad_decl, bad_errors = parse_pr_declaration("just a summary without fields")
    assert bad_decl is None
    assert bad_errors


def test_openapi_mcp_and_migration_breaking_detectors() -> None:
    base_api = {
        "paths": {
            "/search": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "required": ["query"],
                                    "properties": {"query": {"type": "string"}},
                                }
                            }
                        }
                    },
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "properties": {
                                            "results": {"type": "array"},
                                            "provider": {"type": "string"},
                                        }
                                    }
                                }
                            }
                        }
                    },
                }
            }
        }
    }
    head_api_breaking = {
        "paths": {
            "/search": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "required": ["query", "project_id"],
                                    "properties": {
                                        "query": {"type": "string"},
                                        "project_id": {"type": "string"},
                                    },
                                }
                            }
                        }
                    },
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {"properties": {"results": {"type": "integer"}}}
                                }
                            }
                        }
                    },
                }
            }
        }
    }
    findings = compare_openapi(base_api, head_api_breaking)
    assert any("required request field" in f for f in findings)
    assert any("removed response field" in f for f in findings)
    assert any("changed response field 'results' type" in f for f in findings)

    base_mcp = {"search": {"required": ["query"], "properties": {"query": {}, "limit": {}}}}
    head_mcp = {
        "search": {"required": ["query", "region"], "properties": {"query": {}, "region": {}}}
    }
    mcp_findings = compare_mcp_schemas(base_mcp, head_mcp)
    assert any("required input field" in f for f in mcp_findings)
    assert any("removed input property" in f for f in mcp_findings)

    assert (
        check_migration_immutability(
            [("A", "src/polyweb/persistence/migrations/versions/0010_new.py")]
        )
        == []
    )
    mig_findings = check_migration_immutability(
        [("M", "src/polyweb/persistence/migrations/versions/0001_alpha_baseline.py")]
    )
    assert len(mig_findings) == 1


def test_docs_bundle_checker_verifies_version_isolation_and_releases(tmp_path: Path) -> None:
    (tmp_path / "versions.json").write_text(
        json.dumps(
            {
                "versions": [
                    {"id": "latest", "label": "Latest", "base": "/"},
                    {"id": "beta", "label": "Beta", "base": "/beta/"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "index.html").write_text('<a href="/quick-start/">Start</a>', encoding="utf-8")
    (tmp_path / "releases").mkdir()
    (tmp_path / "releases/index.html").write_text("<h1>Releases</h1>", encoding="utf-8")
    (tmp_path / "beta").mkdir()
    (tmp_path / "beta/index.html").write_text(
        '<a href="/beta/quick-start/">Start</a><a href="/releases/">Notes</a>', encoding="utf-8"
    )
    assert check_docs_bundle(tmp_path) == []

    # Link escaping /beta/ to an unscoped root guide must fail.
    (tmp_path / "beta/index.html").write_text('<a href="/quick-start/">Leaky</a>', encoding="utf-8")
    assert check_docs_bundle(tmp_path) != []
