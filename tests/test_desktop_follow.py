"""Desktop recovery uses fabricated receipts and a separate protected archive."""

from contextlib import closing
import json
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

import pytest

from hermes_lcm.desktop_follow import reconcile
from hermes_lcm.hermes_bridge import configured_bridge, _local_desktop
from hermes_lcm.local_client import pending_db


@pytest.fixture
def desktop(tmp_path):
    with tempfile.TemporaryDirectory(dir="/tmp") as private:
        config = dict(home=private, profile="demo", share_desktop=True, desktop_sync_after=0, full_profile=True)
        engine = SimpleNamespace(_store=SimpleNamespace(db_path=tmp_path / "lcm.db"))
        bridge = configured_bridge(SimpleNamespace(get_config=lambda *a: config), engine)
        assert bridge.desktop_sync_after == 0
        with (closing(sqlite3.connect(engine._store.db_path, isolation_level=None)) as native,
              closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as state):
            native.executescript("""
                CREATE TABLE messages (store_id INTEGER PRIMARY KEY, source TEXT, session_id TEXT,
                    role TEXT, observed_at REAL, observed_at_source TEXT, tool_calls TEXT, content TEXT);
                INSERT INTO messages VALUES
                    (1,'desktop','example','user',10,'host_message_timestamp',NULL,'Frage'),
                    (2,'desktop','example','assistant',11,'host_message_timestamp','[]','internal'),
                    (3,'desktop','example','tool',12,'host_message_timestamp',NULL,'private'),
                    (4,'desktop','example','assistant',13,'host_message_timestamp',NULL,'Antwort');
            """)
            state.executescript("""
                CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE sessions (id TEXT, created_source TEXT, parent_session_id TEXT);
                CREATE TABLE session_admissions (target_session_id TEXT, admission_id TEXT, status TEXT,
                    outcome TEXT, payload_json TEXT);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, timestamp REAL,
                    platform_message_id TEXT, active INTEGER, display_kind TEXT, finish_reason TEXT, tool_calls TEXT);
                INSERT INTO sessions VALUES ('example','desktop',NULL);
                INSERT INTO session_admissions VALUES
                    ('example','stable','terminal','completed','{"surface_v1":{"client":{"kind":"desktop"}}}');
                INSERT INTO messages VALUES (1,'example','user',10,'stable',1,NULL,NULL,NULL),
                    (2,'example','assistant',13,NULL,1,NULL,'stop',NULL);
            """)
            policy = dict(source="gui", platform="desktop", config_json='{"desktop_local":true}',
                          request_json="{}", safe_mode=False, ignore_user_config=False)
            state.execute("INSERT INTO state_meta VALUES ('gateway.local_policy.v1:example', ?)",
                          (json.dumps(dict(policy=policy)),))
            sent = []
            bridge.client.request = lambda method, **kw: sent.append(kw)
            yield bridge, native, state, sent


def test_reconcile_after_lost_post_and_restart(tmp_path, desktop):
    bridge, _, state, sent = desktop
    state.execute("UPDATE session_admissions SET status='running'")
    reconcile(bridge, tmp_path, 0)
    assert not sent
    with pending_db(bridge.client, bridge.desktop_adapter) as q:
        assert q.execute("SELECT key FROM desktop_work").fetchall() == [(1,)]
        q.execute("UPDATE desktop_work SET due=0")
    state.execute("UPDATE session_admissions SET status='terminal'")
    reconcile(bridge, tmp_path, 0)
    reconcile(bridge, tmp_path, 0)
    assert [(x["item_id"], x["role"], x["content"]) for x in sent] == [
        ("1", "user", "Frage"), ("4", "assistant", "Antwort")]
    assert {x["turn_id"] for x in sent} == {"stable"}


@pytest.mark.parametrize("sql", [
    "DELETE FROM state_meta",
    "UPDATE state_meta SET value=replace(value,'true','false')",
    "UPDATE sessions SET parent_session_id='parent'",
    "UPDATE session_admissions SET target_session_id='other'",
    "UPDATE session_admissions SET outcome='failed'",
    "UPDATE session_admissions SET payload_json='{}'",
    "UPDATE messages SET display_kind='system' WHERE role='user'",
    "UPDATE messages SET timestamp=99 WHERE role='assistant'",
    "UPDATE messages SET tool_calls='[]' WHERE role='assistant'",
    "UPDATE messages SET platform_message_id='elsewhere' WHERE role='user'",
])
def test_unverified_or_incomplete_rows_are_not_sent(tmp_path, desktop, sql):
    bridge, _, state, sent = desktop
    state.execute(sql)
    reconcile(bridge, tmp_path, 0)
    assert sent == []


