"""Opt-in local Codex history, turn reconciliation and prompt recall."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import sqlite3
import sys
import threading
import time
import uuid

from .codex_history import AppServer, HistoryError, _identifier, backfill, inventory, messages, publish, turns
from .local_client import (
    MAX_BYTES, PROMPT_TIMEOUT_S, LocalClient, ServiceError, pending_db, timeout_seconds,
)
from .shared_context import MARKER, _context, _quote, recall_context


def _project_key(cwd):
    return hashlib.sha256(cwd.encode()).hexdigest()


@contextmanager
def queue(client):
    with pending_db(client, "codex") as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS pending (
                thread TEXT, turn TEXT, project_key TEXT, attempts INTEGER DEFAULT 0,
                due INTEGER DEFAULT 0, PRIMARY KEY(thread, turn)
            )
        """)
        db.execute("""CREATE TABLE IF NOT EXISTS recall_refs (
            thread TEXT PRIMARY KEY, project_key TEXT, updated INTEGER, citations TEXT)""")
        yield db


def _remember(client, thread, cwd, context):
    # No prompts, message bodies or paths in the retry queue.
    citations = []
    for line in context.split("\n")[2:-1]:
        part = json.loads(line)
        citations.append([part["ref"], part["offset"], len(part["text"]),
                          hashlib.sha256(line.encode()).hexdigest()])
    now = int(time.time())
    with queue(client) as db:
        db.execute("DELETE FROM recall_refs WHERE updated<=? OR thread=?", (now - 86400, thread))
        if citations:
            db.execute("INSERT INTO recall_refs VALUES(?,?,?,?)",
                       (thread, _project_key(cwd), now, json.dumps(citations)))


def _restore(client, projects, thread, cwd):
    now = int(time.time())
    with queue(client) as db:
        row = db.execute("""SELECT citations FROM recall_refs
            WHERE thread=? AND project_key=? AND updated>? AND updated<=?""",
            (thread, _project_key(cwd), now - 86400, now)).fetchone()
    if not row:
        return ""
    excerpts = []
    for ref, offset, length, digest in json.loads(row[0])[:3]:
        try:
            part = client.request("fetch", ref=ref, offset=offset, limit=length)
        except ServiceError:
            continue
        origin = part["origin"]
        if origin["source"] == "codex":
            if (not origin.get("thread_id") or origin["thread_id"] == thread
                    or projects and origin.get("project") not in projects):
                continue
        elif origin["source"] != "hermes":
            continue
        quote = _quote(part)
        if (len(quote) <= 740 and MARKER not in part["content"]
                and hashlib.sha256(quote.encode()).hexdigest() == digest):
            excerpts.append(quote)
    return _context(excerpts)


def hook(client, projects, event):
    cwd, thread, turn = (event.get(k) for k in ("cwd", "session_id", "turn_id"))
    if (not isinstance(cwd, str) or not os.path.isabs(cwd) or projects and cwd not in projects
            or event.get("agent_id") or not _identifier(thread)):
        return {}
    # Reject invalid IDs before they can poison an includedThreadIds batch.
    if str(uuid.UUID(thread)) != thread:
        return {}
    if event.get("hook_event_name") == "SessionStart":
        if event.get("source") == "compact":
            context = _restore(client, projects, thread, cwd)
            if context:
                return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}
        return {}
    if not _identifier(turn):
        return {}
    if event.get("hook_event_name") == "Stop":
        with queue(client) as db:
            db.execute("INSERT OR IGNORE INTO pending(thread,turn,project_key) VALUES (?,?,?)",
                       (thread, turn, _project_key(cwd)))
    elif event.get("hook_event_name") == "UserPromptSubmit":
        _remember(client, thread, cwd, "")
        context = recall_context(client, projects, event.get("prompt"), codex_thread=thread)
        if context:
            _remember(client, thread, cwd, context)
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}}
    return {}


def _reconcile(db, server, client, projects, batch, counts):
    threads = inventory(server, projects, thread_ids=set(batch))
    for tid, thread in threads.items():
        wanted = {turn for turn, key in batch[tid].items() if key == _project_key(thread["cwd"])}
        if not wanted:
            continue
        try:
            for turn in turns(server, tid, newest=True, wanted=wanted, legacy=thread["legacy"]):
                key = turn["id"]
                if key not in wanted:
                    continue
                wanted.remove(key)
                if turn.get("status") == "completed":
                    outcome = Counter()
                    publish(client, tid, thread["cwd"], list(messages(turn)), outcome)
                    counts.update(outcome)
                    if outcome["messages"] == outcome["inserted"] + outcome["existing"] + outcome["thread_deleted"]:
                        db.execute("DELETE FROM pending WHERE thread=? AND turn=?", (tid, key))
                        counts["acknowledged"] += 1
                if not wanted:
                    break
        except HistoryError as exc:
            if str(exc) != "request_rejected":
                raise
            counts["unreadable_threads"] += 1


