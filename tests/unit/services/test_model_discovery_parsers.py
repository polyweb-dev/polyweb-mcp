"""Unit tests for pure provider catalog payload parsers."""

from __future__ import annotations

from urllib.parse import quote

from polyweb.services import model_discovery_parsers as parsers


def test_parse_openrouter_gemini_cohere_ollama_tei_and_openai() -> None:
    or_body = {
        "data": [
            {
                "id": "openai/text-embedding-3-small",
                "name": "Text Embedding 3 Small",
                "description": "Fast embeddings",
                "context_length": 8192,
                "pricing": {"prompt": "0.00002"},
                "architecture": {"output_modalities": ["embeddings"]},
            },
            # Duplicate IDs and non-dict entries are skipped cleanly.
            {"id": "openai/text-embedding-3-small", "name": "Dup"},
            "not-a-dict",
        ]
    }
    or_res = parsers._parse_catalog_body("openrouter", "embedding", or_body)
    assert len(or_res) == 1
    assert or_res[0].id == "openai/text-embedding-3-small"
    assert or_res[0].context_length == 8192

    gem_body = {
        "models": [
            {
                "name": "models/text-embedding-004",
                "displayName": "Text Embedding 004",
                "supportedGenerationMethods": ["batchEmbedContents"],
                "outputEmbeddingDimensions": 768,
                "inputTokenLimit": 2048,
            },
            {
                "name": "models/gemini-2.5-flash",
                "displayName": "Gemini 2.5 Flash",
                "supportedGenerationMethods": ["generateContent"],
                "inputTokenLimit": 1000000,
            },
        ]
    }
    gem_emb = parsers._parse_catalog_body("google_gemini", "embedding", gem_body)
    assert [m.id for m in gem_emb] == ["text-embedding-004"]
    assert gem_emb[0].dimensions == 768
    assert [m.id for m in parsers._parse_catalog_body("google_gemini", "llm", gem_body)] == [
        "gemini-2.5-flash"
    ]
    assert [m.id for m in parsers._parse_catalog_body("google_gemini", "decisions", gem_body)] == [
        "gemini-2.5-flash"
    ]

    co_body = {
        "models": [
            {"name": "rerank-v3.5", "endpoints": ["rerank"], "context_length": 4096},
            {"name": "embed-v4", "endpoints": ["embed"]},
        ]
    }
    co_res = parsers._parse_catalog_body("cohere", "rerank", co_body)
    assert [m.id for m in co_res] == ["rerank-v3.5"]
    assert parsers._parse_catalog_body("cohere", "decisions", co_body) == []

    ol_body = {
        "models": [
            {
                "name": "nomic-embed-text:latest",
                "details": {"family": "nomic-bert", "parameter_size": "137M"},
            },
            {"name": "llama3.2:3b", "details": {"family": "llama", "parameter_size": "3B"}},
        ]
    }
    assert [m.id for m in parsers._parse_catalog_body("ollama", "embedding", ol_body)] == [
        "nomic-embed-text:latest",
        "llama3.2:3b",
    ]
    ol_v1 = {"data": [{"id": "qwen2.5:7b"}]}
    assert [m.id for m in parsers._parse_catalog_body("ollama", "llm", ol_v1)] == ["qwen2.5:7b"]

    oa_body = {
        "data": [
            {"id": "text-embedding-3-large", "dimensions": 3072},
            {"id": "gpt-4o-mini", "context_length": 128000, "dimensions": True},
            {"id": "whisper-1"},
        ]
    }
    assert [m.id for m in parsers._parse_catalog_body("openai", "embedding", oa_body)] == [
        "text-embedding-3-large"
    ]
    oa_llm = parsers._parse_catalog_body("openai", "llm", oa_body)
    assert [m.id for m in oa_llm] == ["gpt-4o-mini"]
    assert oa_llm[0].dimensions is None
    assert len(parsers._parse_catalog_body("custom", "llm", oa_body)) == 3


def test_tei_classifier_reranker_and_voyage_jina_filters() -> None:
    tei_emb = parsers._parse_catalog_body(
        "tei",
        "embedding",
        {"model_id": "BAAI/bge-small", "model_type": {"embedding": {}}, "version": "1.5"},
    )
    assert len(tei_emb) == 1 and tei_emb[0].capabilities == ("embedding",)
    assert tei_emb[0].description == "TEI 1.5"
    # Real TEI cross-encoder rerankers report model_type={"classifier": {...}}.
    tei_clf = parsers._parse_catalog_body(
        "tei",
        "rerank",
        {"model_id": "BAAI/bge-reranker-v2-m3", "model_type": {"classifier": {"id2label": {}}}},
    )
    assert len(tei_clf) == 1 and tei_clf[0].capabilities == ("rerank",)
    assert parsers._parse_catalog_body("tei", "embedding", "not-a-dict") == []

    voyage_body = {
        "data": [
            {"id": "voyage-3-large"},
            {"id": "voyage-code-3"},
            {"id": "rerank-2"},
        ]
    }
    assert [m.id for m in parsers._parse_catalog_body("voyage", "embedding", voyage_body)] == [
        "voyage-3-large",
        "voyage-code-3",
    ]
    assert [m.id for m in parsers._parse_catalog_body("voyage", "rerank", voyage_body)] == [
        "rerank-2"
    ]

    jina_body = {
        "data": [
            {"id": "jina-clip-v2"},
            {"id": "jina-colbert-v2"},
            {"id": "jina-reranker-v2-base-multilingual"},
        ]
    }
    assert [m.id for m in parsers._parse_catalog_body("jina", "embedding", jina_body)] == [
        "jina-clip-v2",
        "jina-colbert-v2",
    ]
    assert [m.id for m in parsers._parse_catalog_body("jina", "rerank", jina_body)] == [
        "jina-reranker-v2-base-multilingual"
    ]


def test_control_chars_and_truncation_boundary_secret_scrubbing() -> None:
    # Control chars in untrusted IDs/fields never crash DiscoveredModel validation.
    ctrl_body = {
        "data": [
            {"id": "\x00\x01\x1b"},
            {
                "id": "gpt-4\x00evil\x1b[31m",
                "name": "Model\x07Name",
                "description": "Line\x1b[32mDesc",
            },
        ]
    }
    parsed = parsers._parse_catalog_body("custom", "llm", ctrl_body)
    assert len(parsed) == 1
    assert "\x00" not in parsed[0].id and "\x1b" not in parsed[0].id

    # Secrets straddling 64-char pricing, 256-char id/name, and 2048-char description boundaries
    # must be scrubbed BEFORE truncation so no partial secret prefix leaks.
    secret = "sk-proj-BoundarySecretToken1234567890"
    enc_secret = quote(secret, safe="")
    straddle_body = {
        "data": [
            {
                "id": "m-" + "a" * 246 + secret,
                "name": "n-" + "b" * 246 + enc_secret,
                "description": "d-" + "c" * 2040 + f"Bearer {secret}",
                "pricing": {"prompt": "p-" + "x" * 56 + secret},
            }
        ]
    }
    scrubbed = parsers._parse_catalog_body("openrouter", "llm", straddle_body, secrets=(secret,))
    assert len(scrubbed) == 1
    m = scrubbed[0]
    for fragment in ("sk-proj", "BoundarySecret", enc_secret[:12]):
        assert fragment not in m.id
        assert fragment not in m.name
        assert m.description is not None and fragment not in m.description
        assert m.pricing is not None and fragment not in m.pricing["prompt"]
