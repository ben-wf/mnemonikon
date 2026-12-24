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
        elif method == "thread/items/list":
            assert params["deferOutput"] == {}
            turn = next(t for t in self.history[params["threadId"]] if t["id"] == params["turnId"])
            rows = [dict(turnId=turn["id"], item=item) for item in turn["items"]]
        else:
            assert method == "thread/turns/list" and params["itemsView"] in ("full", "notLoaded")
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


def test_periodic_repair_lost_hook_partial_paused_and_deleted(client, monkeypatch):
    from hermes_lcm.retention import purge

    server = FakeServer()
    server.live = [thread(updatedAt=1), thread("private", cwd="/excluded")]
    server.archived = [thread(OTHER, updatedAt=2, archived=True)]
    server.history[OTHER] = [turn("missed"), dict(turn("running"), status="inProgress")]
    monkeypatch.setattr(adapter, "AppServer", lambda _: server)
    profile = client.home / "profiles" / client.path.stem
    profile.mkdir(parents=True)
    with MemoryCore(profile) as memory:
        archive = ArchiveItems(memory)
        archive.ingest(source="codex", thread_id=THREAD, project=PROJECT, **next(messages(turn())))
        delivered = []

        def send(method, **params):
            assert method == "ingest"
            delivered.append((params["thread_id"], params["turn_id"], params["role"]))
            return archive.ingest(**params)

        client.request = send
        adapter.hook(client, {PROJECT}, EVENT)
        with adapter.queue(client) as db:
            db.execute("UPDATE pending SET attempts=12")
        previous = {}
        counts = adapter.audit(client, {PROJECT}, "mock", previous, 0)
        assert counts["inserted"] == 3 and counts["existing"] == 1 and not counts["paused"]
        assert delivered == [(THREAD, "first", "assistant"),
                             (OTHER, "missed", "user"), (OTHER, "missed", "assistant")]
        with adapter.queue(client) as db:
            assert not db.execute("SELECT 1 FROM pending").fetchall()
        adapter.audit(client, {PROJECT}, "mock", previous, 300)
        assert adapter.audit(client, {PROJECT}, "mock", previous, 600)["threads"] == 0
        # A hole with unchanged upstream timestamps still triggers a rescan.
        with archive.store.write_transaction() as db:
            sid, = db.execute("SELECT store_id FROM mnemonikon_items WHERE thread_id=? LIMIT 1", (OTHER,)).fetchone()
            db.execute("DELETE FROM mnemonikon_items WHERE store_id=?", (sid,))
            db.execute("DELETE FROM messages WHERE store_id=?", (sid,))
        assert adapter.audit(client, {PROJECT}, "mock", previous, 900)["inserted"] == 1
        with archive.store.write_transaction() as db:
            purge(db, "codex", {OTHER})
        counts = adapter.audit(client, {PROJECT}, "mock", previous, 100000)
        assert counts["retired"] == 1 and len(delivered) == 4
        assert not db.execute("SELECT 1 FROM mnemonikon_items WHERE thread_id=?", (OTHER,)).fetchall()


def test_periodic_retry_after_disconnect_and_fork_prefix(client, monkeypatch):
    server = FakeServer()
    server.live += [thread(OTHER, forkedFromId=THREAD)]
    server.history[OTHER] = [turn("inherited"), turn("child", "Abzweigung")]
    monkeypatch.setattr(adapter, "AppServer", lambda _: server)
    profile = client.home / "profiles" / client.path.stem
    profile.mkdir(parents=True)
    previous = {}
    with MemoryCore(profile) as memory:
        archive = ArchiveItems(memory)

        def disconnected(method, **kwargs):
            archive.ingest(**kwargs)
            raise TimeoutError()

        client.request = disconnected
        with pytest.raises(TimeoutError):
            adapter.audit(client, {PROJECT}, "mock", previous, 0)
        assert not previous
        client.request = lambda method, **kwargs: archive.ingest(**kwargs)
        result = adapter.audit(client, {PROJECT}, "mock", previous, 300)
        assert result["existing"] == 1 and result["inserted"] == 3
        assert result["inherited_turns"] == 1
        assert archive.store.connection.execute("SELECT count(*) FROM messages").fetchone()[0] == 4


