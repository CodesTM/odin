"""Tests for Gemini JSON Schema sanitization of FastMCP Pydantic schemas."""

from __future__ import annotations

from odin.llm import sanitize_schema_for_gemini


def test_sanitize_fastmcp_optional_anyof_schema() -> None:
    fastmcp_schema = {
        "title": "qbit_torrentsArguments",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "state_filter": {"title": "State Filter", "type": "string", "default": "all"},
            "category": {
                "title": "Category",
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
            },
            "limit": {"title": "Limit", "type": "integer", "default": 50},
        },
        "required": ["state_filter"],
    }

    clean = sanitize_schema_for_gemini(fastmcp_schema)
    assert clean["type"] == "OBJECT"
    assert "additionalProperties" not in clean
    assert "title" not in clean
    assert clean["properties"]["category"]["type"] == "STRING"
    assert clean["properties"]["category"]["nullable"] is True
    assert clean["properties"]["limit"]["type"] == "INTEGER"
    assert clean["required"] == ["state_filter"]
