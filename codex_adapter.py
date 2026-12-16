"""Opt-in local Codex history, turn reconciliation and prompt recall."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import sqlite3
import sys
import time
import uuid

from .codex_history import AppServer, HistoryError, _identifier, backfill, inventory, messages, publish, turns
from .local_client import LocalClient, MAX_BYTES, ServiceError, pending_db
from .shared_context import recall_context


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
        yield db


def hook(client, projects, event):
    cwd, thread, turn = (event.get(k) for k in ("cwd", "session_id", "turn_id"))
    if (not isinstance(cwd, str) or not os.path.isabs(cwd) or projects and cwd not in projects
            or event.get("agent_id") or not _identifier(thread) or not _identifier(turn)):
        return {}
    # Reject invalid IDs before they can poison an includedThreadIds batch.
    if str(uuid.UUID(thread)) != thread:
        return {}
    if event.get("hook_event_name") == "Stop":
        with queue(client) as db:
            db.execute("INSERT OR IGNORE INTO pending(thread,turn,project_key) VALUES (?,?,?)",
                       (thread, turn, _project_key(cwd)))
    elif event.get("hook_event_name") == "UserPromptSubmit":
        context = recall_context(client, projects, event.get("prompt"), codex_thread=thread)
        if context:
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}}
    return {}


def _reconcile(db, server, client, projects, batch, counts):
    threads = inventory(server, projects, thread_ids=set(batch))
    for tid, thread in threads.items():
        wanted = {turn for turn, key in batch[tid].items() if key == _project_key(thread["cwd"])}
        if not wanted:
            continue
        try:
            for turn in turns(server, tid, newest=True):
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


def render(client, projects, executable, *, agent):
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
    handler = {"type": "command", "command": command, "timeout": 5}
    return json.dumps({"hooks": {k: [{"hooks": [handler]}] for k in ("UserPromptSubmit", "Stop")}},
                      indent=2).encode() + b"\n"


def run(args):
    projects = {str(Path(p).expanduser().absolute()) for p in args.project or ()}
    client = LocalClient(args.home, args.profile, timeout=1.5 if args.command == "hook" else 15)
    if args.command == "hook":
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
        return hook(client, projects, json.loads(data)) if len(data) <= MAX_BYTES else {}
    if args.command in {"hooks", "watch-agent"}:
        sys.stdout.buffer.write(render(client, projects, args.codex, agent=args.command == "watch-agent"))
        return
    if args.command == "drain":
        return drain(client, projects, args.codex, retry=True)
    if args.command == "watch":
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
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--project", action="append", help="exact thread working directory, repeatable")
    scope.add_argument("--all-projects", action="store_true")
    parser.add_argument("--apply", action="store_true", help="write the historical backfill")
    parser.add_argument("--scan-legacy", action="store_true", help="allow Codex metadata discovery and repair")
    args = parser.parse_args()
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
