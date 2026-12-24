"""Offline release check using the real Hermes 1.1 plugin loader and context engine."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def main():
    # Keep Hermes in its existing interpreter without running dependency setup.
    with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
        "HOME": work,
        "HERMES_HOME": str(Path(work) / "profile"),
        "MNEMONIKON_HOME": str(Path(work) / "mmk"),
        "LCM_DATABASE_PATH": str(Path(work) / "archive.db"),
        "LCM_FRESH_TAIL_COUNT": "2",
        "LCM_LEAF_CHUNK_TOKENS": "1000",
        "PATH": os.environ["PATH"],
    }, clear=True), patch("hermes_cli.venv_sync.prepare_launch", return_value=None):
        from hermes_cli.plugin_dev import _doctor_runtime
        from hermes_cli.plugins_manifest import running_hermes_version
        from agent.agent_init import _inject_context_engine_tools, _select_context_engine
        from agent.context_engine import ContextEngine
        from agent.context_engine.host import observe_turn

        version = running_hermes_version()
        assert version.startswith("1.1."), version
        with _doctor_runtime(ROOT) as runtime:
            manager = runtime.manager
            assert isinstance(manager._context_engine, ContextEngine)
            assert set(runtime.registered_hooks) == set(runtime.manifest.provides_hooks)
            with patch("hermes_cli.plugins._ensure_plugins_discovered", return_value=manager):
                engine = _select_context_engine({"context": {"engine": "lcm"}})
            assert engine is not manager._context_engine and engine.name == "lcm"
            try:
                engine.update_model(model="offline-smoke", context_length=32768, provider="custom")
                agent = SimpleNamespace(context_compressor=engine, session_id="smoke-one", model="offline-smoke",
                                        platform="cli", tools=[], enabled_toolsets=None, valid_tool_names=set())
                _inject_context_engine_tools(agent)
                assert engine.bound_session_id == agent.session_id
                assert agent.valid_tool_names == set(runtime.manifest.provides_tools)
                assert len(agent.tools) == len(agent.valid_tool_names) == 15
                for name in ("lcm_status", "lcm_doctor"):
                    report = json.loads(engine.handle_tool_call(name, {}))
                    assert "error" not in report, report
                history = [{"role": "user" if i % 2 == 0 else "assistant",
                            "content": f"probe{i} " + "synthetic example " * 70} for i in range(24)]
                usage = {"prompt_tokens": 25000, "completion_tokens": 100, "total_tokens": 25100}
                engine.update_from_response(usage)
                assert engine.should_compress_info(usage["prompt_tokens"])[0]
                observe_turn(engine, history, usage, turn_id="offline-turn")
                manager.invoke_hook("post_llm_call", session_id=agent.session_id,
                                    conversation_history=history, platform=agent.platform)

                def grep():
                    return json.loads(engine.handle_tool_call("lcm_grep", {"query": "probe0"}))["results"]

                hits = grep()
                assert len(hits) == 1 and "probe0" in str(hits), hits
                module = engine.__class__.__module__.rsplit(".", 1)[0]
                with patch(module + ".escalation._call_llm_for_summary", return_value="Synthetic summary.") as llm:
                    result = engine.compress(history, current_tokens=25000, force=True)
                    assert llm.called and 0 < len(result) < len(history), (llm.call_count, len(result))
                assert result[-1]["content"] == history[-1]["content"]
                assert "probe0" in str(grep())
                # Hermes flushes the original transcript before publishing the replacement.
                engine.on_session_end(agent.session_id, history)
                assert engine._store.get_session_count(agent.session_id) == len(history)
                engine.on_session_start("smoke-two", platform="cli")
                assert grep() == []
                with closing(sqlite3.connect(engine._store.db_path)) as db:
                    count = db.execute("SELECT COUNT(*) FROM messages WHERE session_id='smoke-one'").fetchone()[0]
                    assert count == len(history), count
                print(f"Hermes {version}: registration, clone, tools, ingest, compaction, recall and isolation passed")
            finally:
                engine.shutdown()

        # Exercise the actual 1.1 PluginContext settings lookup without authorizing a desktop turn.
        sharing = {"share_desktop": True, "full_profile": True, "profile": "smoke", "home": work}
        config = {"plugins": {"entries": {"mnemonikon": {"settings": {"mnemonikon": sharing}}}}}
        with patch("hermes_cli.plugins.load_config_readonly", return_value=config), _doctor_runtime(ROOT) as runtime:
            shared = runtime.manager._context_engine.clone_for_agent()
            try:
                names = {tool["name"] for tool in shared.get_tool_schemas()}
                assert names == set(runtime.manifest.provides_tools) | {"mnemonikon_search", "mnemonikon_fetch"}
                denied = shared.handle_tool_call("mnemonikon_search", {"query": "probe0"})
                assert json.loads(denied) == {"error": "shared_history_unavailable"}
                print("Shared profile: 17 schemas, unbound access denied")
            finally:
                shared.shutdown()


def check_host_compaction(*, in_place, manual, rollback=False):
    """Drive Hermes' real persistence, session-end flush and history replacement."""
    from copy import deepcopy
    with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
        "HOME": work, "HERMES_HOME": str(Path(work) / "profile"),
        "MNEMONIKON_HOME": str(Path(work) / "mmk"),
        "LCM_DATABASE_PATH": str(Path(work) / "archive.db"),
        "LCM_FRESH_TAIL_COUNT": "2", "LCM_LEAF_CHUNK_TOKENS": "1000",
        "PATH": os.environ["PATH"],
    }, clear=True), patch("hermes_cli.venv_sync.prepare_launch", return_value=None):
        from hermes_cli.plugin_dev import _doctor_runtime
        from agent.context_engine import message_snapshot, row_snapshot
        from agent.context_engine.host import observe_turn
        from agent.conversation_compression import finalize_context_engine_compression_notification
        from hermes_sdk.context import ContextEngine, OwnerRole
        from persistence_assembly import open_persistence, profile_scope
        from persistence.conversation.sessions import NewSession
        from persistence.conversation.messages import NewMessage

        config = {"context": {"engine": "lcm"}, "compression": {"in_place": in_place},
                  "model": {"context_length": 204800}}
        sid = "synthetic-compaction"
        with (
            _doctor_runtime(ROOT) as runtime,
            closing(open_persistence(profile_scope(home=Path(work)))) as store,
            patch("hermes_cli.config.load_config", return_value=config),
            patch("hermes_cli.config.load_config_readonly", return_value=config),
            patch("plugins.context_engine.load_context_engine", return_value=runtime.manager._context_engine),
            patch("agent.model_metadata.get_model_context_length", return_value=204800),
            patch("agent.context_compressor.get_model_context_length", return_value=204800),
        ):
            from run_agent import AIAgent
            agent = AIAgent(api_key="offline", base_url="https://example.invalid/v1", model="test/model",
                            quiet_mode=True, skip_context_files=True, skip_memory=True, platform="cli",
                            session_id=sid, persistence=store)
            engine = agent.context_compressor
            try:
                assert isinstance(engine, ContextEngine)
                assert engine._owner().role == OwnerRole.PRIMARY
                with patch.object(agent, "_memory_write_origin", "background_review"):
                    assert not engine._host_primary(sid)
                store.sessions.create(NewSession(session_id=sid, source="cli"))
                rows = [dict(role="assistant" if i % 2 else "user", message_uid=f"uid{i}",
                             content=f"probe{i:02d} " + "synthetic example " * 70) for i in range(24)]
                assert store.messages.append_batch(sid, [NewMessage(**m) for m in rows]).inserted == len(rows)
                engine.update_from_response(dict(prompt_tokens=25000, completion_tokens=100, total_tokens=25100))
                for n in range(2, 25, 2):
                    runtime.manager.invoke_hook("post_llm_call", session_id=sid, turn_id=f"turn-{n}",
                                                platform="cli", conversation_history=deepcopy(rows[:n]))
                assert engine._store.get_session_count(sid) == 24
                # Hermes already freezes both message and usage rows on delivery.
                assert message_snapshot(rows)[0] == row_snapshot(rows[0])
                observe_turn(engine, rows, {"total_tokens": 25100}, interrupted=True)
                assert engine._host_status()["turn"] == "interrupted"
                module = engine.__class__.__module__.rsplit(".", 1)[0]
                with patch(module + ".escalation._call_llm_for_summary", return_value="Synthetic summary.") as llm:
                    shortened, _ = agent._compress_context(
                        deepcopy(rows), "sys", force=manual, approx_tokens=25000,
                        defer_context_engine_notification=rollback,
                    )
                assert llm.called and 0 < len(shortened) < len(rows)
                if rollback:
                    assert engine._host_status()["compaction"] == "pending"
                    finalize_context_engine_compression_notification(agent, committed=False)
                expected = "rolled_back" if rollback else "committed"
                assert engine._host_status()["compaction"] == expected
                marker = engine._store.read_metadata_json("compaction_replay_v1:" + engine.bound_session_id)
                assert bool(marker) is not rollback
                assert "probe" not in repr(marker) and "uid" not in repr(marker)
                assert (agent.session_id == sid) is in_place
                stored = engine._store.get_session_messages(sid)
                assert [m["content"] for m in stored] == [m["content"] for m in rows], len(stored)
                if in_place or rollback:
                    hits = json.loads(engine.handle_tool_call("lcm_grep", {"query": "probe17"}))["results"]
                    assert len(hits) == 1
                # The next question intentionally repeats a retained message.
                resumed = (rows if rollback else shortened) + [dict(rows[-2], message_uid="repeat")]
                engine.ingest(resumed)
                engine.ingest(resumed)
                expected_count = 25 if in_place or rollback else 1
                assert engine._store.get_session_count(engine.bound_session_id) == expected_count
                assert engine._store.get_session_count(sid) == (25 if in_place or rollback else 24)
                if not rollback:
                    reopened = runtime.manager._context_engine.clone_for_agent()
                    try:
                        reopened.on_session_start(agent.session_id, platform="cli")
                        reopened.ingest(resumed + [dict(role="assistant", content="final answer")])
                        assert reopened._store.get_session_count(agent.session_id) == expected_count + 1
                    finally:
                        reopened.shutdown()
                print(f"Hermes history replacement passed: in_place={in_place}, manual={manual}, {expected}")
            finally:
                engine.shutdown()


if __name__ == "__main__":
    import subprocess
    import sys

    if len(sys.argv) == 3:
        check_host_compaction(in_place=sys.argv[1] == "True", manual=sys.argv[2] != "False",
                              rollback=sys.argv[2] == "rollback")
    else:
        # Hermes caches profile-specific logging and temporary directories.
        for in_place in (True, False):
            for manual in (True, False, "rollback"):
                subprocess.run([sys.executable, "-P", __file__, str(in_place), str(manual)], check=True)
        main()
