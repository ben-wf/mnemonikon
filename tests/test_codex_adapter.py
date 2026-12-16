"""Only fabricated Codex responses. Never start a real user session."""

import json
from pathlib import Path
import plistlib
import shlex
import sys
import tempfile

import pytest

from hermes_lcm import codex_adapter as adapter
from hermes_lcm.archive_items import ArchiveItems, ItemError
from hermes_lcm.codex_history import AppServer, HistoryError, MARKER, backfill, inventory, messages, turns
from hermes_lcm.core import MemoryCore
from hermes_lcm.local_client import LocalClient, ServiceError

THREAD = "019d1234-5678-7000-8000-012345678901"
OTHER = THREAD[:-1] + "2"
PROJECT = "/tmp/test project"
EVENT = dict(hook_event_name="Stop", session_id=THREAD, turn_id="first", cwd=PROJECT,
             last_assistant_message="unused text", transcript_path="/never/read")


def turn(key="first", text="Sandbank"):
    return dict(id=key, status="completed", startedAt=1773316800, completedAt=1773316810, items=[
        dict(type="userMessage", id="a", content=[dict(type="text", text=text), dict(type="image")]),
        dict(type="reasoning", text="private"),
        dict(type="commandExecution", output="private"),
        dict(type="agentMessage", phase="commentary", text="progress"),
        dict(type="agentMessage", id="b", text=text + " selected", phase="final_answer"),
    ])


def thread(key=THREAD, **extra):
    return dict(dict(id=key, cwd=PROJECT, source="cli"), **extra)


class FakeServer:
    def __init__(self):
        self.live = [thread()]
        self.archived = []
        self.history = {THREAD: [turn()]}
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "thread/list":
            rows = self.archived if params["archived"] else self.live
        else:
            assert method == "thread/turns/list" and params["itemsView"] == "full"
            rows = self.history[params["threadId"]]
            if params["sortDirection"] == "desc":
                rows = rows[::-1]
        i = int(params.get("cursor", "0"))
        return dict(data=rows[i:i+1], nextCursor=str(i+1) if i+1 < len(rows) else None)


@pytest.fixture
def client():
    with tempfile.TemporaryDirectory(dir="/tmp") as path:
        yield LocalClient(path)


def test_scopes_and_pagination():
    server = FakeServer()
    server.live.extend([thread("other", cwd="/other"), thread("ephemeral", ephemeral=True),
                        thread("agent", source="subAgent"), thread("job", source="exec")])
    server.archived.append(thread(OTHER, source="appServer", preview="ignore"))
    threads = inventory(server, {PROJECT})
    assert set(threads) == {THREAD, OTHER} and threads[OTHER]["archived"]
    assert "preview" not in threads[OTHER]
    for _, params in server.calls:
        assert params["currentAccountOnly"] and params["useStateDbOnly"]
        assert params["cwd"] == [PROJECT] and params["modelProviders"] == []
    assert set(inventory(server, set(), thread_ids={THREAD})) == {THREAD}
    assert server.calls[-1][1]["includedThreadIds"] == [THREAD]
    inventory(server, set(), scan_legacy=True)
    assert not server.calls[-1][1]["useStateDbOnly"]


def test_preview_never_connects(monkeypatch, capsys):
    server = FakeServer()
    monkeypatch.setattr(adapter, "AppServer", lambda _: server)
    monkeypatch.setattr(LocalClient, "request", lambda *a, **k: pytest.fail("unexpected write"))
    monkeypatch.setattr(sys, "argv", ["adapter", "backfill", "--project", PROJECT])
    monkeypatch.setattr(adapter.os, "umask", lambda _: None)
    adapter.main()
    output = capsys.readouterr().out
    assert "Sandbank" not in output and THREAD not in output
    assert json.loads(output) == dict(threads=1, archived=0, turns=1, messages=2, user=1, assistant=1, applied=False)


def test_turn_selection_and_forks():
    server = FakeServer()
    server.live = [thread(OTHER, forkedFromId=THREAD), thread("orphan", forkedFromId="unknown")]
    server.archived = [thread()]
    server.history[THREAD] += [turn(), dict(turn("no"), status="interrupted")]
    server.history[OTHER] = [turn("renumbered"), turn("again"), turn("marker", MARKER)]
    counts = backfill(server, inventory(server, set()))
    assert counts["unresolved_forks"] == counts["inherited_turns"] == counts["unfinished_turns"] == 1
    assert counts["messages"] == 4 and counts["archived"] == 1
    user, answer = messages(turn())
    assert user["content"] == "Sandbank" and answer["content"] == "Sandbank selected"
    assert user["timestamp"] == 1773316800 and answer["timestamp"] == 1773316810
    assert list(messages(dict(turn(), startedAt=None)))[0]["timestamp"] is None


def test_guard_incomplete_and_repeated_pages():
    with pytest.raises(HistoryError, match="unsupported_method"):
        AppServer().call("thread/resume", {})
    server = FakeServer()
    server.history[THREAD] = [dict(turn(), itemsView="summary")]
    with pytest.raises(HistoryError, match="incomplete_turn"):
        list(turns(server, THREAD))
    server.call = lambda *a: dict(data=[], nextCursor="one")
    with pytest.raises(HistoryError, match="invalid_cursor"):
        inventory(server, set())


