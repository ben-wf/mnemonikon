"""Contract tests for the optional exchange. All messages are fictional."""

from types import SimpleNamespace
import tempfile

import pytest

from hermes_lcm.hermes_bridge import configured_bridge
from hermes_lcm.local_client import pending_db
from hermes_lcm.core import MemoryCore


@pytest.fixture
def exchange(tmp_path):
    with tempfile.TemporaryDirectory(dir="/tmp") as home, MemoryCore(tmp_path) as memory:
        store = memory._storage.messages
        engine = SimpleNamespace(_store=store, bound_session_id="session", current_session_id="session",
                                 current_session_platform="cli", side_channel_active=False,
                                 current_session_stateless=False, current_session_ignored=False)
        settings = dict(share_cli=True, profile="demo", home=home, projects=["/tmp/work"])
        ctx = SimpleNamespace(get_config=lambda key, default: settings)
        bridge = configured_bridge(ctx, engine)
        assert bridge is not None
        payload = dict(user_message="Sandbank", assistant_response="Sandbank chosen", turn_id="turn",
                       session_id="session", platform="cli")
        yield engine, bridge, payload


def append(engine, payload, answer=None):
    store = engine._store
    return store.append_batch("session", [
        {"role": "user", "content": payload["user_message"]},
        {"role": "tool", "content": "private output"},
        {"role": "assistant", "content": answer or payload["assistant_response"]},
    ], source="cli")


def test_disabled_and_invalid_config():
    for config in [None, {}, dict(share_cli="true"), dict(share_cli=True, profile="demo", projects=[])]:
        ctx = SimpleNamespace(get_config=lambda key, default: config)
        assert configured_bridge(ctx, None) is None


@pytest.mark.parametrize("changes", [dict(parent_session_id="other"), dict(session_id="other"),
                                     dict(turn_id=None), dict(side_question_token="other"),
                                     dict(platform="telegram")])
def test_unapproved_prevents_both_directions(exchange, monkeypatch, changes):
    engine, bridge, payload = exchange
    for client in (bridge.client, bridge.prompt_client, bridge.tool_client):
        monkeypatch.setattr(client, "request", lambda *a, **k: pytest.fail("unexpected request"))
    baseline = {"context": "policy"}
    assert bridge.before(engine, dict(payload, **changes), baseline) == baseline
    append(engine, payload)
    bridge.after(engine, payload)
    assert not (bridge.client.home / "pending").exists()


def test_nonprimary_host_rejects_shared_turn(exchange, monkeypatch):
    engine, bridge, payload = exchange
    engine._host_primary = lambda sid: False
    for client in (bridge.client, bridge.prompt_client, bridge.tool_client):
        monkeypatch.setattr(client, "request", lambda *a, **k: pytest.fail("unexpected request"))
    assert bridge.before(engine, payload, {}) == {}
    assert not bridge.started
    assert "shared_history_unavailable" in bridge.tool(engine, "mnemonikon_search", {})


def test_offline_then_recover_and_no_duplicate_post(exchange, monkeypatch):
    engine, bridge, payload = exchange
    bridge.before(engine, payload, {})
    first = append(engine, payload)
    bridge.after(engine, payload)
    with pending_db(bridge.client, bridge.adapter) as db:
        rows = db.execute("SELECT * FROM pending").fetchall()
        assert len(rows) == 2 and "Sandbank" not in repr(rows)
    writes = []

    def request(method, **params):
        if method == "ingest":
            writes.append(params)
            return {"inserted": True}
        assert method == "recall"
        return dict(hits=[dict(ref="mn1:fake", offset=0, content="Sandbank recalled",
                               origin=dict(source="codex", thread_id="one", role="user", project="/tmp/work"))])

    for client in (bridge.client, bridge.prompt_client, bridge.tool_client):
        monkeypatch.setattr(client, "request", request)
    payload.update(turn_id="again")
    context = bridge.before(engine, payload, {"context": "policy"})["context"]
    assert context.startswith("policy") and "Sandbank recalled" in context
    second = append(engine, payload)
    bridge.after(engine, payload)
    bridge.after(engine, payload)
    assert [w["item_id"] for w in writes] == list(map(str, (first[0], first[2], second[0], second[2])))
    assert [w["turn_id"] for w in writes] == ["turn", "turn", "again", "again"]
    assert all(w["source"] == "hermes" and w["role"] != "tool" for w in writes)
    with pending_db(bridge.client, bridge.adapter) as db:
        assert not db.execute("SELECT * FROM pending").fetchall()