def test_retry_after_second_write_uses_same_identity(tmp_path, desktop):
    bridge, native, _, sent = desktop
    send = bridge.client.request

    def fail(method, **params):
        if params["role"] == "assistant":
            raise TimeoutError
        send(method, **params)

    bridge.client.request = fail
    with pytest.raises(TimeoutError):
        reconcile(bridge, tmp_path, 0)
    bridge.client.request = send
    reconcile(bridge, tmp_path, 0)
    assert sent[0] == sent[1] and sent[2]["item_id"] == "4"
    assert native.execute("SELECT count(*) FROM messages").fetchone()[0] == 4


def test_sync_boundary_and_no_cross_turn_matching(tmp_path, desktop):
    bridge, native, _, sent = desktop
    native.execute("UPDATE messages SET role='user' WHERE store_id=3")
    reconcile(bridge, tmp_path, 0)
    assert not sent
    with pending_db(bridge.client, bridge.desktop_adapter) as q:
        q.execute("DELETE FROM desktop_cursor")
    native.execute("UPDATE messages SET role='tool' WHERE store_id=3")
    reconcile(bridge, tmp_path, 1)
    assert not sent


def test_async_desktop_policy_requires_native_mark(monkeypatch):
    policy = SimpleNamespace(source="gui", platform="desktop", config_json='{"desktop_local":true}',
                             request_json="{}", safe_mode=False, ignore_user_config=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.process_identity",
                        SimpleNamespace(serves_local_desktop_now=lambda: False))
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_session", SimpleNamespace(turn_origin=lambda: None))
    monkeypatch.setitem(sys.modules, "gateway.session_policy", SimpleNamespace(active_policy=lambda: policy))
    assert _local_desktop()
    policy.config_json = "{}"
    assert not _local_desktop()


def test_audit_recovers_late_proof_behind_cursor_and_skips_duplicate(tmp_path, desktop):
    from hermes_lcm.desktop_follow import audit_desktop
    from hermes_lcm.reconciliation import Receipts
    from hermes_lcm.core import MemoryCore
    from hermes_lcm.archive_items import ArchiveItems

    bridge, _, state, sent = desktop
    state.execute("UPDATE session_admissions SET status='terminal',outcome='failed'")
    reconcile(bridge, tmp_path, 0)
    state.execute("UPDATE session_admissions SET outcome='completed'")
    reconcile(bridge, tmp_path, 0)
    assert not sent
    folder = bridge.client.home / "profiles" / "demo"
    folder.mkdir(parents=True)
    with MemoryCore(folder) as core:
        archive = ArchiveItems(core)

        def deliver(method, **params):
            sent.append(params["item_id"])
            return archive.ingest(**params)

        bridge.client.request = deliver
        for after in (1, 0, 0):
            assert audit_desktop(bridge, tmp_path, after, Receipts(bridge.client, "hermes"), 0) == 0
        assert sent == ["1", "4"]


def test_very_late_admission_can_recover_but_conflict_stays_blocked(tmp_path, desktop):
    from hermes_lcm.desktop_follow import audit_desktop
    bridge, _, state, sent = desktop
    state.execute("UPDATE session_admissions SET status='running'")
    reconcile(bridge, tmp_path, 0)
    with pending_db(bridge.client, bridge.desktop_adapter) as q:
        q.execute("UPDATE desktop_work SET since=0,due=0")
        reconcile(bridge, tmp_path, 0)
        assert q.execute("SELECT blocked FROM desktop_work").fetchone()[0] == 2
        state.execute("UPDATE session_admissions SET status='terminal',outcome='completed'")
        audit_desktop(bridge, tmp_path, 0, bridge.client, 0)
        assert len(sent) == 2
        assert not q.execute("SELECT 1 FROM desktop_work").fetchone()
        q.execute("INSERT INTO desktop_work VALUES(1,0,0,1)")
        audit_desktop(bridge, tmp_path, 0, bridge.client, 0)
        assert len(sent) == 2
