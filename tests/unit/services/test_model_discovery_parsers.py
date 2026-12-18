"""Unit tests for pure provider catalog payload parsers."""

from __future__ import annotations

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
            }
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
                "supportedGenerationMethods": ["embedContent"],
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
    assert [m.id for m in parsers._parse_catalog_body("google_gemini", "embedding", gem_body)] == [
        "text-embedding-004"
    ]
    assert [m.id for m in parsers._parse_catalog_body("google_gemini", "llm", gem_body)] == [
        "gemini-2.5-flash"
    ]

    co_body = {
        "models": [
            {
                "name": "rerank-v3.5",
                "endpoints": ["rerank"],
                "context_length": 4096,
            }
        ]
    }
    co_res = parsers._parse_catalog_body("cohere", "rerank", co_body)
    assert len(co_res) == 1 and co_res[0].id == "rerank-v3.5"

    ol_body = {
        "models": [
            {
                "name": "nomic-embed-text:latest",
                "details": {"family": "nomic-bert", "parameter_size": "137M"},
            },
            {
                "name": "llama3.2:3b",
                "details": {"family": "llama", "parameter_size": "3B"},
            },
        ]
    }
    assert [m.id for m in parsers._parse_catalog_body("ollama", "embedding", ol_body)] == [
        "nomic-embed-text:latest",
        "llama3.2:3b",
    ]
    ol_llm = parsers._parse_catalog_body("ollama", "llm", ol_body)
    assert len(ol_llm) == 2 and ol_llm[0].description is not None

    tei_emb = parsers._parse_catalog_body(
        "tei",
        "embedding",
        {"model_id": "BAAI/bge-small", "model_type": {"embedding": {}}, "version": "1.5"},
    )
    assert len(tei_emb) == 1 and tei_emb[0].description == "TEI 1.5"
    tei_rr = parsers._parse_catalog_body(
        "tei", "rerank", {"model_id": "BAAI/bge-reranker", "model_type": {"reranker": {}}}
    )
    assert len(tei_rr) == 1 and tei_rr[0].capabilities == ("rerank",)
    assert parsers._parse_catalog_body("tei", "embedding", "not-a-dict") == []

    oa_body = {
        "data": [
            {"id": "text-embedding-3-large", "dimensions": 3072},
            {"id": "gpt-4o-mini", "context_length": 128000},
            {"id": "whisper-1"},
        ]
    }
    assert [m.id for m in parsers._parse_catalog_body("openai", "embedding", oa_body)] == [
        "text-embedding-3-large"
    ]
    assert [m.id for m in parsers._parse_catalog_body("openai", "llm", oa_body)] == ["gpt-4o-mini"]
    assert len(parsers._parse_catalog_body("custom", "llm", oa_body)) == 3