def test_unverified_rows_never_sent(exchange, monkeypatch):
    engine, bridge, payload = exchange
    append(engine, payload)
    sent = []
    monkeypatch.setattr(bridge.client, "request", lambda method, **k: sent.append(k))
    monkeypatch.setattr(bridge.prompt_client, "request", lambda *a, **k: {"hits": []})
    bridge.before(engine, payload, {})
    bridge.after(engine, payload)
    assert not sent
    bridge.before(engine, payload, {})
    append(engine, payload, answer="[filtered]")
    bridge.after(engine, payload)
    assert [w["role"] for w in sent] == ["user"]
    bridge.before(engine, payload, {})
    append(engine, payload)
    engine.current_session_stateless = True
    bridge.after(engine, payload)
    assert len(sent) == 1


def test_permanent_conflict_does_not_block_next_row(exchange, monkeypatch):
    from hermes_lcm.local_client import ServiceError

    engine, bridge, payload = exchange
    delivered = []

    def request(method, **params):
        if method == "recall":
            return {"hits": []}
        if params["role"] == "user":
            raise ServiceError("item_conflict")
        delivered.append(params["role"])

    for client in (bridge.client, bridge.prompt_client, bridge.tool_client):
        monkeypatch.setattr(client, "request", request)
    bridge.before(engine, payload, {})
    append(engine, payload)
    bridge.after(engine, payload)
    assert delivered == ["assistant"]
    with pending_db(bridge.client, bridge.adapter) as db:
        assert db.execute("SELECT blocked FROM pending").fetchall() == [("item_conflict",)]


def test_desktop_requires_opt_in_and_native_context_on_every_operation(exchange, monkeypatch):
    import json
    import sys

    engine, cli_bridge, payload = exchange
    engine.current_session_platform = payload["platform"] = "desktop"
    local = [False]
    monkeypatch.setitem(sys.modules, "hermes_cli.process_identity",
                        SimpleNamespace(serves_local_desktop_now=lambda: local[0]))
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_session", SimpleNamespace(turn_origin=lambda: None))
    cfg = dict(share_desktop=True, full_profile=True, profile="demo", home=str(cli_bridge.client.home))
    bridge = configured_bridge(SimpleNamespace(get_config=lambda *a: cfg), engine)
    sent = []

    def request(method, **params):
        if method == "recall":
            return {"hits": []}
        sent.append(params["role"])

    for client in (bridge.client, bridge.prompt_client, bridge.tool_client):
        monkeypatch.setattr(client, "request", request)
    bridge.before(engine, payload, {})
    assert not bridge.started
    local[0] = True
    assert not cli_bridge._allowed(engine)
    bridge.before(engine, payload, {})
    assert bridge.started
    args = {"query": "Sandbank"}
    assert "hits" in json.loads(bridge.tool(engine, "mnemonikon_search", args))
    local[0] = False
    assert "error" in json.loads(bridge.tool(engine, "mnemonikon_search", args))
    bridge.after(engine, payload)
    assert not sent
    local[0] = True
    bridge.before(engine, payload, {})
    engine._store.append_batch("session", [
        {"role": "user", "content": payload["user_message"]},
        {"role": "tool", "content": "hidden"},
        {"role": "assistant", "content": payload["assistant_response"]},
    ], source="desktop")
    bridge.after(engine, dict(payload, side_question_token="unused-lease"))
    assert sent == ["user", "assistant"]
    assert not bridge.started


def test_approved_retries_without_another_turn_and_repairs_missing_receipt(exchange, monkeypatch):
    from hermes_lcm.hermes_bridge import retry_approved
    from hermes_lcm.archive_items import ArchiveItems
    from hermes_lcm.reconciliation import Receipts
    from hermes_lcm.retention import purge

    engine, old, payload = exchange
    cfg = dict(home=str(old.client.home), profile="demo", full_profile=True, share_cli=True)
    ctx = SimpleNamespace(get_config=lambda *a: cfg)
    bridge = configured_bridge(ctx, engine)
    append(engine, payload)  # unrelated rows, never approved
    bridge.before(engine, payload, {})
    ids = append(engine, payload)
    bridge.after(engine, payload)
    bridge = configured_bridge(ctx, engine)  # host restart
    folder = bridge.client.home / "profiles" / "demo"
    folder.mkdir(parents=True)
    with MemoryCore(folder) as shared:
        archive = ArchiveItems(shared)
        sent = []

        def send(method, **params):
            sent.append(params["item_id"])
            return archive.ingest(**params)

        monkeypatch.setattr(bridge.client, "request", send)
        retry_approved(bridge)
        retry_approved(bridge, Receipts(bridge.client, "hermes"))
        assert sent == [str(ids[0]), str(ids[2])]
        with archive.store.write_transaction() as db:
            db.execute("DELETE FROM mnemonikon_items WHERE store_id=1")
            db.execute("DELETE FROM messages WHERE store_id=1")
        retry_approved(bridge, Receipts(bridge.client, "hermes"))
        assert sent[-1] == str(ids[0]) and len(sent) == 3
        with archive.store.write_transaction() as db:
            purge(db, "hermes", {"session"})
        retry_approved(bridge, Receipts(bridge.client, "hermes"))
        assert len(sent) == 3
        with pending_db(bridge.client, bridge.adapter) as queue:
            assert queue.execute("SELECT count(*) FROM approved").fetchone()[0] == 0