def test_moved_thread_keeps_original_project_only_in_full_audit(client, monkeypatch):
    server = FakeServer()
    monkeypatch.setattr(adapter, "AppServer", lambda _: server)
    profile = client.home / "profiles" / client.path.stem
    profile.mkdir(parents=True)
    with MemoryCore(profile) as memory:
        archive = ArchiveItems(memory)
        def send(method, **params):
            try:
                return archive.ingest(**params)
            except ItemError as exc:
                raise ServiceError(str(exc)) from exc

        client.request = send
        refs = [archive.ingest(source="codex", thread_id=THREAD, project=PROJECT, **m)["ref"]
                for m in messages(turn())]
        server.live = [thread(cwd="/moved")]
        scoped = adapter.audit(client, {"/moved"}, "mock", {}, 0)
        assert scoped["item_conflict"] == 2
        server.history[THREAD].append(turn("new", "Woge"))
        full = adapter.audit(client, set(), "mock", {}, 0)
        assert full["original_projects"] == full["existing"] == 2 and full["inserted"] == 2
        assert all(archive.fetch(ref=r)["origin"]["project"] == PROJECT for r in refs)
        server.history[THREAD][0] = turn(text="edited")
        assert adapter.audit(client, set(), "mock", {}, 0)["item_conflict"] == 2


def test_prompt_timeout_only_changes_submit_handler(client, monkeypatch):
    monkeypatch.setattr(adapter, "__file__", "/tmp/mnemonikon/codex_adapter.py")

    def handlers(seconds):
        config = json.loads(adapter.render(client, set(), sys.executable, agent=False, prompt_timeout=seconds))
        return {name: entries[0]["hooks"][0] for name, entries in config["hooks"].items()}

    default = handlers(None)
    custom = handlers(6.5)
    assert default["Stop"] == custom["Stop"]
    assert default["UserPromptSubmit"]["command"] == default["Stop"]["command"]
    assert custom["SessionStart"]["command"] == custom["UserPromptSubmit"]["command"]
    assert len({entry["statusMessage"] for entry in default.values()}) == 3
    assert all(entry["statusMessage"].startswith("Mnemonikon · ") for entry in default.values())
    assert default["Stop"]["timeout"] == 5
    assert "--prompt-timeout" not in default["Stop"]["command"]
    submit = custom["UserPromptSubmit"]
    assert submit["timeout"] == 8
    assert shlex.split(submit["command"])[-2:] == ["--prompt-timeout", "6.5"]


@pytest.mark.parametrize("extra,expected", [([], 4), (["--prompt-timeout", "6.5"], 6.5)])
def test_prompt_hook_uses_configured_timeout(monkeypatch, extra, expected):
    from io import BytesIO
    from types import SimpleNamespace

    seen = []
    event = dict(EVENT, hook_event_name="UserPromptSubmit", prompt="Nordlicht")
    monkeypatch.setattr(sys, "argv", ["adapter", "hook", "--all-projects", *extra])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(event).encode())))
    monkeypatch.setattr(adapter, "recall_context", lambda client, *a, **k: seen.append(client.timeout))
    adapter.main()
    assert seen == [expected]


@pytest.mark.parametrize("command,seconds", [("hooks", "nan"), ("hook", "0"), ("hooks", "inf"), ("watch", "8")])
def test_bad_prompt_timeout_is_rejected(monkeypatch, command, seconds):
    monkeypatch.setattr(sys, "argv", ["adapter", command, "--all-projects", "--prompt-timeout", seconds])
    with pytest.raises(SystemExit) as exc:
        adapter.main()
    assert exc.value.code == 2


