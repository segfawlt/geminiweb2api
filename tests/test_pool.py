"""Unit tests for geminiweb2api.pool."""

from pathlib import Path

import pytest

from geminiweb2api.pool import AccountPool, PoolEntry


def test_default_pool_and_round_trip(tmp_path: Path) -> None:
    pool_file = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=4, config_path=pool_file)

    assert pool.active_id == "u4"
    assert pool.strategy == "single"
    assert pool.select().account == 4

    pool.add_entry(account=2, label="school")
    pool.save()

    reloaded = AccountPool.load(default_account=4, config_path=pool_file)
    assert [e.id for e in reloaded.entries] == ["u4", "school-u2"]
    assert reloaded.select(override_account=2).id == "school-u2"


def test_round_robin_and_toggle(tmp_path: Path) -> None:
    pool = AccountPool(
        entries=[
            PoolEntry(id="u4", account=4, enabled=True),
            PoolEntry(id="u2", account=2, enabled=True),
            PoolEntry(id="u0", account=0, enabled=False),
        ],
        active_id="u4",
        strategy="round_robin",
        config_path=tmp_path / "pool.json",
    )

    picks = [pool.select().id for _ in range(4)]
    assert picks == ["u4", "u2", "u4", "u2"]

    pool.toggle_entry("u2")
    assert [pool.select().id for _ in range(2)] == ["u4", "u4"]


def test_remove_entry_guards_last_and_updates_active(tmp_path: Path) -> None:
    pool = AccountPool(
        entries=[
            PoolEntry(id="u4", account=4, enabled=True),
            PoolEntry(id="u2", account=2, enabled=True),
        ],
        active_id="u4",
        config_path=tmp_path / "pool.json",
    )

    pool.remove_entry("u4")
    assert pool.active_id == "u2"

    with pytest.raises(ValueError, match="last remaining"):
        pool.remove_entry("u2")


def test_temporary_settings_persist_and_env_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_TEMPORARY_CHAT", raising=False)
    pool_file = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=4, config_path=pool_file)

    assert pool.temporary_chat is True
    assert pool.temporary_tasks is True
    assert pool.temporary_for_mode("chat") is True
    assert pool.temporary_for_mode("tasks") is True

    pool.set_temporary(chat=False, tasks=True)
    pool.save()

    reloaded = AccountPool.load(default_account=4, config_path=pool_file)
    assert reloaded.temporary_chat is False
    assert reloaded.temporary_tasks is True
    assert reloaded.temporary_for_mode("chat") is False
    assert reloaded.temporary_for_mode("tasks") is True

    monkeypatch.setenv("GEMINI_TEMPORARY_CHAT", "false")
    assert reloaded.temporary_for_mode("tasks") is False
    monkeypatch.setenv("GEMINI_TEMPORARY_CHAT", "true")
    assert reloaded.temporary_for_mode("chat") is True


def test_email_and_models_round_trip_and_backwards_compat(tmp_path: Path) -> None:
    pool_file = tmp_path / "pool.json"
    pool_file.write_text(
        '{"active_id": "u0", "strategy": "single", "entries": [{"id": "u0", "account": 0}]}\n',
        encoding="utf-8",
    )

    loaded = AccountPool.load(config_path=pool_file)
    assert loaded.active_entry().email == ""
    assert loaded.active_entry().models == []

    loaded.add_entry(
        account=1,
        label="pro",
        email="gi***@gmail.com",
        models=["auto", "4-hydrogen", "neon", "carbon"],
    )
    loaded.save()

    reloaded = AccountPool.load(config_path=pool_file)
    added = reloaded.get_entry("pro-u1")
    assert added is not None
    assert added.email == "gi***@gmail.com"
    assert added.models == ["auto", "4-hydrogen", "neon", "carbon"]
