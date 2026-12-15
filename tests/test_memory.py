"""Tests for Muninn persistent SQLite memory and RBAC user management."""

from __future__ import annotations

from pathlib import Path

from odin.memory import MuninnMemory


def test_memories_crud(tmp_path: Path) -> None:
    mem = MuninnMemory(tmp_path / "muninn.db")
    m1 = mem.add_memory("Always prefer 4K for movies", "media")
    m2 = mem.add_memory("Never restart Plex during active streams", "ops")

    items = mem.list_memories()
    assert len(items) == 2
    assert items[0]["id"] == m1["id"]
    assert "4K" in mem.format_memories_for_prompt()

    assert mem.delete_memory(m1["id"]) is True
    assert len(mem.list_memories()) == 1
    assert mem.list_memories()[0]["id"] == m2["id"]


def test_rbac_seeding_and_grant_revoke(tmp_path: Path) -> None:
    mem = MuninnMemory(tmp_path / "muninn.db")
    mem.seed_users(admin_ids=[111], requester_ids=[222], default_auto_approve=True)

    admin = mem.get_user(111)
    req = mem.get_user(222)
    assert admin is not None and admin["role"] == "admin"
    assert req is not None and req["role"] == "requester" and req["auto_approve"] == 1
    assert mem.get_user(999) is None

    mem.upsert_user(333, role="requester", display_name="Brother", auto_approve=True)
    assert mem.get_user(333)["display_name"] == "Brother"
    assert mem.remove_user(333) is True
    assert mem.get_user(333) is None