def test_background_email_rechecks_current_allowlist(exchange, monkeypatch):
    import sys
    from hermes_lcm.hermes_bridge import retry_approved

    engine, old, payload = exchange
    cfg = dict(home=str(old.client.home), profile="demo", full_profile=True,
               gateway_owners={"email": "hermes-allowlist"})
    bridge = configured_bridge(SimpleNamespace(get_config=lambda *a: cfg), engine)
    engine.current_session_platform = payload["platform"] = "email"
    values = {"HERMES_SESSION_PLATFORM": "email", "HERMES_SESSION_ID": "session",
              "HERMES_SESSION_USER_ID": "one@example.org", "HERMES_SESSION_CHAT_TYPE": "dm"}
    scope = {"EMAIL_ALLOWED_USERS": "one@example.org"}
    monkeypatch.setitem(sys.modules, "gateway", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "gateway.session_context", SimpleNamespace(
        bound_session_env=lambda key: values.get(key, "")))
    monkeypatch.setitem(sys.modules, "gateway.platforms", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "gateway.platforms._shared", SimpleNamespace(
        get_scoped_secret=scope.get, decode_json_list_literal=lambda x: x))
    bridge.before(engine, payload, {})
    engine._store.append_batch("session", [
        {"role": "user", "content": payload["user_message"]},
        {"role": "assistant", "content": payload["assistant_response"]}], source="email")
    bridge.after(engine, payload)
    scope["EMAIL_ALLOWED_USERS"] = "different@example.org"
    monkeypatch.setattr(bridge.client, "request", lambda *a, **k: pytest.fail("sender revoked"))
    retry_approved(bridge)
    with pending_db(bridge.client, bridge.adapter) as db:
        assert db.execute("SELECT blocked FROM pending").fetchall() == [("owner_unverified",)] * 2
        approvals = repr(db.execute("SELECT * FROM approved").fetchall())
        assert "Sandbank" not in approvals and "example.org" not in approvals


@pytest.mark.parametrize("overrides,expected", [
    ({}, (4, 15)),
    ({"prompt_timeout_s": 6.5, "tool_timeout_s": 23}, (6.5, 23)),
    ({"prompt_timeout_s": True, "tool_timeout_s": -1}, (4, 15)),
    ({"prompt_timeout_s": "nan", "tool_timeout_s": 21}, (4, 21)),
])
def test_timeout_budgets_are_independent(exchange, monkeypatch, overrides, expected):
    import json
    from hermes_lcm.local_client import LocalClient

    engine, old, payload = exchange
    config = dict(share_cli=True, full_profile=True, profile="demo", home=str(old.client.home), **overrides)
    bridge = configured_bridge(SimpleNamespace(get_config=lambda *a: config), engine)
    calls = []

    def request(self, method, **params):
        calls.append((method, self.timeout, self.path))
        if method == "fetch":
            return dict(offset=0, content="Sandbank", total_chars=8)
        return {"hits": []} if method == "recall" else {"inserted": True}

    monkeypatch.setattr(LocalClient, "request", request)
    bridge.before(engine, payload, {})
    assert "hits" in json.loads(bridge.tool(engine, "mnemonikon_search", {"query": "Sandbank"}))
    assert "content" in json.loads(bridge.tool(engine, "mnemonikon_fetch", {"ref": "sample"}))
    append(engine, payload)
    bridge.after(engine, payload)
    assert [(method, value) for method, value, _ in calls] == [
        ("recall", expected[0]), ("recall", expected[1]), ("fetch", expected[1]),
        ("ingest", 1.5), ("ingest", 1.5),
    ]
    assert {path for _, _, path in calls} == {old.client.path}