def drain(client, projects, executable, *, retry=False):
    """Retry a bounded batch. No SQLite transaction spans a remote call."""
    counts = Counter()
    with queue(client) as db:
        now = int(time.time())
        rows = db.execute("""
            SELECT thread,turn,project_key,attempts FROM pending
            WHERE ? OR (due<=? AND attempts<12) ORDER BY due,rowid LIMIT 50
        """, (retry, now)).fetchall()
        if rows:
            client.request("status")
            batch = defaultdict(dict)
            for tid, turn, key, attempts in rows:
                batch[tid][turn] = key
                db.execute("""
                    UPDATE pending SET attempts=attempts+1,due=? WHERE thread=? AND turn=?
                """, (now + min(300, 5 * 2 ** min(attempts, 6)), tid, turn))
            with AppServer(executable) as server:
                _reconcile(db, server, client, projects, batch, counts)
        counts["pending"], counts["paused"] = db.execute(
            "SELECT count(*),count(*) FILTER(WHERE attempts>=12) FROM pending"
        ).fetchone()
    return dict(counts)


def audit(client, projects, executable, previous, now):
    """Repair missed Stop events, including paused work, without blocking live delivery."""
    from .reconciliation import Receipts, checkpoint

    receipts = Receipts(client, "codex", all_projects=not projects)
    with queue(client) as db, AppServer(executable) as server:
        threads = inventory(server, projects)
        pending = {r[0] for r in db.execute("SELECT DISTINCT thread FROM pending")}
        db.executemany("DELETE FROM pending WHERE thread=?", [(tid,) for tid in pending & receipts.retired])
        current = {}
        selected = {}
        for tid, thread in threads.items():
            if tid in receipts.retired:
                continue
            keys = receipts.threads.get(tid, {})
            signature = (thread["updated"], thread["archived"], thread["cwd"], thread["fork"],
                         hashlib.sha256(repr(sorted(keys.items())).encode()).digest())
            old = previous.get(tid)
            if (not old or old[0] != signature or tid in pending or not thread["updated"]
                    or not 0 <= now - old[1] < 86400):
                selected[tid] = thread
                current[tid] = (signature, now)
            else:
                current[tid] = old
        # A fork must prove its inherited prefix against the actual parent.
        # Missing or retired parents stay unresolved, even if a child is active.
        for tid in list(selected):
            parent = threads[tid]["fork"]
            while parent in current and parent not in selected:
                selected[parent] = threads[parent]
                parent = threads[parent]["fork"]

        def acknowledge(tid, turn, cwd):
            if tid in pending:
                db.execute("DELETE FROM pending WHERE thread=? AND turn=? AND project_key=?",
                           (tid, turn, _project_key(cwd)))

        counts = backfill(server, selected, receipts, acknowledged=acknowledge)
        if receipts.original_projects:
            counts["original_projects"] = receipts.original_projects
        counts["inventory"] = len(threads)
        counts["retired"] = len(threads.keys() & receipts.retired)
        counts["paused"] = db.execute("SELECT count(*) FROM pending WHERE attempts>=12").fetchone()[0]
        if not any(counts.get(k) for k in ("unreadable_threads", "unresolved_forks", "oversize",
                                         "invalid_request", "item_conflict", "stale_reference")):
            checkpoint(db)
            previous.clear()
            previous.update(current)
        return counts


def _audit_loop(client, projects, executable, interval):
    previous = {}
    while True:
        try:
            result = audit(client, projects, executable, previous, time.monotonic())
            delay = interval
        except Exception as exc:
            # Do not log prompts, identifiers, exception messages or response bodies.
            result = {"deferred": type(exc).__name__}
            delay = min(interval, 60)
        print(json.dumps({"history_check": result, "at": int(time.time())}), flush=True)
        time.sleep(delay)


