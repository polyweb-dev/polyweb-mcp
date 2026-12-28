"""Unit tests for plain-text markup stripping and deduplicated joining helpers."""

from __future__ import annotations

import time

import pytest

from polyweb.adapters._text import join_unique_text, strip_markup


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain text", "plain text"),
        ("a < b &amp; c", "a < b & c"),
        ("<b>hi</b> &lt;b&gt;", "hi <b>"),
        ("a<!-- comment -->b", "ab"),
        ("a<!-- line1\n<b>line2</b> -->b<!-- 2 -->c", "abc"),
        ("a<!---->b", "ab"),
        ("a<!-->b", "a<!-->b"),
        ("a<!-- unclosed", "a<!-- unclosed"),
        ("-->a<!-- unclosed", "-->a<!-- unclosed"),
        ("<!-- ok -->tail<!-- unclosed", "tail<!-- unclosed"),
    ],
)
def test_strip_markup_handles_tags_comments_and_entities(raw: str, expected: str) -> None:
    assert strip_markup(raw) == expected


@pytest.mark.parametrize(
    ("label", "payload", "expected_len"),
    [
        ("unclosed_50k", "<!--" * 50_000, 200_000),
        ("closer_then_unclosed_50k", "-->" + "<!--" * 50_000, 200_003),
        ("balanced_then_unclosed_50k", "<!-- ok -->" + "<!--" * 50_000, 200_000),
        ("unclosed_50k_then_closer", "<!--" * 50_000 + "-->", 0),
    ],
)
def test_strip_markup_unclosed_comments_complete_in_linear_time(
    label: str, payload: str, expected_len: int
) -> None:
    started = time.perf_counter()
    result = strip_markup(payload)
    elapsed = time.perf_counter() - started
    assert len(result) == expected_len
    assert elapsed < 0.2, f"{label} took {elapsed:.3f}s (expected < 0.2s)"


def test_join_unique_text_skips_non_strings_blanks_and_duplicates() -> None:
    assert join_unique_text([" first ", "", 42, "first", "  ", "second"]) == "first\n\nsecond"