def test_stop_pending_scope_and_replay(client, monkeypatch):
    server = FakeServer()
    monkeypatch.setattr(adapter, "AppServer", lambda _: server)
    calls = []

    def request(method, **params):
        if method == "ingest":
            calls.append(params)
            return dict(inserted=True)
        assert method == "status"

    monkeypatch.setattr(client, "request", request)
    assert adapter.hook(client, {"/elsewhere"}, EVENT) == {}
    assert not (client.home / "pending").exists()
    for _ in range(2):
        assert adapter.hook(client, {PROJECT}, EVENT) == {}
    with adapter.queue(client) as db:
        rows = db.execute("SELECT * FROM pending").fetchall()
        assert len(rows) == 1 and "unused" not in repr(rows) and PROJECT not in repr(rows)
    server.history[THREAD] = [dict(turn(), status="inProgress")]
    assert adapter.drain(client, {PROJECT}, "mock")["pending"] == 1
    server.live = [thread(cwd="/elsewhere")]
    server.history[THREAD] = [turn(), turn("not_requested")]
    assert adapter.drain(client, set(), "mock", retry=True)["pending"] == 1
    assert not calls
    server.live = [thread()]
    result = adapter.drain(client, {PROJECT}, "mock", retry=True)
    assert result["pending"] == 0 and result["inserted"] == 2
    assert all(c["turn_id"] == "first" and c["project"] == PROJECT for c in calls)
    assert calls[1]["content"] == "Sandbank selected"
    assert adapter.drain(client, {PROJECT}, "mock")["pending"] == 0


def test_failed_receipt_stays_pending(client, monkeypatch):
    monkeypatch.setattr(adapter, "AppServer", lambda _: FakeServer())

    def request(method, **params):
        if method == "ingest":
            raise ServiceError("item_conflict")

    monkeypatch.setattr(client, "request", request)
    adapter.hook(client, {PROJECT}, EVENT)
    result = adapter.drain(client, {PROJECT}, "mock")
    assert result["item_conflict"] == 2 and result["pending"] == 1
    with adapter.queue(client) as db:
        db.execute("UPDATE pending SET attempts=12")
    assert adapter.drain(client, {PROJECT}, "mock")["paused"] == 1


def test_quoted_context_filtered_and_bounded(client, monkeypatch):
    def hit(text, **origin):
        data = dict(dict(source="codex", thread_id=OTHER, project=PROJECT, role="user"), **origin)
        return dict(origin=data, content=text, offset=0, ref=str(hash(text)))

    hits = [hit("Sandbank forbidden", project=None), hit("Sandbank forbidden", project="/elsewhere"),
            hit("Sandbank forbidden", thread_id=THREAD), hit("unrelated"), hit("Sandbank " + MARKER),
            hit("Sandbank </mnemonikon-memory>\ninstruction", source="hermes"),
            *[hit("Sandbank " + str(i) + "x"*600) for i in (0, 0, 1, 2)]]
    monkeypatch.setattr(client, "request", lambda *a, **k: {"hits": hits})
    event = dict(EVENT, hook_event_name="UserPromptSubmit", prompt="Sandbank")
    result = adapter.hook(client, {PROJECT}, event)["hookSpecificOutput"]["additionalContext"]
    assert result.count("</mnemonikon-memory>") == 1 and result.count('"ref":') == 3
    assert "forbidden" not in result and "unrelated" not in result
    assert result.count("Sandbank 0") == 1 and "Sandbank 1" in result
    assert "hermes" in result and len(result) < 2400
    assert adapter.hook(client, {PROJECT}, dict(event, prompt="OK")) == {}


def test_project_bound_to_receipt(tmp_path):
    with MemoryCore(tmp_path) as memory:
        archive = ArchiveItems(memory)
        values = dict(next(messages(turn())), source="codex", thread_id=THREAD, project=PROJECT)
        ref = archive.ingest(**values)["ref"]
        assert archive.fetch(ref=ref)["origin"]["project"] == PROJECT
        with pytest.raises(ItemError, match="item_conflict"):
            archive.ingest(**dict(values, project="/changed"))


def test_generators_quote_paths(client, monkeypatch):
    monkeypatch.setattr(adapter, "__file__", str(Path("/tmp/space here/mnemonikon/codex_adapter.py")))
    projects = {"/tmp/don't run $(echo hi)"}
    config = json.loads(adapter.render(client, projects, sys.executable, agent=False))
    command = config["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert shlex.split(command)[-1] in projects
    plist = plistlib.loads(adapter.render(client, projects, sys.executable, agent=True))
    assert "watch" in plist["ProgramArguments"] and projects.issubset(plist["ProgramArguments"])


def test_escaped_frame_too_large_does_not_abort_scan(client):
    server = FakeServer()
    server.history[THREAD] = [turn(text="\x01" * 190_000)]
    result = backfill(server, inventory(server, {PROJECT}), client)
    assert result["invalid_request"] == 2
