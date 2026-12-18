"""Opt-in macOS release installer. Keep this file standalone for crash recovery."""
import argparse
from contextlib import closing
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib

REPO = "ben-wf/mnemonikon"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEdavwq1bqB8bOPGNzPw9hKF6lTiiVtpjRitaZQu7KBf"
LABEL = "local.mnemonikon.updater"
DOMAIN = f"gui/{os.getuid()}"
GIT = "/usr/bin/git"
CTL = "/bin/launchctl"


class Refused(Exception):
    pass


def require(ok, reason="incompatible"):
    if not ok:
        raise Refused(reason)


def version(value):
    require(isinstance(value, str) and re.fullmatch(r"(?:0|[1-9]\d{0,7})(?:\.(?:0|[1-9]\d{0,7})){2}", value, re.ASCII))
    return tuple(map(int, value.split(".")))


def package_version(package):
    return tomllib.loads((package / "pyproject.toml").read_text())["project"]["version"]


def read(path):
    return json.loads(path.read_bytes())


def write(path, data):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def run(*args, cwd=None, timeout=60, extra=None, check=True, data=None):
    env = dict(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME=str(Path.home()),
               LANG="en_US.UTF-8", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https")
    return subprocess.run(args, cwd=cwd, env={**env, **(extra or {})}, capture_output=True,
                          timeout=timeout, check=check, input=data)


def latest():
    raw = run("/usr/bin/curl", "-q", "--fail", "--silent", "--max-time", "25",
              "--max-filesize", "1048576", "--proto", "=https",
              f"https://api.github.com/repos/{REPO}/releases/latest").stdout
    release = json.loads(raw)
    require(release["draft"] is False and release["prerelease"] is False)
    tag = release["tag_name"]
    require(tag.startswith("v"))
    version(tag[1:])
    return tag[1:]


def verify_tag(repo, tag, work):
    # Verify the exact bytes and principal, including the *internal* tag name.
    version(tag.removeprefix("v"))
    raw = run(GIT, "cat-file", "tag", "refs/tags/" + tag, cwd=repo).stdout
    payload, marker, sig = raw.partition(b"-----BEGIN SSH SIGNATURE-----")
    require(marker and payload.endswith(b"\n"), "signature")
    lines = payload.split(b"\n", 3)
    require(lines[1:3] == [b"type commit", b"tag " + tag.encode()], "signature")
    require(re.fullmatch(rb"object [a-f0-9]{40}", lines[0]), "signature")
    signers, signature = work / "signers", work / "signature"
    signers.write_text("mnemonikon " + KEY + "\n")
    signature.write_bytes(marker + sig)
    result = run("/usr/bin/ssh-keygen", "-Y", "verify", "-f", signers,
                 "-I", "mnemonikon", "-n", "git", "-s", signature, data=payload, check=False)
    require(result.returncode == 0, "signature")
    return lines[0].split()[1].decode()


def download(work, target):
    repo = work / "mnemonikon"
    version(target)
    tag = "v" + target
    (repo / ".git").mkdir(parents=True)
    run(GIT, "init", "--quiet", repo)
    ref = "refs/tags/" + tag
    run(GIT, "-c", "fetch.fsckObjects=true", "fetch", "--no-tags", "--depth=1",
        f"https://github.com/{REPO}.git", ref + ":" + ref, cwd=repo, timeout=180)
    commit = verify_tag(repo, tag, work)
    run(GIT, "checkout", "--detach", commit, cwd=repo)
    shutil.rmtree(repo / ".git")
    require(not any(p.is_symlink() for p in repo.rglob("*")))
    return commit


def compatible(repo, installed, target):
    require(version(installed) <= version(target) and package_version(repo) == target)
    require((repo / "mac_update.py").is_file() and (repo / "update-contract.json").is_file())
    contract = read(repo / "update-contract.json")
    require(contract.get("protocol") == 1 and version(contract["minimum_version"]) <= version(installed))
    for flag in ("archive_migration", "dependency_changes", "configuration_changes"):
        require(contract.get(flag) is False)


def app_version(path):
    info = plistlib.loads((path / "Contents/Info.plist").read_bytes())
    require(info["CFBundleIdentifier"] == "local.mnemonikon.mac")
    return info["CFBundleShortVersionString"]


def prepare(work, app, target):
    repo = work / "mnemonikon"
    run(sys.executable, "-ISB", "-m", "compileall", "-q", "-j", "1", repo, timeout=90)
    for cache in repo.rglob("__pycache__"):
        shutil.rmtree(cache)
    run(sys.executable, "-ESB", "-m", "mnemonikon.memory_tools", "--help", cwd=work)
    run(sys.executable, "-ESB", "-m", "mnemonikon.codex_adapter", "--help", cwd=work)
    run(sys.executable, "-EsB", "-m", "mnemonikon.service", "--help", cwd=work)
    if app:
        for script in ("build.sh", "test.sh"):
            run("/bin/bash", repo / "macOS" / script, cwd=work,
                extra={"PYTHON": sys.executable}, timeout=600)
        bundle = work / "Mnemonikon.app"
        (repo / "macOS/build/Mnemonikon.app").rename(bundle)
        require(app_version(bundle) == target)
        run("/usr/bin/codesign", "--verify", "--strict", bundle)
        shutil.rmtree(repo / "macOS/build")


def swap(left, right):
    # macOS RENAME_SWAP keeps both paths present, including for running hooks.
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    if rename(bytes(left), bytes(right), 2):
        raise OSError(ctypes.get_errno(), "atomic swap failed")


def idle():
    data = run("/usr/sbin/ioreg", "-c", "IOHIDSystem", "-r", "-d", "1").stdout
    values = re.findall(rb'"HIDIdleTime"\s*=\s*(\d+)', data)
    return bool(values) and min(map(int, values)) >= 300 * 10**9


def tree_hash(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        require(not path.is_symlink(), "modified")
        if "__pycache__" in relative.parts or path.name == ".DS_Store" or path.is_dir():
            continue
        require(path.is_file(), "modified")
        digest.update(str(relative).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def request(path, method, **params):
    payload = dict(version=1, method=method, params=params)
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(20)
        conn.connect(str(path))
        conn.sendall(json.dumps(payload).encode() + b"\n")
        with conn.makefile("rb") as stream:
            reply = json.loads(stream.readline(1024 * 1024 + 1))
    require(reply.get("version") == 1 and "result" in reply, "health")
    return reply["result"]


def wait_for(predicate, seconds=60):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if predicate():
                return
        except (OSError, ValueError, Refused):
            pass
        time.sleep(1)
    raise Refused("health")


def loaded(label):
    return run(CTL, "print", DOMAIN + "/" + label, check=False).returncode == 0


def running(label):
    p = run(CTL, "print", DOMAIN + "/" + label, check=False)
    return p.returncode == 0 and b"state = running" in p.stdout


def unload(label):
    info = run(CTL, "print", DOMAIN + "/" + label, check=False)
    if info.returncode == 0:
        pid = re.search(rb"(?m)^\s*pid = (\d+)$", info.stdout)
        run(CTL, "bootout", DOMAIN + "/" + label, timeout=120)

        def stopped():
            if loaded(label):
                return False
            if pid:
                try:
                    os.kill(int(pid[1]), 0)
                    return False
                except ProcessLookupError:
                    pass
            return True

        wait_for(stopped, 120)


def load(label, path):
    if not loaded(label):
        run(CTL, "bootstrap", DOMAIN, path)
    wait_for(lambda: running(label))


class Installation:
    def __init__(self, base, profile, app):
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}", profile) and profile != "updater")
        self.base = base
        self.home = base / ".mnemonikon"
        self.runtime = self.home / "runtime"
        self.package = self.runtime / "mnemonikon"
        self.root = self.home / "updates"
        self.work = self.root / "stage"
        self.journal = self.root / "transaction.json"
        self.status = self.root / "status.json"
        self.config = self.root / "config.json"
        self.app = base / "Applications/Mnemonikon.app" if app else None
        self.profile = profile
        self.sock = self.home / "run" / (profile + ".sock")
        self.agents = base / "Library/LaunchAgents"
        self.service = "local.mnemonikon." + profile
        self.watcher = "local.mnemonikon.codex." + profile
        self.targets = [self.package] + ([self.app] if self.app else [])

    def plist(self, label):
        return self.agents / (label + ".plist")

    def validate(self):
        require(sys.version_info[:2] == (3, 14) and sys.platform == "darwin")
        require(self.home.stat().st_mode & 0o077 == 0 and self.home.stat().st_uid == os.getuid())
        require(self.root.resolve() == self.root and self.root.stat().st_mode & 0o077 == 0)
        require(not (self.package / ".git").exists() and not (self.package / ".git").is_symlink())
        for path in self.targets:
            require(path.resolve() == path and path.is_dir() and path.stat().st_uid == os.getuid())
            require(path.stat().st_dev == self.root.stat().st_dev)
            require(not (path.stat().st_mode & 0o022))
        if self.app:
            version(app_version(self.app))
        for label, module, action in [(self.service, "mnemonikon.service", "serve"),
                                     (self.watcher, "mnemonikon.codex_adapter", "watch")]:
            job = plistlib.loads(self.plist(label).read_bytes())
            args = job["ProgramArguments"]
            require(job["Label"] == label and job["WorkingDirectory"] == str(self.runtime))
            require(args[args.index("-m") + 1:args.index("-m") + 3] == [module, action])
            require(args[args.index("--profile") + 1] == self.profile)
            require(args[args.index("--home") + 1] == str(self.home))
            require(Path(args[0]).samefile(sys.executable))
        for path in self.agents.glob("local.mnemonikon.*.plist"):
            if path not in (self.plist(self.service), self.plist(self.watcher), self.plist(LABEL)):
                require(plistlib.loads(path.read_bytes()).get("WorkingDirectory") != str(self.runtime))

    def publish(self, state, latest_version=None, checked=None):
        data = dict(state=state, installed=package_version(self.package), latest=latest_version,
                    checked=checked, app=app_version(self.app) if self.app else None)
        write(self.status, data)

    def fingerprints(self):
        return [tree_hash(p) for p in self.targets]

    def enroll(self):
        self.validate()
        require(not self.journal.exists() and not self.config.exists() and not self.plist(LABEL).exists())
        require(running(self.service) and running(self.watcher))
        self.health()
        write(self.root / "runner.py", Path(__file__).read_bytes())
        write(self.config, dict(profile=self.profile, app=self.app is not None, hashes=self.fingerprints()))
        self.publish("ready")
        write(self.plist(LABEL), plistlib.dumps(dict(
            Label=LABEL, RunAtLoad=True, StartInterval=900, ProcessType="Background",
            ProgramArguments=[sys.executable, "-ISB", str(self.root / "runner.py"), "run"],
            WorkingDirectory=str(self.root), Umask=0o077, ExitTimeOut=180)))

    def health(self, baseline=None):
        s = request(self.sock, "status")
        require(s["profile"] == self.profile and s["archive_id"] and s["messages"] == s["fts_rows"], "health")
        if baseline:
            require(all(s.get(k) == v for k, v in baseline.items()), "health")
        require(s.get("embedding_backend") != "offline", "health")
        result = request(self.sock, "recall", query='"mnemonikon-update-probe-483792"', limit=1)
        require(isinstance(result.get("hits"), list), "health")
        return {k: s.get(k) for k in ("profile", "archive_id", "unified", "embeddings")}

    def quiet(self, immediate):
        if not immediate and not idle():
            return False
        if not running(self.service) or not running(self.watcher):
            return False
        if request(self.sock, "status").get("pending_messages", 0):
            return False
        for path in (self.home / "pending").glob(self.profile + ".*.sqlite"):
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in ("pending", "desktop_work"):
                    if table in tables and db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                        return False
        return True

    def stop(self):
        unload(self.watcher)
        unload(self.service)

    def start(self, baseline):
        load(self.service, self.plist(self.service))
        wait_for(lambda: self.health(baseline), 120)
        load(self.watcher, self.plist(self.watcher))
        time.sleep(3)
        require(running(self.watcher) and running(self.service), "health")
        self.health(baseline)

    def recover(self):
        tx = read(self.journal)
        self.stop()
        for path, inode in zip(self.targets, tx["inodes"], strict=True):
            if path.stat().st_ino != inode:
                old = self.work / path.name
                require(old.stat().st_ino == inode, "recovery")
                swap(old, path)
        rev = self.runtime / "revision"
        if tx["previous"] is None:
            rev.unlink(missing_ok=True)
        else:
            write(rev, tx["previous"].encode())
        write(self.config, tx["config"])
        self.start(tx["health"])
        self.journal.unlink()
        self.publish("rollback", tx["target"], tx["checked"])

    def install(self, target, commit, checked):
        conf = read(self.config)
        require(conf["hashes"] == self.fingerprints(), "modified")
        rev = self.runtime / "revision"
        baseline = self.health()
        require(not self.journal.exists(), "recovery")
        write(self.journal, dict(target=target, checked=checked, health=baseline, config=conf,
                                 inodes=[p.stat().st_ino for p in self.targets],
                                 previous=rev.read_text() if rev.exists() else None))
        try:
            self.stop()
            for path in self.targets:
                swap(path, self.work / path.name)
            write(rev, (commit + "\n").encode())
            self.start(baseline)
            require(package_version(self.package) == target, "health")
            if self.app:
                require(app_version(self.app) == target, "health")
                run("/usr/bin/codesign", "--verify", "--strict", self.app)
            write(self.config, dict(conf, hashes=self.fingerprints()))
            self.publish("installed", target, checked)
            self.journal.unlink()
        except BaseException:
            self.recover()
            raise
        # The recovery runner only changes after the transaction commits.
        write(self.root / "runner.py", (self.package / "mac_update.py").read_bytes())

    def update(self, mode):
        if self.journal.exists():
            self.recover()
            if self.work.exists():
                shutil.rmtree(self.work)
            return
        previous = read(self.status) if self.status.exists() else {}
        requested = self.root / "check"
        if mode == "run" and requested.exists():
            mode = "check"
        manual = mode != "run"
        requested.unlink(missing_ok=True)
        now = int(time.time())
        elapsed = now - (previous.get("checked") or 0)
        if not manual and 0 <= elapsed < 86400:
            if previous.get("state") == "waiting":
                if not self.quiet(False):
                    return
            elif previous.get("state") not in {"checking", "preparing"} or elapsed < 1800:
                return
        target = None
        try:
            self.validate()
            self.publish("checking", checked=now)
            target = latest()
            installed = package_version(self.package)
            if version(target) < version(installed) or (
                    target == installed and (not self.app or app_version(self.app) == target)):
                self.publish("current", target, now)
                return
            if self.app:
                require(version(app_version(self.app)) <= version(target))
            if mode == "check" or not self.quiet(mode == "install-now"):
                self.publish("waiting", target, now)
                return
            self.publish("preparing", target, now)
            if self.work.exists():
                shutil.rmtree(self.work)
            self.work.mkdir(mode=0o700)
            commit = download(self.work, target)
            compatible(self.work / "mnemonikon", installed, target)
            prepare(self.work, bool(self.app), target)
            if not self.quiet(mode == "install-now"):
                self.publish("waiting", target, now)
                return
            self.install(target, commit, now)
        except Exception as exc:
            if self.journal.exists():
                self.publish("recovery", target, now)
            elif not self.status.exists() or read(self.status).get("state") != "rollback":
                self.publish(str(exc) if isinstance(exc, Refused) else "error", target, now)
            raise
        finally:
            if not self.journal.exists() and self.work.exists():
                shutil.rmtree(self.work)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    enroll = cmds.add_parser("enable", help="Prepare the user LaunchAgent before bootstrap")
    enroll.add_argument("--profile", required=True)
    enroll.add_argument("--app", action="store_true", help="Also manage ~/Applications/Mnemonikon.app")
    for mode in ("run", "check", "install-now"):
        cmds.add_parser(mode)
    args = parser.parse_args()
    os.umask(0o077)
    home = Path.home()
    root = home / ".mnemonikon/updates"
    require(root.parent.resolve() == root.parent and not root.is_symlink())
    root.mkdir(exist_ok=True, mode=0o700)
    require(root.stat().st_uid == os.getuid() and root.stat().st_mode & 0o077 == 0)
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == "enable":
            install = Installation(home, args.profile, args.app)
            install.enroll()
        else:
            conf = read(root / "config.json")
            install = Installation(home, conf["profile"], conf["app"])
            install.update(args.command)
        print(install.status.read_text())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Mnemonikon update stopped:", str(exc) if isinstance(exc, Refused) else type(exc).__name__,
              file=sys.stderr)
        sys.exit(1)
