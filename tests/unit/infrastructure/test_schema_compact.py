"""Unit tests for canonical JSON Schema inlining and Draft 2020-12 / Draft 7 compaction."""

from __future__ import annotations

import json
from typing import Any

import pytest
from jsonschema import Draft7Validator, Draft202012Validator

from polyweb.infrastructure.schema_compact import compact_json_schema, inline_schema_refs


def _assert_valid_both_drafts(
    schema: dict[str, Any], valid_cases: list[Any], invalid_cases: list[Any]
) -> None:
    for cls in (Draft202012Validator, Draft7Validator):
        cls.check_schema(schema)
        validator = cls(schema)
        for sample in valid_cases:
            assert list(validator.iter_errors(sample)) == [], f"{cls.__name__} rejected {sample!r}"
        for sample in invalid_cases:
            assert list(validator.iter_errors(sample)), f"{cls.__name__} accepted {sample!r}"


def test_inline_schema_refs_inlines_and_rejects_bad_refs() -> None:
    item = {"$ref": "#/$defs/Item"}
    schema = {
        "$defs": {"Item": {"type": "string"}},
        "type": "object",
        "properties": {
            "a": item | {"default": "x"},
            "title": {"type": "string"},
            "$defs": {"type": "string"},
        },
    }
    out = inline_schema_refs(schema)
    assert "$defs" not in out and '"$ref"' not in json.dumps(out)
    assert out["properties"]["a"] == {"type": "string", "default": "x"}
    assert out["properties"]["title"] == {"type": "string"}
    assert out["properties"]["$defs"] == {"type": "string"}

    ra, rb = {"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}
    for bad in (
        {"$defs": {"A": ra}, "x": ra},
        {"$defs": {"A": rb, "B": ra}, "x": ra},
        {"$defs": []},
        {"x": {"$ref": "#/$defs/Missing"}},
        {"x": {"$ref": "https://example.com/s.json"}},
        {"$defs": {"A": "not-an-object"}, "x": ra},
    ):
        with pytest.raises(ValueError):
            inline_schema_refs(bad)


def test_compact_standard_json_schema_nullability_and_unions() -> None:
    raw = {
        "$defs": {
            "Preset": {
                "anyOf": [
                    {"enum": ["openrouter", "openai"], "type": "string"},
                    {"const": "custom", "type": "string"},
                ],
                "title": "Preset",
            }
        },
        "title": "RootArgs",
        "type": "object",
        "properties": {
            "preset": {"$ref": "#/$defs/Preset", "default": "custom"},
            "opt_preset": {
                "anyOf": [{"$ref": "#/$defs/Preset"}, {"type": "null"}],
                "default": None,
            },
            "note": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "title": "N",
            },
            "amount": {
                "anyOf": [
                    {"type": "number"},
                    {"type": "string", "pattern": "^(?!^[-+.]*$)[+-]?0*\\d*\\.?\\d*$"},
                    {"type": "null"},
                ],
                "default": None,
            },
            "meta": {
                "anyOf": [
                    {"type": "object", "properties": {"k": {"type": "integer"}}},
                    {"type": "null"},
                ],
                "default": None,
            },
            "empty_null": {"anyOf": [{"type": "null"}]},
            "int_enum": {"anyOf": [{"const": 1}, {"const": 2}]},
            "obj_enum": {"anyOf": [{"enum": [{"a": 1}]}]},
        },
    }
    out = compact_json_schema(raw)
    dumped = json.dumps(out)
    assert (
        '"nullable"' not in dumped and '"title"' not in dumped and '"default": null' not in dumped
    )
    assert '"$defs"' not in dumped and '"$ref"' not in dumped and "^(?!^[-+.]*$)" not in dumped

    assert out["properties"]["preset"] == {
        "type": "string",
        "enum": ["openrouter", "openai", "custom"],
        "default": "custom",
    }
    assert out["properties"]["opt_preset"] == {
        "type": ["string", "null"],
        "enum": ["openrouter", "openai", "custom", None],
    }
    assert out["properties"]["note"] == {"type": ["string", "null"]}
    assert out["properties"]["amount"] == {"type": ["number", "string", "null"]}
    assert out["properties"]["meta"] == {
        "type": ["object", "null"],
        "properties": {"k": {"type": "integer"}},
    }
    assert out["properties"]["empty_null"] == {"type": "null"}
    assert out["properties"]["int_enum"] == {"anyOf": [{"const": 1}, {"const": 2}]}
    assert out["properties"]["obj_enum"] == {"enum": [{"a": 1}]}

    _assert_valid_both_drafts(
        out,
        valid_cases=[
            {"opt_preset": None, "note": None, "amount": None, "meta": None, "empty_null": None},
            {
                "opt_preset": "openrouter",
                "note": "hi",
                "amount": "12.5",
                "meta": {"k": 1},
                "int_enum": 1,
            },
            {"amount": 12.5, "int_enum": 2, "obj_enum": {"a": 1}},
        ],
        invalid_cases=[
            {"opt_preset": "bogus"},
            {"note": 123},
            {"amount": True},
            {"meta": {"k": "bad"}},
            {"empty_null": "nope"},
            {"int_enum": "1"},
        ],
    )


def test_compact_preserves_user_property_names_literals_and_object_defaults() -> None:
    raw = {
        "type": "object",
        "title": "Doc",
        "properties": {
            "title": {"type": "string", "title": "Title"},
            "default": {"type": "boolean", "title": "Default"},
            "cfg": {"type": "object", "default": {"title": "keep", "default": None}},
        },
        "required": ["title", "default"],
    }
    kept = compact_json_schema(raw)
    assert set(kept["properties"]) == {"title", "default", "cfg"}
    assert kept["properties"]["cfg"]["default"] == {"title": "keep", "default": None}
    _assert_valid_both_drafts(
        kept,
        valid_cases=[{"title": "hello", "default": True}],
        invalid_cases=[{"default": True}, {"title": "hello"}],
    )

    dropped = compact_json_schema(raw, drop_object_defaults=True)
    assert "default" not in dropped["properties"]["cfg"]
    assert "default" in dropped["properties"]