def render(client, projects, executable, *, agent, interval=0, prompt_timeout=None):
    package = Path(__file__).resolve().parent
    if package.name != "mnemonikon":
        raise ServiceError("checkout_must_be_named_mnemonikon")
    args = [sys.executable, "-BS", "-m", "mnemonikon.codex_adapter",
            "watch" if agent else "hook", "--home", str(client.home), "--profile", client.path.stem]
    if projects:
        for project in sorted(projects):
            args.extend(["--project", project])
    else:
        args.append("--all-projects")
    if agent:
        if interval:
            args += ["--reconcile-every", str(interval)]
        binary = shutil.which(executable)
        if not binary:
            raise ServiceError("codex_not_found")
        env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
        if os.environ.get("CODEX_HOME"):
            env["CODEX_HOME"] = str(Path(os.environ["CODEX_HOME"]).absolute())
        return plistlib.dumps({
            "Label": f"local.mnemonikon.codex.{client.path.stem}",
            "ProgramArguments": args + ["--codex", str(Path(binary).absolute())],
            "WorkingDirectory": str(package.parent), "EnvironmentVariables": env,
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 15,
        })
    command = f"cd {shlex.quote(str(package.parent))} && exec {shlex.join(args)}"
    stop = {"type": "command", "command": command, "timeout": 5}
    submit = dict(stop)
    if prompt_timeout is not None:
        submit["command"] += " " + shlex.join(["--prompt-timeout", str(prompt_timeout)])
    # Leave room for interpreter startup and writing the response.
    seconds = PROMPT_TIMEOUT_S if prompt_timeout is None else prompt_timeout
    submit["timeout"] = max(5, math.ceil(seconds) + 1)
    hooks = {
        "UserPromptSubmit": [{"hooks": [dict(submit, statusMessage="Mnemonikon · Recall memories")]}],
        "SessionStart": [{"matcher": "^compact$", "hooks": [
            dict(submit, statusMessage="Mnemonikon · Restore after compaction")]}],
        "Stop": [{"hooks": [dict(stop, statusMessage="Mnemonikon · Queue completed turn")]}],
    }
    return json.dumps({"hooks": hooks}, indent=2).encode() + b"\n"


def run(args):
    projects = {str(Path(p).expanduser().absolute()) for p in args.project or ()}
    prompt_timeout = args.prompt_timeout
    if args.command == "hook":
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return {}
        event = json.loads(data)
        timeout = prompt_timeout or PROMPT_TIMEOUT_S
        return hook(LocalClient(args.home, args.profile, timeout=timeout), projects, event)
    client = LocalClient(args.home, args.profile)
    if args.command in {"hooks", "watch-agent"}:
        sys.stdout.buffer.write(render(client, projects, args.codex, agent=args.command == "watch-agent",
                                       interval=getattr(args, "reconcile_every", 0), prompt_timeout=prompt_timeout))
        return
    if args.command == "drain":
        return drain(client, projects, args.codex, retry=True)
    if args.command == "watch":
        if args.reconcile_every:
            threading.Thread(target=_audit_loop, daemon=True, name="mnemonikon-codex-check",
                             args=(client, projects, args.codex, args.reconcile_every)).start()
        previous = None
        while True:
            try:
                status = drain(client, projects, args.codex)
            except (OSError, ServiceError, HistoryError, sqlite3.Error):
                status = {"error": "reconciliation_deferred"}
            if status != previous:
                print(json.dumps(status), flush=True)
                previous = status
            time.sleep(5)
    if args.apply:
        client.request("status")
    with AppServer(args.codex) as server:
        threads = inventory(server, projects, scan_legacy=args.scan_legacy)
        if args.command == "inventory":
            archived = sum(t["archived"] for t in threads.values())
            return dict(active=len(threads) - archived, archived=archived,
                        projects=len({t["cwd"] for t in threads.values()}))
        return dict(backfill(server, threads, client if args.apply else None), applied=args.apply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["inventory", "backfill", "hook", "hooks", "drain", "watch", "watch-agent"])
    parser.add_argument("--home", default="~/.mnemonikon")
    parser.add_argument("--profile", default="default")
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--prompt-timeout", type=timeout_seconds, metavar="SECONDS",
                        help=f"automatic recall socket timeout for hook/hooks (default {PROMPT_TIMEOUT_S:g}s)")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--project", action="append", help="exact thread working directory, repeatable")
    scope.add_argument("--all-projects", action="store_true")
    parser.add_argument("--apply", action="store_true", help="write the historical backfill")
    parser.add_argument("--scan-legacy", action="store_true", help="allow Codex metadata discovery and repair")
    parser.add_argument("--reconcile-every", type=int, default=0, metavar="SECONDS",
                        help="watch: check all eligible active and archived threads periodically")
    args = parser.parse_args()
    if args.prompt_timeout is not None and args.command not in ("hook", "hooks"):
        parser.error("--prompt-timeout requires hook or hooks")
    if args.reconcile_every and (args.command not in ("watch", "watch-agent") or args.reconcile_every < 60):
        parser.error("--reconcile-every requires watch or watch-agent and at least 60 seconds")
    if args.apply and args.command != "backfill":
        parser.error("--apply requires backfill")
    if args.scan_legacy and args.command not in {"inventory", "backfill"}:
        parser.error("--scan-legacy requires inventory or backfill")
    os.umask(0o077)
    try:
        result = run(args)
    except Exception as exc:
        if args.command != "hook":
            code = str(exc) if isinstance(exc, (HistoryError, ServiceError)) else type(exc).__name__
            parser.exit(1, json.dumps({"error": code}) + "\n")
        result = {}
    if result is not None:
        print(json.dumps(result))
        if any(result.get(key) for key in ("unresolved_forks", "unreadable_threads", "invalid_request",
                                           "item_conflict", "stale_reference", "oversize", "paused")):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
