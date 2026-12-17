from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import sys
import threading
from types import ModuleType

import pytest

from hermes_lcm import embedding_follow
from hermes_lcm.config import hermes_profile_home
from .test_packaging_install import _load_plugin_entrypoint_module


@pytest.mark.parametrize("existing", [None, "owner", "other"])
def test_registration_and_background_worker_use_loader_profile(tmp_path, monkeypatch, existing):
    launch, owner = tmp_path / "launch", tmp_path / "owner"
    bound = ContextVar("bound", default=None)
    original = {"value": "already resolved"}
    if existing is not None:
        bound.set((tmp_path / existing, original))

    def host_module(name, **members):
        module = ModuleType(name)
        module.__dict__.update(members)
        monkeypatch.setitem(sys.modules, name, module)

    @contextmanager
    def bind_profile_scope(home, *, hydrate_secrets):
        assert home == owner and not hydrate_secrets
        token = bound.set((home, {"value": "owner settings"}))
        try:
            yield
        finally:
            bound.reset(token)

    host_module("agent.runtime_scope", bind_profile_scope=bind_profile_scope)
    host_module("agent.secret_scope", serves_routed_profile=lambda: True,
                current_secret_scope=lambda: bound.get()[1] if bound.get() else None,
                current_secret_scope_home=lambda: bound.get()[0] if bound.get() else None)
    host_module("hermes_constants", get_hermes_home_override=lambda: owner,
                get_routing_process_hermes_home=lambda: launch, hermes_home_key=Path)
    host_module("hermes_cli.config", get_hermes_home=lambda: bound.get()[0] if bound.get() else launch)
    monkeypatch.setenv("HERMES_HOME", str(launch))

    plugin = _load_plugin_entrypoint_module("ledger_profile_registration")
    completed = threading.Event()
    observed = []

    def observe_worker(path, config, stop):
        observed.append(hermes_profile_home())
        stop.set()
        completed.set()
        return False

    monkeypatch.setattr(embedding_follow, "enroll", lambda path: None)
    monkeypatch.setattr(embedding_follow, "follow_once", observe_worker)

    def register(ctx):
        home, settings = bound.get()
        assert home == owner
        if existing == "owner":
            assert settings is original
        else:
            assert settings == {"value": "owner settings"}
        embedding_follow.start_following(owner / "lcm.db", None)

    before = bound.get()
    monkeypatch.setattr(plugin, "_register", register)
    plugin.register(object())
    assert bound.get() is before
    assert completed.wait(5)
    assert observed == [owner]
