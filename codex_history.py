"""Read persisted Codex turns via local stdio. No transcript parsing or resuming."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import time

from .local_client import ServiceError
from .shared_context import MARKER


class HistoryError(RuntimeError):
    """Fixed diagnostics only. Never echo App Server payloads or stderr."""


class AppServer:
    """Single in-flight request. Do not start a model, subscribe, or approve tools."""

    def __init__(self, executable="codex", *, timeout=30):
        self.executable = executable
        self.timeout = timeout
        self.buffer = bytearray()
        self.sequence = 0

    def __enter__(self):
        self.process = subprocess.Popen(
            [self.executable, "app-server", "--stdio", "-c", "analytics.enabled=false"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=Path.home(),
        )
        try:
            self.call("initialize", {
                "clientInfo": {"name": "mnemonikon", "title": "Mnemonikon", "version": "0.1"},
                "capabilities": {"experimentalApi": False, "explicitGatewayOauth": True},
            })
            self._send({"method": "initialized", "params": {}})
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *exc):
        self.close()

    def close(self):
        with self.process as proc:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def restart(self):
        """Discard the entire oversized frame before retrying with smaller pages."""
        self.close()
        self.buffer.clear()
        self.__enter__()

    def _send(self, obj):
        self.process.stdin.write(json.dumps(obj).encode() + b"\n")
        self.process.stdin.flush()

    def _read(self, deadline):
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while True:
                if time.monotonic() >= deadline:
                    raise HistoryError("app_server_timeout")
                split = self.buffer.find(b"\n")
                if split >= 0:
                    line = self.buffer[:split]
                    del self.buffer[:split + 1]
                    return json.loads(line)
                if len(self.buffer) > 64 * 1024 * 1024:
                    raise HistoryError("history_page_too_large")
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise HistoryError("app_server_timeout")
                block = os.read(self.process.stdout.fileno(), 65536)
                if not block:
                    raise HistoryError("app_server_closed")
                self.buffer.extend(block)

    def call(self, method, params):
        if method not in {"initialize", "thread/list", "thread/turns/list", "thread/items/list"}:
            raise HistoryError("unsupported_method")
        self.sequence += 1
        self._send({"id": self.sequence, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            response = self._read(deadline)
            if not isinstance(response, dict):
                raise HistoryError("invalid_response")
            if "method" in response:
                if "id" in response:
                    self._send({"id": response["id"], "error": {"code": -32601, "message": "Unsupported"}})
                continue
            if response.get("id") != self.sequence:
                raise HistoryError("mismatched_response")
            if not isinstance(response.get("result"), dict):
                raise HistoryError("request_rejected")
            return response["result"]


def _pages(server, method, params):
    seen = set()
    while True:
        response = server.call(method, params)
        rows = response.get("data")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise HistoryError("invalid_page")
        yield from rows
        cursor = response.get("nextCursor")
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise HistoryError("invalid_cursor")
        seen.add(cursor)
        params = dict(params, cursor=cursor)


def _identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and value.strip() == value and value.isprintable()


def inventory(server, projects, *, thread_ids=None, scan_legacy=False):
    """Return only the metadata needed to scope ingestion. Drop previews and names."""
    sources = ["cli", "vscode", "appServer"]
    params = dict(limit=50, sourceKinds=sources, modelProviders=[], currentAccountOnly=True,
                  useStateDbOnly=not scan_legacy, sortKey="created_at", sortDirection="asc")
    if projects:
        params["cwd"] = sorted(projects)
    if thread_ids:
        params["includedThreadIds"] = sorted(thread_ids)
    threads = {}
    for archived in (False, True):
        for row in _pages(server, "thread/list", dict(params, archived=archived)):
            tid, cwd = row.get("id"), row.get("cwd")
            if not _identifier(tid) or not isinstance(cwd, str) or not os.path.isabs(cwd):
                continue
            if (projects and cwd not in projects) or (thread_ids and tid not in thread_ids):
                continue
            if row.get("ephemeral") or row.get("source") not in sources:
                continue
            threads[tid] = {"cwd": cwd, "archived": archived, "fork": row.get("forkedFromId"),
                            "legacy": row.get("historyMode") == "legacy",
                            "created": row.get("createdAt"), "updated": row.get("updatedAt")}
    return threads


def _selected_turns(server, thread_id, wanted, newest):
    """Page metadata first. Never fetch unrelated tools or expand deferred output."""
    params = dict(threadId=thread_id, limit=50, itemsView="notLoaded",
                  sortDirection="desc" if newest else "asc")
    for turn in _pages(server, "thread/turns/list", params):
        key = turn.get("id")
        if not _identifier(key):
            raise HistoryError("missing_turn_id")
        if wanted is not None and key not in wanted:
            continue
        items = []
        if turn.get("status") == "completed":
            options = dict(threadId=thread_id, turnId=key, sortDirection="asc", limit=64, deferOutput={})
            for entry in _pages(server, "thread/items/list", options):
                item = entry.get("item")
                if entry.get("turnId") != key or not isinstance(item, dict):
                    raise HistoryError("incomplete_turn")
                if item.get("type") in ("userMessage", "agentMessage"):
                    item = dict(item)
                    for name in ("startedAtMs", "completedAtMs"):
                        if not item.get(name) and entry.get(name):
                            item[name] = entry[name]
                    items.append(item)
        yield dict(turn, itemsView="full", items=items)


def turns(server, thread_id, *, newest=False, wanted=None, legacy=False):
    if wanted is not None and not legacy:
        try:
            yield from _selected_turns(server, thread_id, wanted, newest)
            return
        except HistoryError as exc:
            if str(exc) != "request_rejected":
                raise
            # Earlier app servers only expose full turn pages.
    try:
        yield from _full_turns(server, thread_id, newest, 1 if wanted is not None else 10)
    except HistoryError as exc:
        if str(exc) != "history_page_too_large":
            raise
        server.restart()
        # Backfill skips previously completed IDs on the new pass.
        if legacy:
            if wanted is not None:
                raise
            yield from _full_turns(server, thread_id, newest, 1)
        else:
            yield from _selected_turns(server, thread_id, wanted, newest)


def _full_turns(server, thread_id, newest, limit):
    params = dict(threadId=thread_id, limit=limit, itemsView="full",
                  sortDirection="desc" if newest else "asc")
    for turn in _pages(server, "thread/turns/list", params):
        if turn.get("itemsView", "full") != "full" or not isinstance(turn.get("items"), list):
            raise HistoryError("incomplete_turn")
        if not _identifier(turn.get("id")):
            raise HistoryError("missing_turn_id")
        yield turn


def messages(turn):
    """Select text from user input and answers, ignoring reasoning and tool data."""
    for item in turn["items"]:
        kind = item.get("type")
        if kind == "userMessage":
            role = "user"
            text = "\n".join(part["text"] for part in item["content"] if part["type"] == "text")
        elif kind == "agentMessage" and item.get("phase") in (None, "final_answer", "partial_answer"):
            role = "assistant"
            text = item["text"]
        else:
            continue
        if not text.strip() or MARKER in text:
            continue
        if not _identifier(item.get("id")):
            raise HistoryError("missing_item_id")
        stamp = item.get("startedAtMs") if role == "user" else item.get("completedAtMs")
        fallback = turn.get("startedAt" if role == "user" else "completedAt")
        timestamp = stamp / 1000 if stamp else fallback
        yield dict(turn_id=turn["id"], item_id=item["id"], role=role, content=text,
                   timestamp=timestamp if timestamp and timestamp > 0 else None)


def publish(client, thread_id, project, entries, counts):
    for message in entries:
        counts["messages"] += 1
        counts[message["role"]] += 1
        if len(message["content"]) > 200_000:
            counts["oversize"] += 1
            continue
        if client is None:
            continue
        try:
            receipt = client.request("ingest", source="codex", thread_id=thread_id,
                                     project=project, **message)
        except ValueError:
            # A control-heavy string can exceed the wire limit after JSON escaping.
            counts["invalid_request"] += 1
        except ServiceError as exc:
            if str(exc) not in {"item_conflict", "stale_reference", "invalid_request", "thread_deleted"}:
                raise
            counts[str(exc)] += 1
        else:
            counts["inserted" if receipt["inserted"] else "existing"] += 1


def _signature(entries):
    # Compare only a consecutive prefix of a declared fork. Never collapse
    # identical statements in unrelated conversations or later in one thread.
    return hashlib.sha256(json.dumps(
        [(m["role"], m["content"]) for m in entries], ensure_ascii=False,
    ).encode()).digest()


def backfill(server, threads, client=None, *, acknowledged=None):
    """Parents first, so only a verified shared prefix is skipped in a fork."""
    counts = Counter(threads=len(threads), archived=sum(t["archived"] for t in threads.values()))
    parents = {t["fork"] for t in threads.values() if t["fork"]}
    prefixes = {}
    remaining = dict(threads)
    while remaining:
        ready = [tid for tid, t in remaining.items() if t["fork"] not in remaining]
        if not ready:
            counts["unresolved_forks"] += len(remaining)
            break
        for tid in ready:
            thread = remaining.pop(tid)
            parent = thread["fork"]
            if parent and parent not in prefixes:
                counts["unresolved_forks"] += 1
                continue
            prefix = prefixes.get(parent, [])
            signatures = []
            seen = set()
            try:
                for turn in turns(server, tid, legacy=thread.get("legacy", False)):
                    if turn["id"] in seen:
                        continue
                    seen.add(turn["id"])
                    if turn.get("status") != "completed":
                        counts["unfinished_turns"] += 1
                        continue
                    entries = list(messages(turn))
                    if not entries:
                        continue
                    counts["turns"] += 1
                    if prefix or tid in parents:
                        i = len(signatures)
                        signatures.append(_signature(entries))
                        if i < len(prefix) and prefix[i] == signatures[i]:
                            counts["inherited_turns"] += 1
                            continue
                        prefix = []
                    outcome = Counter()
                    publish(client, tid, thread["cwd"], entries, outcome)
                    counts.update(outcome)
                    if (acknowledged and client is not None
                            and outcome["messages"] == outcome["inserted"] + outcome["existing"]):
                        acknowledged(tid, turn["id"], thread["cwd"])
            except HistoryError as exc:
                if str(exc) not in {"request_rejected", "incomplete_turn", "invalid_cursor",
                                    "missing_turn_id", "missing_item_id"}:
                    raise
                counts["unreadable_threads"] += 1
            else:
                if tid in parents:
                    prefixes[tid] = signatures
    return dict(counts)
