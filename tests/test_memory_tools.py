"""Private archive tools and native Ledger provenance on invented data."""

from io import BytesIO, StringIO
import json
from types import SimpleNamespace
import sys

import pytest

from hermes_lcm.archive_items import ArchiveItems, ItemError
from hermes_lcm.core import MemoryCore
from hermes_lcm.hermes_bridge import configured_bridge
from hermes_lcm.memory_tools import StdioServer, call_tool


def test_native_rows_require_explicit_history_and_verified_fetch(tmp_path):
    with MemoryCore(tmp_path) as memory:
        store = memory._storage.messages
        store.append("historic", {"role": "user", "content": "Nordlicht selected"}, source="cli")
        store.append("historic", {"role": "tool", "content": "Nordlicht tool output"}, source="cli")
        normal = ArchiveItems(memory)
        assert not normal.recall(query="Nordlicht")["hits"]
        history = ArchiveItems(memory, ledger_history=True)
        hit, = history.recall(query="Nordlicht")["hits"]
        origin = hit["origin"]
        assert origin["source"] == "hermes" and origin["platform"] == "cli"
        assert origin["thread_id"] == "historic" and "turn_id" not in origin
        assert history.fetch(ref=hit["ref"])["content"] == "Nordlicht selected"
        with pytest.raises(ItemError, match="stale_reference"):
            normal.fetch(ref=hit["ref"])


def test_mcp_exchange_limits_methods_and_preserves_offsets():
    requests = []

    def request(method, **params):
        requests.append(method)
        return {"offset": 3, "content": "Tür", "total_chars": 8}

    client = SimpleNamespace(request=request)
    server = StdioServer(client)
    lines = [
        {"id": 0, "method": "tools/list"},
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "mnemonikon_fetch",
                                                   "arguments": {"ref": "test", "offset": 3}}},
        {"id": 4, "method": "tools/call", "params": {"name": "ingest", "arguments": {}}},
    ]
    stream = BytesIO(b"".join(json.dumps(dict(r, jsonrpc="2.0")).encode() + b"\n" for r in lines))
    output = StringIO()
    server.serve(stream, output)
    replies = list(map(json.loads, output.getvalue().splitlines()))
    assert "error" in replies[0] and len(replies) == 5
    assert replies[1]["result"]["protocolVersion"] == "2025-06-18"
    info = replies[1]["result"]["serverInfo"]
    assert info["name"] == info["title"] == "Mnemonikon"
    assert [t["name"] for t in replies[2]["result"]["tools"]] == ["mnemonikon_search", "mnemonikon_fetch"]
    assert json.loads(replies[3]["result"]["content"][0]["text"])["next_offset"] == 6
    assert replies[4]["result"]["isError"]
    assert call_tool(client, "mnemonikon_search", {"query": "abc", "profile": "other"})["error"]
    assert requests == ["fetch"]


def test_gateway_requires_bound_owner_and_rechecks_after_switch(tmp_path, monkeypatch):
    cfg = {"profile": "demo", "home": "/tmp/mn-unused", "full_profile": True,
           "gateway_owners": {"telegram": "owner"}}
    ctx = SimpleNamespace(get_config=lambda *a: cfg)
    values = {"HERMES_SESSION_PLATFORM": "telegram", "HERMES_SESSION_ID": "s1",
              "HERMES_SESSION_USER_ID": "owner", "HERMES_SESSION_CHAT_TYPE": "dm"}
    monkeypatch.setitem(sys.modules, "gateway", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "gateway.session_context", SimpleNamespace(
        bound_session_env=lambda key: values.get(key, "")))
    with MemoryCore(tmp_path) as memory:
        engine = SimpleNamespace(_store=memory._storage.messages, current_session_platform="telegram",
                                 bound_session_id="s1", current_session_id="s1", side_channel_active=False,
                                 current_session_stateless=False, current_session_ignored=False)
        bridge = configured_bridge(ctx, engine)
        event = dict(session_id="s1", turn_id="t1", platform="telegram", user_message="Nordlicht")
        for client in (bridge.client, bridge.prompt_client, bridge.tool_client):
            monkeypatch.setattr(client, "request", lambda *a, **k: {"hits": []})

        def allowed():
            return "hits" in json.loads(bridge.tool(engine, "mnemonikon_search", {"query": "Nordlicht"}))

        assert not allowed()
        bridge.before(engine, event, {})
        assert allowed()
        for key, value in (("CHAT_TYPE", "group"), ("USER_ID", "other"), ("ID", "other"),
                           ("PLATFORM", "other"), ("CHAT_TYPE", ""), ("USER_ID", "")):
            with monkeypatch.context() as m:
                m.setitem(values, "HERMES_SESSION_" + key, value)
                assert not allowed()
        assert allowed()
        bridge.after(engine, event)
        assert not allowed()


