"""No release network, production service, signing identity or user LaunchAgents."""
from pathlib import Path
import json
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

from hermes_lcm import mac_update as u


@pytest.mark.parametrize("bad", ["1.0", "01.2.3", "2.0.0-rc.1", "2.0.0\n", "../2.0.0", "v2.0.0", None])
def test_version_rejects_nonstable_names(bad):
    with pytest.raises(u.Refused):
        u.version(bad)


def test_latest_requires_published_stable_release(monkeypatch):
    metadata = dict(tag_name="v2.10.0", draft=False, prerelease=False)
    monkeypatch.setattr(u, "run", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(metadata)))
    assert u.version(u.latest()) > u.version("2.9.9")
    for field in ("draft", "prerelease"):
        metadata[field] = True
        with pytest.raises(u.Refused):
            u.latest()
        metadata[field] = False


def test_signed_tag_bound_to_specific_name_and_key(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    (repo / ".git").mkdir(parents=True)
    key = tmp_path / "ephemeral"
    u.run("/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key)

    def git(*args):
        return u.run(u.GIT, "-c", "user.name=Test", "-c", "user.email=example@example.invalid",
                     "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", *args, cwd=repo).stdout

    git("init", "--quiet")
    git("commit", "--allow-empty", "-m", "fixture")
    git("tag", "-s", "v2.1.0", "-m", "signed")
    with pytest.raises(u.Refused, match="signature"):
        u.verify_tag(repo, "v2.1.0", tmp_path)
    monkeypatch.setattr(u, "KEY", " ".join(key.with_suffix(".pub").read_text().split()[:2]))
    assert u.verify_tag(repo, "v2.1.0", tmp_path) == git("rev-parse", "HEAD").decode().strip()
    git("update-ref", "refs/tags/v9.0.0", "refs/tags/v2.1.0")
    with pytest.raises(u.Refused, match="signature"):
        u.verify_tag(repo, "v9.0.0", tmp_path)
    git("tag", "-a", "v2.1.1", "-m", "unsigned")
    with pytest.raises(u.Refused, match="signature"):
        u.verify_tag(repo, "v2.1.1", tmp_path)


def package_at(root, version):
    package = root / "mnemonikon"
    package.mkdir(parents=True)
    (package / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
    (package / "mac_update.py").write_text("# simulated runner")
    shutil.copy(Path(u.__file__).with_name("update-contract.json"), package)
    app = root / "Mnemonikon.app/Contents"
    app.mkdir(parents=True)
    (app / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "local.mnemonikon.mac", "CFBundleShortVersionString": version}))
    return package


@pytest.mark.parametrize("change", ["archive_migration", "dependency_changes", "configuration_changes"])
def test_manual_migrations_never_auto_install(tmp_path, change):
    package = package_at(tmp_path, "2.1.0")
    u.compatible(package, "2.0.0", "2.1.0")
    contract = package / "update-contract.json"
    u.write(contract, dict(u.read(contract), **{change: True}))
    with pytest.raises(u.Refused):
        u.compatible(package, "2.0.0", "2.1.0")


@pytest.fixture
def instance(tmp_path, monkeypatch):
    inst = u.Installation(tmp_path, "synthetic", True)
    inst.root.mkdir(parents=True)
    package_at(inst.runtime, "2.0.0")
    inst.app.parent.mkdir()
    (inst.runtime / "Mnemonikon.app").rename(inst.app)
    (inst.runtime / "revision").write_text("before")
    package_at(inst.work, "2.1.0")
    u.write(inst.config, dict(profile=inst.profile, app=True, hashes=inst.fingerprints()))
    inst.publish("ready")
    monkeypatch.setattr(inst, "validate", lambda: None)
    monkeypatch.setattr(inst, "health", lambda baseline=None: {"archive_id": "realistic"})
    monkeypatch.setattr(u, "latest", lambda: "2.1.0")
    return inst


def test_daily_check_busy_and_modified_install(instance, monkeypatch):
    inst = instance
    monkeypatch.setattr(inst, "quiet", lambda immediate: False)
    inst.update("run")
    assert u.read(inst.status)["state"] == "waiting"
    inst.publish("current", "2.0.0", int(time.time()))
    inst.update("run")
    assert u.read(inst.status)["latest"] == "2.0.0"
    (inst.root / "check").touch()
    inst.update("run")
    assert u.read(inst.status)["state"] == "waiting"
    (inst.package / "custom.py").touch()
    with pytest.raises(u.Refused, match="modified"):
        inst.install("2.1.0", "after", 10)
    assert not inst.journal.exists()


def test_runtime_conflicts_and_symlinks(instance, tmp_path):
    with pytest.raises(u.Refused):
        u.compatible(instance.package, "2.1.0", "2.0.0")
    (instance.package / "escape").symlink_to(tmp_path)
    with pytest.raises(u.Refused, match="modified"):
        instance.fingerprints()


def test_queue_variants_gate_installation(instance, monkeypatch):
    monkeypatch.setattr(u, "idle", lambda: True)
    monkeypatch.setattr(u, "running", lambda name: True)
    monkeypatch.setattr(u, "request", lambda *args: {"pending_messages": 0})
    pending = instance.home / "pending"
    pending.mkdir()
    db = sqlite3.connect(pending / "synthetic.desktop-a.sqlite")
    db.execute("CREATE TABLE desktop_work(key INTEGER)")
    assert instance.quiet(False)
    db.execute("INSERT INTO desktop_work VALUES (42)")
    db.commit()
    assert not instance.quiet(True)
    db.close()


@pytest.mark.parametrize("failure", ["none", "first_swap", "health", "interrupted"])
def test_service_order_and_recovery_of_both_components(instance, monkeypatch, failure):
    inst = instance
    events = []
    monkeypatch.setattr(u, "unload", lambda name: events.append(("stop", name)))
    monkeypatch.setattr(u, "load", lambda name, path: events.append(("start", name)))
    monkeypatch.setattr(u, "running", lambda name: True)
    monkeypatch.setattr(u, "run", lambda *args: None)
    monkeypatch.setattr(u.time, "sleep", lambda _: None)
    original = u.swap

    def swap(path, candidate):
        if failure == "first_swap" and path == inst.app:
            raise OSError("second swap refused")
        if sys.platform == "darwin":
            return original(path, candidate)
        temp = inst.root / "move"
        path.rename(temp)
        candidate.rename(path)
        temp.rename(candidate)

    monkeypatch.setattr(u, "swap", swap)
    if failure == "health":
        def check(predicate, seconds):
            if u.package_version(inst.package) == "2.1.0":
                raise u.Refused("health")
            assert predicate()
        monkeypatch.setattr(u, "wait_for", check)
    if failure == "interrupted":
        u.write(inst.journal, dict(target="2.1.0", checked=1, health={}, config=u.read(inst.config),
                                   inodes=[p.stat().st_ino for p in inst.targets], previous="before"))
        swap(inst.package, inst.work / "mnemonikon")
        inst.update("run")
    elif failure == "none":
        inst.install("2.1.0", "after", 1)
    else:
        with pytest.raises((OSError, u.Refused)):
            inst.install("2.1.0", "after", 1)
    assert events[:2] == [("stop", inst.watcher), ("stop", inst.service)]
    assert events[-2:] == [("start", inst.service), ("start", inst.watcher)]
    assert not inst.journal.exists()
    assert u.read(inst.config)["hashes"] == inst.fingerprints()
    ok = failure == "none"
    assert u.package_version(inst.package) == u.app_version(inst.app) == ("2.1.0" if ok else "2.0.0")
    assert (inst.runtime / "revision").read_text().strip() == ("after" if ok else "before")
    assert u.read(inst.status)["state"] == ("installed" if ok else "rollback")


def test_deferred_install_is_rechecked_before_service_stop(instance, monkeypatch):
    states = iter((True, False))
    monkeypatch.setattr(instance, "quiet", lambda immediate: next(states))

    def download(work, target):
        package_at(work, target)
        return "123"

    monkeypatch.setattr(u, "download", download)
    monkeypatch.setattr(u, "prepare", lambda *args: None)
    monkeypatch.setattr(instance, "stop", lambda: pytest.fail("stopped when user returned"))
    instance.update("run")
    assert u.read(instance.status)["state"] == "waiting"
    assert not instance.work.exists()


def test_enrollment_launch_agent_and_duplicate_protection(instance, monkeypatch):
    instance.config.unlink()
    instance.agents.mkdir(parents=True)
    monkeypatch.setattr(u, "running", lambda name: True)
    instance.enroll()
    job = plistlib.loads(instance.plist(u.LABEL).read_bytes())
    assert job["RunAtLoad"] and job["StartInterval"] == 900
    assert job["ProgramArguments"] == [sys.executable, "-ISB", str(instance.root / "runner.py"), "run"]
    assert u.read(instance.config)["hashes"] == instance.fingerprints()
    with pytest.raises(u.Refused):
        instance.enroll()


def test_idle_requires_five_minutes_and_an_actual_sample(monkeypatch):
    for seconds, wanted in ((None, False), (299, False), (300, True)):
        payload = b"" if seconds is None else f'"HIDIdleTime" = {seconds * 10**9}'.encode()
        monkeypatch.setattr(u, "run", lambda *args: subprocess.CompletedProcess(args, 0, payload))
        assert u.idle() == wanted


def test_no_release_downgrade(instance, monkeypatch):
    monkeypatch.setattr(u, "latest", lambda: "1.9.9")
    monkeypatch.setattr(u, "download", lambda *a: pytest.fail("downgrade"))
    instance.update("install-now")
    assert u.read(instance.status)["state"] == "current"


def test_invalid_search_rejects_an_otherwise_healthy_service(tmp_path, monkeypatch):
    inst = u.Installation(tmp_path, "synthetic", False)
    status = dict(profile="synthetic", archive_id="id", messages=11, fts_rows=11)
    monkeypatch.setattr(u, "request", lambda *a, **k: status)
    with pytest.raises(u.Refused, match="health"):
        inst.health()