def test_prompt_scope_precedes_limit_and_compact_refetches(client, tmp_path):
    from hermes_lcm.service_search import DesktopSearch

    with MemoryCore(tmp_path) as memory:
        archive = ArchiveItems(memory)
        search = DesktopSearch(archive)
        ref = archive.ingest(source="hermes", thread_id="one", turn_id="first", item_id="1",
                             role="user", content="Sandbank im Norden")["ref"]
        for n in range(13):
            archive.ingest(source="codex", thread_id=THREAD, turn_id=str(n), item_id=str(n),
                           role="user", content=f"Sandbank {n}", project=PROJECT)
        archive.ingest(source="codex", thread_id=OTHER, turn_id="1", item_id="1", role="user",
                       content="Sandbank im Osten", project=PROJECT + " second")
        client.request = lambda name, **params: {"recall": search.recall, "fetch": archive.fetch}[name](**params)
        event = dict(EVENT, hook_event_name="UserPromptSubmit", prompt="Sandbank")
        compact = dict(hook_event_name="SessionStart", source="compact", session_id=THREAD, cwd=PROJECT)
        quote = adapter.hook(client, {PROJECT}, event)["hookSpecificOutput"]["additionalContext"]
        assert ref in quote and "Osten" not in quote and quote.count('"ref":') == 1
        with adapter.queue(client) as db:
            assert "Sandbank" not in repr(db.execute("SELECT * FROM recall_refs").fetchall())
        assert adapter.hook(client, {PROJECT}, compact)["hookSpecificOutput"] == {
            "hookEventName": "SessionStart", "additionalContext": quote}
        for change in (dict(source="fork"), dict(source="resume"), dict(session_id=OTHER),
                       dict(cwd="/unrelated"), dict(agent_id="child")):
            assert not adapter.hook(client, set(), dict(compact, **change))
        assert not adapter.hook(client, {PROJECT}, dict(event, prompt="ok"))
        assert not adapter.hook(client, {PROJECT}, compact)
        adapter.hook(client, {PROJECT}, event)
        with adapter.queue(client) as db:
            db.execute("UPDATE recall_refs SET updated=0")
        assert not adapter.hook(client, {PROJECT}, compact)
        adapter.hook(client, {PROJECT}, event)

        def deleted(name, **kwargs):
            raise ServiceError("stale_reference")
        client.request = deleted
        assert not adapter.hook(client, {PROJECT}, compact)


def test_targeted_load_and_legacy_fallback():
    server = FakeServer()
    server.history[THREAD] += [turn("other"), dict(turn("running"), status="inProgress")]
    result = list(turns(server, THREAD, newest=True, wanted={"first", "running"}))
    assert [row["id"] for row in result] == ["running", "first"]
    assert list(messages(result[1])) == list(messages(turn()))
    assert {args["turnId"] for method, args in server.calls if method == "thread/items/list"} == {"first"}
    original = server.call

    def legacy(method, params):
        if params.get("itemsView") == "notLoaded":
            raise HistoryError("request_rejected")
        return original(method, params)
    server.call = legacy
    assert list(turns(server, THREAD, wanted={"first"}))[0] == turn()

    def mismatch(method, params):
        if method == "thread/items/list":
            return {"data": [dict(turnId="wrong", item={})]}
        return original(method, params)
    server.call = mismatch
    with pytest.raises(HistoryError, match="incomplete_turn"):
        list(turns(server, THREAD, wanted={"first"}))


@pytest.mark.parametrize("legacy", [True, False])
def test_large_backfill_reopens_and_retries_smaller_pages(legacy):
    server = FakeServer()
    server.live = [thread(historyMode="legacy" if legacy else "paginated")]
    original = server.call
    resets = []
    server.restart = lambda: resets.append(True)

    def simulate(method, params):
        if params.get("itemsView") == "full" and params["limit"] > 1:
            raise HistoryError("history_page_too_large")
        return original(method, params)

    server.call = simulate
    assert backfill(server, inventory(server, set()))["messages"] == 2
    assert resets == [True]
    assert any(m == "thread/items/list" for m, _ in server.calls) is not legacy