def test_email_access_follows_current_hermes_profile(monkeypatch):
    from hermes_lcm.hermes_bridge import _gateway_owner

    engine = SimpleNamespace(current_session_platform="email", bound_session_id="owner-test")
    values = {"HERMES_SESSION_PLATFORM": "email", "HERMES_SESSION_ID": "owner-test",
              "HERMES_SESSION_USER_ID": "one@example.org", "HERMES_SESSION_CHAT_TYPE": "dm"}
    monkeypatch.setitem(sys.modules, "gateway", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "gateway.session_context", SimpleNamespace(
        bound_session_env=lambda key: values.get(key, "")))
    monkeypatch.setitem(sys.modules, "gateway.platforms", SimpleNamespace())
    scope = {"EMAIL_ALLOWED_USERS": "two@example.org, ONE@example.org"}
    adapter = SimpleNamespace(get_scoped_secret=scope.get, decode_json_list_literal=lambda value: (
        json.loads(value) if value.startswith("[") else value))
    monkeypatch.setitem(sys.modules, "gateway.platforms._shared", adapter)
    assert _gateway_owner(engine, "hermes-allowlist")
    scope["EMAIL_ALLOWED_USERS"] = '["two@example.org", "three@example.org"]'
    assert not _gateway_owner(engine, "hermes-allowlist")
    values["HERMES_SESSION_USER_ID"] = "three@example.org"
    assert _gateway_owner(engine, "hermes-allowlist")
    for value in ("*", "", "missing@example.org", "[invalid"):
        scope["EMAIL_ALLOWED_USERS"] = value
        assert not _gateway_owner(engine, "hermes-allowlist")


def test_common_tool_matches_cannot_hide_or_replace_a_real_message(tmp_path):
    with MemoryCore(tmp_path) as memory:
        store = memory._storage.messages
        text = "a " * 12000 + "Nordlicht selected"
        store.append("historic", {"role": "user", "content": text}, source="cli")
        store.append_batch("historic", [{"role": "tool", "content": "Nordlicht output"}] * 100, source="cli")
        history = ArchiveItems(memory, ledger_history=True)
        hit, = history.recall(query="Nordlicht")["hits"]
        assert hit["offset"] > 0 and "Nordlicht" in hit["content"]
        assert text[hit["offset"]:][:len(hit["content"])] == hit["content"]


@pytest.mark.parametrize("source", ["codex", "hermes"])
def test_query_returns_verified_short_reply_from_exact_turn(tmp_path, source):
    from hermes_lcm.shared_context import recall_context

    with MemoryCore(tmp_path) as memory:
        archive = ArchiveItems(memory)
        key = dict(source=source, thread_id="one", turn_id="first", project="/sample")
        archive.ingest(**key, item_id="1", role="user", content="Sandbank")
        for changed in (dict(turn_id="second"), dict(thread_id="two"), dict(project="/elsewhere"),
                        dict(source="codex" if source == "hermes" else "hermes")):
            archive.ingest(**dict(key, **changed), item_id="2", role="assistant", content="irrelevant")
        hit, = archive.recall(query="Sandbank")["hits"]
        assert "reply" not in hit
        answer = archive.ingest(**key, item_id="3", role="assistant", content="Morgenwind")
        hit, = archive.recall(query="Sandbank")["hits"]
        assert hit["reply"]["ref"] == answer["ref"]
        assert archive.fetch(ref=hit["reply"]["ref"])["content"] == "Morgenwind"
        client = SimpleNamespace(request=lambda *args, **kwargs: {"hits": [hit]})
        context = recall_context(client, set(), "Sandbank", codex_thread="another")
        assert "Morgenwind" in context and "irrelevant" not in context
        hit["reply"]["origin"]["thread_id"] = "another"
        assert "Morgenwind" not in recall_context(client, set(), "Sandbank", codex_thread="another")


@pytest.mark.parametrize("extra,expected", [([], 15), (["--tool-timeout", "22.5"], 22.5)])
def test_mcp_tool_timeout(monkeypatch, extra, expected):
    from hermes_lcm import memory_tools

    seen = []
    monkeypatch.setattr(sys, "argv", ["memory_tools", "--profile", "demo", "--full-profile", *extra])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO()))
    monkeypatch.setattr(StdioServer, "serve", lambda self, *a: seen.append(self.client.timeout))
    memory_tools.main()
    assert seen == [expected]
