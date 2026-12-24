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
                engine.on_session_end(agent.session_id, result)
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


if __name__ == "__main__":
    main()
