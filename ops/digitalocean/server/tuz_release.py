#!/usr/bin/python3 -I
"""Release channels on the Droplet: the catalogue the dashboard's Versions page shows, and the
switch it asks for (docs/garage-site.md, "Versions").

Installed as /usr/local/sbin/tuz-release and run as root, in three ways:

* `status` (a timer, every two minutes) keeps a mirror of the public GitHub repository, reads
  the CI result of the commits that matter, looks at what each channel runs and writes
  catalog.json for the site. It changes nothing a customer can see.
* `switch` (a systemd path unit, when the site drops a request file) validates the request itself,
  because the file is untrusted, builds the release if the server does not have it, tries it out
  beside the live services, swaps the channel's link, restarts its units and checks that they
  came up. If they did not, the old release comes back.
* `prepare` does the first half of a switch by hand and stops before anything live changes.

The two channels share one database. `everyone` is /opt/tuz/current (the site, the webhook receiver
and the Messenger worker); `testers` is /opt/tuz/testers (a second Messenger worker that answers
only the chats marked as testers, automotive/messenger_turns.py). A switch never migrates the
database:
a commit whose migrations or role SQL differ from the release running for everyone has to be
deployed with tuz-activate-release, which migrates and takes the same lock.

Standard library only, so it runs under the system python3 -I. Everything that touches the machine
goes through `System`, which the tests replace.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVERYONE = "everyone"
TESTERS = "testers"
SHA = re.compile(r"[0-9a-f]{40}")
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
# automotive.site_auth.USERNAME: a test compares the two, so the site never answers 202 for a
# request this helper turns down.
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
PROTOCOL_LINE = re.compile(rb"^PROTOCOL\s*=\s*(\d+)\s*$", re.MULTILINE)
LOCK_SPACE = 0x74757A  # automotive/channels.py
LANE_AWARE = 11
TESTERS_ALIVE = 12
REQUIRED_CHECKS = ("quality-and-security", "codeql")
# What a release holds: the same list as ops/digitalocean/deploy.
RELEASE_PATHS = ("automotive", "warehouse_sync", "parts_crawler", "db_ui", "migrations", "ops",
                 "pyproject.toml", "uv.lock", ".python-version", "README.md")
# Changes here need tuz-activate-release (it migrates and provisions the roles).
DATABASE_PATHS = ("migrations", "ops/sql")
RUNNING_STATES = ("queued", "checking", "building", "preflight", "switching", "verifying")
FINISHED_SWITCH = ("done", "rolled_back", "failed_rollback")
EXCLUDED_BRANCHES = re.compile(r"^(?:main|dependabot/.*|server/.*)$")
COMMITS_SHOWN = 40
BRANCH_TIPS_SHOWN = 20
HISTORY_KEPT = 30
REQUEST_BYTES = 2048
RELEASES_KEPT = 5
CI_FINAL = ("success", "failure")
CI_BAD = ("failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale")
FIELD_CAP = 300


@dataclass(frozen=True)
class Channel:
    name: str
    link: str  # under /opt/tuz
    previous: str  # the file that names the release the link pointed at before
    units: tuple[str, ...]  # restarted in this order
    restart_if_running: tuple[str, ...]  # restarted only when active (as tuz-activate-release does)
    journal_unit: str  # logs messenger_worker_release at start
    lane: str
    lock_key: int
    feature: str  # a tree without this file cannot run in the channel
    feature_code: str
    needs_ci: bool


CHANNELS = {
    EVERYONE: Channel(
        EVERYONE, "current", "previous",
        ("tuz-meta-receiver.service", "tuz-messenger.service", "tuz-site.service"),
        ("tuz-parts-crawler.service",), "tuz-messenger.service", EVERYONE, LANE_AWARE,
        "automotive/site_versions.py", "NO_VERSIONS_FEATURE", True),
    TESTERS: Channel(
        TESTERS, "testers", "testers.previous", ("tuz-messenger-testers.service",), (),
        "tuz-messenger-testers.service", TESTERS, TESTERS_ALIVE,
        "automotive/messenger_turns.py", "NO_TESTERS_FEATURE", False),
}


@dataclass(frozen=True)
class Config:
    repo: str = "BezhoMatiashvili/tuz"
    opt: Path = Path("/opt/tuz")
    state: Path = Path("/var/lib/tuz-release")
    runtime: Path = Path("/run/tuz-release")
    lock_file: Path = Path("/run/tuz-release.lock")
    data_dir: Path = Path("/var/lib/tuz/data")
    unit_dir: Path = Path("/etc/systemd/system")
    site_env: str = "/etc/tuz/site.env"
    postgres_env: Path = Path("/etc/tuz/postgres.env")
    check_worker: str = "/usr/local/sbin/tuz-check-worker"
    uv: str = "/usr/local/bin/uv"
    api: str = "https://api.github.com"
    site_user: str = "tuz-site"
    build_user: str = "tuz-build"
    uv_cache: str = "/var/cache/tuz-uv-build"
    site_port: int = 8767
    receiver_port: int = 8771
    preflight_port: int = 8799
    health_seconds: float = 240
    stable_seconds: float = 10
    poll_seconds: float = 3
    preflight_seconds: float = 90
    cooldown_seconds: float = 60
    lock_wait_seconds: float = 600
    stale_seconds: float = 25 * 60
    ci_calls_per_hour: int = 40
    ci_none_retry_seconds: float = 3600
    chown: bool = True
    site_uid: int | None = None  # tests; None looks site_user up

    @property
    def mirror(self) -> Path:
        return self.opt / "repo.git"

    @property
    def releases(self) -> Path:
        return self.opt / "releases"

    @property
    def requests(self) -> Path:
        return self.state / "requests"

    @property
    def git_url(self) -> str:
        return f"https://github.com/{self.repo}.git"


class Refused(Exception):
    """A request that cannot run. `code` is one of the codes the page has a text for."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# -- small helpers -------------------------------------------------------------------------


def iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def short(text: object, cap: int = FIELD_CAP) -> str:
    """One printable line, capped: what goes into a status file and onto the page."""
    line = " ".join(str(text).split())
    return "".join(ch for ch in line if ch.isprintable())[:cap]


def write_json(path: Path, value: Any, mode: int = 0o644) -> None:
    """Replace a file in one step, so a reader sees the old or the new one, never half."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def blob_id(data: bytes) -> str:
    """The id git gives these bytes as a file, after line endings are made LF: a release unpacked on
    a Windows laptop can hold CRLF files, the blob in the mirror never does."""
    data = data.replace(b"\r\n", b"\n")
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def release_name(link: Path) -> str:
    """The commit a link points at, "" when it is missing or not a release."""
    try:
        name = Path(os.readlink(link)).name
    except OSError:
        return ""
    return name if SHA.fullmatch(name) else ""


def database_files(release: Path) -> dict[str, str]:
    """Path -> blob id of every file under migrations/ and ops/sql/ of a release folder."""
    found: dict[str, str] = {}
    for top in DATABASE_PATHS:
        for path in sorted((release / top).rglob("*")):
            if path.is_file():
                found[path.relative_to(release).as_posix()] = blob_id(path.read_bytes())
    return found


def protocol_of(source: bytes) -> int | None:
    match = PROTOCOL_LINE.search(source)
    return int(match.group(1)) if match else None


def ci_state(runs: Sequence[dict[str, Any]]) -> str:
    """success | failure | pending | none, from the check runs GitHub lists for a commit."""
    if not runs:
        return "none"
    by_name = {run.get("name"): run for run in runs}
    wanted = [by_name.get(name) for name in REQUIRED_CHECKS]
    if any(run and run.get("status") == "completed" and run.get("conclusion") in CI_BAD
           for run in wanted):
        return "failure"
    if all(run and run.get("status") == "completed" and run.get("conclusion") == "success"
           for run in wanted):
        return "success"
    return "pending"


@contextlib.contextmanager
def locked(path: Path, wait: float) -> Iterator[None]:
    """The lock tuz-activate-release also takes (flock on the same file): one release change at
    a time. Raises Refused("BUSY") when it stays taken for `wait` seconds."""
    import fcntl  # not on Windows; only the server runs this

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Refused("BUSY", "another release change is running") from None
                time.sleep(1)
        yield
    finally:
        os.close(handle)


# -- everything that touches the machine ---------------------------------------------------


class System:
    """The server's side of things. The tests subclass it and answer without running anything."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    # time
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    # processes
    def run(self, argv: Sequence[str], *, env: dict[str, str] | None = None,
            timeout: float | None = 600) -> subprocess.CompletedProcess[str]:
        # Never a shell, always a list; the caller names the environment it wants.
        return subprocess.run(  # noqa: S603
            list(argv), capture_output=True, text=True, timeout=timeout, check=False,
            env=env if env is not None else {"PATH": os.environ.get("PATH", "/usr/bin:/bin")})

    # git, always against the mirror
    def _git_env(self) -> dict[str, str]:
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}

    def git(self, *args: str) -> str:
        done = self.run(["git", "--git-dir", str(self.cfg.mirror), *args], env=self._git_env(),
                        timeout=120)
        if done.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {short(done.stderr)}")
        return done.stdout

    def git_bytes(self, *args: str) -> bytes:
        done = subprocess.run(  # noqa: S603
            ["git", "--git-dir", str(self.cfg.mirror), *args], capture_output=True, check=False,
            timeout=120, env=self._git_env())
        if done.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed")
        return done.stdout

    def fetch(self) -> None:
        """Branches only, nothing else from the remote, no hooks, no prompts."""
        mirror = self.cfg.mirror
        if not mirror.exists():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            done = self.run(["git", "init", "--bare", "-q", "--initial-branch=main", str(mirror)],
                            env=self._git_env())
            if done.returncode != 0:
                raise RuntimeError(f"git init failed: {short(done.stderr)}")
        self.git("-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
                 "-c", "fetch.fsckObjects=true", "fetch", "--prune", "--no-tags", "--quiet",
                 self.cfg.git_url, "+refs/heads/*:refs/heads/*")

    # GitHub, without a token: the repository is public
    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        url = f"{self.cfg.api}/repos/{self.cfg.repo}/commits/{sha}/check-runs?per_page=100"
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json", "User-Agent": "tuz-release"})
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            body = json.loads(response.read(2_000_000))
        runs = body.get("check_runs") if isinstance(body, dict) else None
        if not isinstance(runs, list):
            raise ValueError("unexpected check-runs answer")
        return [run for run in runs if isinstance(run, dict)]

    # loopback probes
    def probe(self, url: str) -> dict[str, Any] | None:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310
                body = json.loads(response.read(100_000))
        except (OSError, ValueError):
            return None
        return body if isinstance(body, dict) else None

    def http_status(self, url: str) -> int:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310
                return int(response.status)
        except urllib.error.HTTPError as error:
            return int(error.code)
        except OSError:
            return 0

    # the database, only to see which lane locks are held
    def lock_keys(self) -> set[int]:
        env = {}
        for line in self.cfg.postgres_env.read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            env[name.strip()] = value.strip().strip("'\"")
        sql = ("select objid from pg_locks where locktype = 'advisory' and granted "
               f"and classid = {LOCK_SPACE} and objsubid = 2")
        done = self.run(["docker", "exec", "tuz-postgres-1", "psql", "-X", "-q", "-At",
                         "-U", env["POSTGRES_USER"], "-d", env["POSTGRES_DB"], "-c", sql],
                        timeout=30)
        if done.returncode != 0:
            raise RuntimeError(f"pg_locks: {short(done.stderr)}")
        return {int(line) for line in done.stdout.split() if line.isdigit()}

    # systemd
    def unit_exists(self, unit: str) -> bool:
        return (self.cfg.unit_dir / unit).exists()

    def unit_active(self, unit: str) -> bool:
        return self.run(["systemctl", "is-active", "--quiet", unit], timeout=30).returncode == 0

    def unit_restarts(self, unit: str) -> int:
        done = self.run(["systemctl", "show", "-p", "NRestarts", "--value", unit], timeout=30)
        return int(done.stdout.strip() or 0) if done.returncode == 0 else 0

    def restart(self, unit: str) -> None:
        done = self.run(["systemctl", "restart", unit], timeout=900)
        if done.returncode != 0:
            raise RuntimeError(f"restart {unit} failed: {short(done.stderr)}")

    def try_restart(self, unit: str) -> None:
        self.run(["systemctl", "try-restart", unit], timeout=900)

    def journal(self, unit: str, since: float) -> str:
        done = self.run(["journalctl", "-u", unit, "--since", f"@{int(since)}", "--no-pager",
                         "-o", "cat"], timeout=60)
        return done.stdout

    def workers_running(self) -> dict[str, bool]:
        try:
            held = self.lock_keys()
        except (OSError, RuntimeError, KeyError, ValueError):
            return {EVERYONE: False, TESTERS: False}
        return {name: channel.lock_key in held for name, channel in CHANNELS.items()}

    # building and trying out a release
    def _sandbox(self) -> list[str]:
        properties = (
            "NoNewPrivileges=yes", "PrivateTmp=yes", "PrivateDevices=yes", "ProtectSystem=strict",
            "ProtectHome=yes", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX")
        return [part for item in properties for part in ("-p", item)]

    def build(self, sha: str, dest: Path) -> None:
        """Unpack the commit from the mirror, then install the locked dependencies as the build
        user, in a sandbox that can write only this folder and the build user's cache."""
        cfg = self.cfg
        dest.mkdir(parents=True)
        top = set(self.git("ls-tree", "--name-only", sha).split())
        paths = [path for path in RELEASE_PATHS if path in top]
        with subprocess.Popen(  # noqa: S603
                ["git", "--git-dir", str(cfg.mirror), "archive", "--format=tar", sha, "--",
                 *paths], stdout=subprocess.PIPE, env=self._git_env()) as archive:
            assert archive.stdout is not None
            with tarfile.open(fileobj=archive.stdout, mode="r|") as tar:
                tar.extractall(dest, filter="data")
        if archive.returncode != 0:
            raise RuntimeError("git archive failed")
        os.symlink(cfg.data_dir, dest / "data")
        self.chown_tree(dest, cfg.build_user)
        done = self.run(
            ["systemd-run", "--quiet", "--wait", "--collect", "--pipe",
             "-p", f"User={cfg.build_user}", "-p", f"Group={cfg.build_user}",
             "-p", f"WorkingDirectory={dest}", *self._sandbox(),
             "-p", f"ReadWritePaths={dest} {cfg.uv_cache}", "-p", "MemoryMax=1500M",
             "-p", "TimeoutStartSec=900",
             "-E", f"UV_CACHE_DIR={cfg.uv_cache}", "-E", "UV_LINK_MODE=copy",
             "-E", "UV_PYTHON=3.12.12", "-E", "UV_PYTHON_PREFERENCE=only-managed",
             "-E", "UV_PYTHON_DOWNLOADS=never", "-E", f"UV_PYTHON_INSTALL_DIR={cfg.opt}/python",
             "-E", "HOME=/tmp", cfg.uv, "sync", "--locked", "--no-dev", "--compile-bytecode"],
            timeout=1200)
        if done.returncode != 0:
            raise RuntimeError(f"uv sync failed: {short(done.stdout)[-200:]}")
        self.chown_tree(dest, "root")
        self.make_readable(dest)

    def chown_tree(self, path: Path, user: str) -> None:
        if not self.cfg.chown:
            return
        shutil.chown(path, user, user, follow_symlinks=False)
        for folder, names, files in os.walk(path):
            for name in [*names, *files]:
                shutil.chown(Path(folder) / name, user, user, follow_symlinks=False)

    def make_readable(self, path: Path) -> None:
        """chmod -R go+rX, leaving the data symlink alone."""
        for folder, names, files in os.walk(path):
            for name in names:
                target = Path(folder) / name
                if not target.is_symlink():
                    os.chmod(target, stat.S_IMODE(target.stat().st_mode) | 0o755)
            for name in files:
                target = Path(folder) / name
                if not target.is_symlink():
                    mode = stat.S_IMODE(target.stat().st_mode)
                    os.chmod(target, mode | (0o755 if mode & 0o100 else 0o644))
        os.chmod(path, 0o755)

    def check_worker(self, release: Path, channel: str) -> str | None:
        """tuz-check-worker, as the Messenger account in its sandbox. None when it passes."""
        done = self.run([self.cfg.check_worker, str(release), channel], timeout=300)
        if done.returncode == 0:
            return None
        lines = (done.stdout + done.stderr).strip().splitlines()
        return short(lines[-1] if lines else "worker check failed")

    def preflight_site(self, release: Path, sha: str) -> str | None:
        """The release's own site on a spare loopback port, with temporary caches and the live
        site's settings, until it names the release. None when it did."""
        cfg = self.cfg
        folder = cfg.runtime / "preflight"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        override = folder / "override.env"
        # A later EnvironmentFile wins over an earlier one, so these beat /etc/tuz/site.env.
        override.write_text("".join(f"{name}={folder}/{name.lower()}.sqlite3\n" for name in (
            "AUTOMOTIVE_CACHE_PATH", "AUTOMOTIVE_CHAT_LOG_PATH", "AUTOMOTIVE_SITE_CHAT_LOG_PATH",
            "AUTOMOTIVE_RESEARCH_CACHE_PATH")), encoding="utf-8")
        for item in (folder, override):
            os.chmod(item, 0o755 if item is folder else 0o644)
            if cfg.chown:
                shutil.chown(item, cfg.site_user, cfg.site_user)
        unit = "tuz-preflight-site"
        started = self.run(
            ["systemd-run", "--quiet", "--collect", f"--unit={unit}",
             "-p", f"User={cfg.site_user}", "-p", f"Group={cfg.site_user}",
             "-p", "SupplementaryGroups=tuz-data", "-p", f"EnvironmentFile={cfg.site_env}",
             "-p", f"EnvironmentFile={override}", "-p", f"WorkingDirectory={release}",
             "-p", "RuntimeMaxSec=300", "-p", "CapabilityBoundingSet=", *self._sandbox(),
             "-p", f"ReadWritePaths={folder}", f"{release}/.venv/bin/python", "-m", "automotive",
             "--port", str(cfg.preflight_port)], timeout=60)
        if started.returncode != 0:
            return short(f"could not start the preflight site: {started.stderr}")
        url = f"http://127.0.0.1:{cfg.preflight_port}/api/v1/operator/release"
        problem: str | None = (
            f"the preflight site did not answer within {cfg.preflight_seconds:.0f} s")
        try:
            deadline = self.now() + cfg.preflight_seconds
            while self.now() < deadline:
                answer = self.probe(url)
                if answer is not None:
                    problem = (None if answer.get("release") == sha
                               else f"the preflight site reports {short(answer.get('release'))}")
                    break
                if not self.unit_active(f"{unit}.service"):
                    tail = self.run(
                        ["journalctl", "-u", unit, "-n", "4", "--no-pager", "-o", "cat"],
                        timeout=30).stdout
                    problem = short(f"the preflight site stopped: {tail}")
                    break
                self.sleep(2)
        finally:
            self.run(["systemctl", "stop", f"{unit}.service"], timeout=60)
            shutil.rmtree(folder, ignore_errors=True)
        return problem


# -- the state files -----------------------------------------------------------------------


class State:
    """What the site reads (catalog, status, history) and what only this helper keeps."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    @property
    def internal(self) -> dict[str, Any]:
        value = read_json(self.cfg.state / "internal.json", {})
        return value if isinstance(value, dict) else {}

    def save_internal(self, value: dict[str, Any]) -> None:
        write_json(self.cfg.state / "internal.json", value, 0o600)

    def history(self) -> list[dict[str, Any]]:
        value = read_json(self.cfg.state / "history.json", [])
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    def add_history(self, entry: dict[str, Any]) -> None:
        write_json(self.cfg.state / "history.json", [*self.history(), entry][-HISTORY_KEPT:])

    def status(self) -> dict[str, Any] | None:
        value = read_json(self.cfg.state / "status.json", None)
        return value if isinstance(value, dict) else None

    def write_status(self, value: dict[str, Any]) -> None:
        write_json(self.cfg.state / "status.json", value)


def channel_view(cfg: Config, system: System, channel: Channel, workers: dict[str, bool]) -> dict:
    link = cfg.opt / channel.link
    sha = release_name(link)
    installed = bool(sha) and (channel.name == EVERYONE or system.unit_exists(channel.units[0]))
    since: str | None = None
    if sha:
        with contextlib.suppress(OSError):
            since = iso(link.lstat().st_mtime)
    return {"installed": installed, "sha": sha if installed else "", "since": since,
            "workers": {"running": bool(workers.get(channel.name))}}


# -- eligibility ---------------------------------------------------------------------------


@dataclass
class Facts:
    """What is known about the server and the repository while a decision is made."""

    channels: dict[str, dict]
    main_line: set[str]
    reachable: set[str]
    ci: dict[str, str]
    baseline: dict[str, str]  # database files of the release running for everyone
    protocols: dict[str, int | None]  # PROTOCOL of the release each channel runs
    trees: dict[str, dict[str, Any]]


def tree_facts(system: System, facts: Facts, sha: str) -> dict[str, Any]:
    """Which feature files a commit has, its database files and its PROTOCOL. Cached per run."""
    known = facts.trees.get(sha)
    if known is not None:
        return known
    features = {channel.feature for channel in CHANNELS.values()} | {"automotive/channels.py"}
    present: dict[str, str] = {}
    for line in system.git("ls-tree", sha, *sorted(features)).splitlines():
        meta, _, path = line.partition("\t")
        present[path] = meta.split()[2]
    database: dict[str, str] = {}
    for line in system.git("ls-tree", "-r", sha, *DATABASE_PATHS).splitlines():
        meta, _, path = line.partition("\t")
        database[path] = meta.split()[2]
    protocol: int | None = None
    if "automotive/channels.py" in present:
        blob = present["automotive/channels.py"]
        protocol = protocol_of(system.git_bytes("cat-file", "blob", blob))
    known = {"features": set(present), "database": database, "protocol": protocol}
    facts.trees[sha] = known
    return known


def eligibility(system: System, facts: Facts, channel: Channel, sha: str) -> str | None:
    """None when the commit may run in the channel, else the code the page explains."""
    view = facts.channels[channel.name]
    if not view["installed"]:
        return "NOT_INSTALLED"
    if view["sha"] == sha:
        return "ALREADY_RUNNING"
    if sha not in (facts.main_line if channel.name == EVERYONE else facts.reachable):
        return "NOT_ON_MAIN"
    tree = tree_facts(system, facts, sha)
    if channel.feature not in tree["features"]:
        return channel.feature_code
    if channel.needs_ci:
        state = facts.ci.get(sha, "none")
        if state == "failure":
            return "CI_FAILED"
        if state == "pending":
            return "CI_PENDING"
        if state != "success":
            return "CI_UNKNOWN"
    if any(facts.baseline.get(path) != blob for path, blob in tree["database"].items()):
        return "NEEDS_MIGRATION"
    other = TESTERS if channel.name == EVERYONE else EVERYONE
    other_view = facts.channels[other]
    if other_view["installed"] and other_view["workers"]["running"]:
        known = facts.protocols.get(other)
        if known is None or tree["protocol"] != known:
            return "PROTOCOL_MISMATCH"
    return None


def collect_facts(cfg: Config, system: System, ci: dict[str, str]) -> Facts:
    workers = system.workers_running()
    channels = {name: channel_view(cfg, system, channel, workers)
                for name, channel in CHANNELS.items()}
    baseline: dict[str, str] = {}
    protocols: dict[str, int | None] = {}
    for name, channel in CHANNELS.items():
        release = cfg.releases / channels[name]["sha"] if channels[name]["sha"] else None
        if release is not None and release.is_dir():
            if name == EVERYONE:
                baseline = database_files(release)
            with contextlib.suppress(OSError):
                protocols[name] = protocol_of((release / "automotive/channels.py").read_bytes())
    main_line = set(system.git("rev-list", "--first-parent", "main").split())
    heads = branch_tips(system)
    reachable = set(system.git("rev-list", "main", *heads.values()).split()) if heads else set()
    reachable |= main_line
    return Facts(channels, main_line, reachable, ci, baseline, protocols, {})


def branch_tips(system: System) -> dict[str, str]:
    """Branch name -> tip commit, without main, dependabot's branches and the server snapshots."""
    tips: dict[str, str] = {}
    for line in system.git("for-each-ref", "--format=%(refname:short) %(objectname)",
                           "refs/heads").splitlines():
        name, _, sha = line.partition(" ")
        if name and not EXCLUDED_BRANCHES.match(name):
            tips[name] = sha
    return tips


# -- CI --------------------------------------------------------------------------------------


def refresh_ci(cfg: Config, system: System, state: State, candidates: Sequence[str]
               ) -> dict[str, str]:
    """The CI result of each candidate, from a cache that GitHub's 60 calls an hour cannot drain:
    success and failure are final, pending is asked again, none at most hourly, and at most
    ci_calls_per_hour calls are made in any hour."""
    internal = state.internal
    cache: dict[str, Any] = internal.get("ci") if isinstance(internal.get("ci"), dict) else {}
    now = system.now()
    calls = [at for at in internal.get("calls", [])
             if isinstance(at, int | float) and now - at < 3600]
    for sha in candidates:
        known = cache.get(sha)
        if isinstance(known, dict) and known.get("state") in CI_FINAL:
            continue
        if isinstance(known, dict) and known.get("state") == "none" \
                and now - float(known.get("at", 0)) < cfg.ci_none_retry_seconds:
            continue
        if len(calls) >= cfg.ci_calls_per_hour:
            break
        calls.append(now)
        try:
            cache[sha] = {"state": ci_state(system.check_runs(sha)), "at": now}
        except (OSError, ValueError):
            cache[sha] = {"state": "unknown", "at": now}
    newest = sorted((item for item in cache.items() if isinstance(item[1], dict)),
                    key=lambda item: float(item[1].get("at", 0)), reverse=True)[:300]
    internal["ci"] = dict(newest)
    internal["calls"] = calls
    state.save_internal(internal)
    return {sha: str(value.get("state")) for sha, value in internal["ci"].items()}


# -- the catalogue -------------------------------------------------------------------------


def build_catalog(cfg: Config, system: System, state: State, *, mirror_ok: bool,
                  fetched_at: str | None) -> dict[str, Any]:
    heads = branch_tips(system)
    main_first = system.git("rev-list", "--first-parent", "main").split()
    recent = main_first[:COMMITS_SHOWN]
    # CI is asked only for main-line commits that can be switched to at all.
    probe_facts = Facts({}, set(), set(), {}, {}, {}, {})
    candidates = [sha for sha in recent
                  if CHANNELS[EVERYONE].feature in tree_facts(system, probe_facts, sha)["features"]]
    ci = refresh_ci(cfg, system, state, candidates)
    facts = collect_facts(cfg, system, ci)
    facts.trees = probe_facts.trees
    labels: dict[str, list[str]] = {}
    if main_first:
        labels[main_first[0]] = ["main"]
    extra: list[str] = []
    for name, sha in sorted(heads.items()):
        labels.setdefault(sha, []).append(name)
        if sha not in facts.main_line and sha not in extra:
            extra.append(sha)
    shown = [*recent, *extra[:BRANCH_TIPS_SHOWN]]
    info: dict[str, tuple[str, str]] = {}
    if shown:
        text = system.git("log", "--no-walk=unsorted", "--format=%H%x1f%cI%x1f%s", *shown)
        for line in text.splitlines():
            sha, date, subject = (line.split("\x1f", 2) + ["", ""])[:3]
            info[sha] = (date, subject)
    ran: dict[str, set[str]] = {}
    for entry in state.history():
        if entry.get("result") in ("done",) and entry.get("to"):
            ran.setdefault(str(entry["to"]), set()).add(str(entry.get("channel")))
    for name, view in facts.channels.items():
        if view["sha"]:
            ran.setdefault(view["sha"], set()).add(name)
    commits = []
    for sha in shown:
        date, subject = info.get(sha, ("", ""))
        commits.append({
            "sha": sha, "short": sha[:7], "date": date, "subject": short(subject, 120),
            "branches": sorted(labels.get(sha, [])), "main_line": sha in facts.main_line,
            "ci": ci.get(sha, "none"), "on_server": (cfg.releases / sha).is_dir(),
            "ran_on": sorted(ran.get(sha, set())),
            "can": {name: eligibility(system, facts, channel, sha)
                    for name, channel in CHANNELS.items()}})
    return {"schema": 1, "generated_at": iso(system.now()),
            "mirror": {"ok": mirror_ok, "fetched_at": fetched_at}, "channels": facts.channels,
            "commits": commits}


def record_links(cfg: Config, system: System, state: State) -> None:
    """A link changed by tuz-activate-release (not by a switch here) goes into the history."""
    internal = state.internal
    seen = internal.get("seen") if isinstance(internal.get("seen"), dict) else {}
    for name, channel in CHANNELS.items():
        sha = release_name(cfg.opt / channel.link)
        if sha and seen.get(name) not in (None, sha):
            state.add_history({"at": iso(system.now()), "channel": name, "from": seen.get(name, ""),
                               "to": sha, "by": "ssh", "result": "done"})
        if sha:
            seen[name] = sha
    internal["seen"] = seen
    state.save_internal(internal)


def mark_interrupted(cfg: Config, system: System, state: State) -> None:
    status = state.status()
    if not status or status.get("state") not in RUNNING_STATES:
        return
    try:
        age = system.now() - parse_iso(str(status.get("updated_at")))
    except ValueError:
        age = cfg.stale_seconds + 1
    if age > cfg.stale_seconds:
        state.write_status({**status, "state": "failed", "code": "INTERRUPTED",
                            "detail": "the switch stopped before it finished",
                            "finished_at": iso(system.now()), "updated_at": iso(system.now())})


def refresh(cfg: Config, system: System, *, fetch: bool) -> None:
    """One pass of the status job (also run at the end of a switch, without fetching)."""
    state = State(cfg)
    mirror_ok = True
    internal = state.internal
    fetched_at = (internal.get("mirror") or {}).get("fetched_at") if isinstance(
        internal.get("mirror"), dict) else None
    if fetch:
        try:
            system.fetch()
            fetched_at = iso(system.now())
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            mirror_ok = False
            print(f"tuz-release: fetch failed: {short(error)}", file=sys.stderr)
    if not cfg.mirror.exists():
        mirror_ok = False
    internal = state.internal
    internal["mirror"] = {"ok": mirror_ok, "fetched_at": fetched_at}
    state.save_internal(internal)
    if not cfg.mirror.exists():
        return
    record_links(cfg, system, state)
    write_json(cfg.state / "catalog.json",
               build_catalog(cfg, system, state, mirror_ok=mirror_ok, fetched_at=fetched_at))
    mark_interrupted(cfg, system, state)


# -- one switch ----------------------------------------------------------------------------


class Progress:
    """status.json for one request."""

    def __init__(self, cfg: Config, system: System, state: State, request: dict[str, Any]) -> None:
        self.system, self.state = system, state
        self.data: dict[str, Any] = {
            "id": request["id"], "state": "queued", "channel": request["channel"], "from": "",
            "to": request["sha"], "requested_by": request["requested_by"],
            "requested_at": request["requested_at"], "updated_at": "", "finished_at": None,
            "code": None, "detail": ""}
        self.step("queued")

    def step(self, name: str, **more: Any) -> None:
        self.data.update(state=name, updated_at=iso(self.system.now()), **more)
        self.state.write_status(self.data)

    def end(self, name: str, code: str | None = None, detail: str = "") -> str:
        moment = iso(self.system.now())
        self.data.update(state=name, code=code, detail=short(detail), updated_at=moment,
                         finished_at=moment)
        self.state.write_status(self.data)
        return name


def read_request(cfg: Config, path: Path) -> dict[str, Any]:
    """The request file is the site's, so it is untrusted: a regular file of that account, small,
    with exactly the expected keys. Raises Refused("BAD_REQUEST")."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise Refused("BAD_REQUEST", "unreadable") from None
    try:
        info = os.fstat(handle)
        owner = cfg.site_uid
        if owner is None:
            import pwd
            owner = pwd.getpwnam(cfg.site_user).pw_uid
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_size > REQUEST_BYTES:
            raise Refused("BAD_REQUEST", "not the site's regular file")
        raw = os.read(handle, REQUEST_BYTES + 1)
    finally:
        os.close(handle)
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise Refused("BAD_REQUEST", "not JSON") from None
    keys = {"id", "channel", "sha", "requested_by", "requested_at"}
    if not isinstance(data, dict) or set(data) != keys \
            or not all(isinstance(data[key], str) for key in keys):
        raise Refused("BAD_REQUEST", "unexpected keys")
    if not REQUEST_ID.fullmatch(data["id"]) or data["channel"] not in CHANNELS \
            or not SHA.fullmatch(data["sha"]) or not USERNAME.fullmatch(data["requested_by"]):
        raise Refused("BAD_REQUEST", "bad value")
    try:
        parse_iso(data["requested_at"])
    except ValueError:
        raise Refused("BAD_REQUEST", "bad time") from None
    return data


def swap(cfg: Config, name: str, target: Path) -> None:
    """Point /opt/tuz/<name> at a release in one step (the way tuz-activate-release does)."""
    link = cfg.opt / name
    pending = cfg.opt / f"{name}.next"
    with contextlib.suppress(FileNotFoundError):
        pending.unlink()
    os.symlink(target, pending)
    os.replace(pending, link)


def in_use(cfg: Config) -> set[str]:
    """The releases a link or a previous file names: live now, or where a rollback goes."""
    names: set[str] = set()
    for channel in CHANNELS.values():
        name = release_name(cfg.opt / channel.link)
        if name:
            names.add(name)
        with contextlib.suppress(OSError):
            names.add(Path((cfg.opt / channel.previous).read_text(encoding="utf-8").strip()).name)
    return names


def prune(cfg: Config) -> None:
    """Keep what is in use and the newest releases; remove the rest."""
    keep = in_use(cfg)
    if not cfg.releases.is_dir():
        return
    folders = sorted((path for path in cfg.releases.iterdir() if path.is_dir()),
                     key=lambda path: path.stat().st_mtime, reverse=True)
    for path in folders[RELEASES_KEPT:]:
        if path.name not in keep:
            shutil.rmtree(path, ignore_errors=True)


def health_problem(cfg: Config, system: System, channel: Channel, sha: str, since: float
                   ) -> str | None:
    """Why the channel is not healthy yet, or None. Looks only; changes nothing."""
    for unit in channel.units:
        if not system.unit_active(unit):
            return f"{unit} is not running"
        if system.unit_restarts(unit) > 0:
            return f"{unit} keeps restarting"
    wanted = f"messenger_worker_release lane={channel.lane} release={sha}"
    if wanted not in system.journal(channel.journal_unit, since):
        return "the Messenger worker has not reported the release yet"
    try:
        if channel.lock_key not in system.lock_keys():
            return "the worker does not hold its lane yet"
    except (OSError, RuntimeError, KeyError, ValueError):
        return "the database could not be asked about the lane"
    if channel.name == EVERYONE:
        answer = system.probe(f"http://127.0.0.1:{cfg.site_port}/api/v1/operator/release")
        if answer is None or answer.get("release") != sha:
            return "the site does not report the release yet"
        if answer.get("catalog_loaded") is not True:
            return "the site has not loaded the catalogue yet"
        if system.http_status(f"http://127.0.0.1:{cfg.receiver_port}/healthz") != 200:
            return "the webhook receiver is not answering"
    return None


def wait_healthy(cfg: Config, system: System, channel: Channel, sha: str, since: float
                 ) -> str | None:
    deadline = system.now() + cfg.health_seconds
    while True:
        problem = health_problem(cfg, system, channel, sha, since)
        if problem is None:
            break
        if system.now() >= deadline:
            return problem
        system.sleep(cfg.poll_seconds)
    system.sleep(cfg.stable_seconds)  # a worker that dies right after starting shows up now
    return health_problem(cfg, system, channel, sha, since)


def restart_channel(system: System, channel: Channel) -> None:
    for unit in channel.units:
        system.restart(unit)
    for unit in channel.restart_if_running:
        system.try_restart(unit)


def prepare(cfg: Config, system: System, facts: Facts, channel: Channel, sha: str,
            progress: Progress | None = None, *, scratch: bool = False) -> Path:
    """Everything before the swap: refuse what may not run, make sure the release exists and
    that it starts. Returns the release folder. Raises Refused."""
    code = eligibility(system, facts, channel, sha) if not scratch else None
    if code:
        raise Refused(code)
    final = cfg.releases / sha
    dest = cfg.opt / "preflight" / sha if scratch else final
    built = False
    if scratch or not dest.is_dir():
        if progress:
            progress.step("building")
        shutil.rmtree(dest, ignore_errors=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            system.build(sha, dest)
        except Exception as error:
            shutil.rmtree(dest, ignore_errors=True)
            raise Refused("BUILD_FAILED", str(error)) from error
        built = True
    for attempt in (1, 2):
        if progress:
            progress.step("preflight")
        problem = system.check_worker(dest, channel.name)
        if problem is None and channel.name == EVERYONE:
            problem = system.preflight_site(dest, sha)
        if problem is None:
            return dest
        if built or scratch or attempt == 2 or sha in in_use(cfg):
            break
        # A folder that was already there may be a half-finished build: build it again once
        # (never one a channel runs or went back to: that is live code).
        shutil.rmtree(dest, ignore_errors=True)
        try:
            system.build(sha, dest)
        except Exception as error:
            shutil.rmtree(dest, ignore_errors=True)
            raise Refused("BUILD_FAILED", str(error)) from error
        built = True
    if built and not scratch:
        shutil.rmtree(dest, ignore_errors=True)
    raise Refused("PREFLIGHT_FAILED", problem or "")


def run_request(cfg: Config, system: System, request: dict[str, Any]) -> str:
    """One validated request, start to finish. Returns the final state; never raises."""
    state = State(cfg)
    progress = Progress(cfg, system, state, request)
    channel, sha = CHANNELS[request["channel"]], request["sha"]
    history = {"channel": channel.name, "to": sha, "by": f"panel:{request['requested_by']}"}
    try:
        progress.step("checking")
        previous_ok = True
        try:
            system.fetch()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            previous_ok = cfg.mirror.exists()
        if not previous_ok:
            raise Refused("MIRROR_UNAVAILABLE")
        facts_ci = refresh_ci(cfg, system, state, [sha] if channel.needs_ci else [])
        cached = State(cfg).internal.get("ci", {})
        for known, value in (cached.items() if isinstance(cached, dict) else []):
            if isinstance(value, dict):
                facts_ci.setdefault(known, str(value.get("state")))
        facts = collect_facts(cfg, system, facts_ci)
        old = release_name(cfg.opt / channel.link)
        progress.data["from"] = old
        last = [entry for entry in state.history()
                if str(entry.get("by", "")).startswith("panel")
                and entry.get("result") in FINISHED_SWITCH]
        if last:
            with contextlib.suppress(ValueError):
                if system.now() - parse_iso(str(last[-1]["at"])) < cfg.cooldown_seconds:
                    raise Refused("COOLDOWN")
        target = prepare(cfg, system, facts, channel, sha, progress)
        progress.step("switching")
        old_path = Path(os.readlink(cfg.opt / channel.link)) if old else None
        started = system.now()
        swap(cfg, channel.link, target)
        if old_path is not None:
            (cfg.opt / channel.previous).write_text(f"{old_path}\n", encoding="utf-8")
        internal = state.internal
        internal.setdefault("seen", {})[channel.name] = sha
        state.save_internal(internal)
        try:
            restart_channel(system, channel)
            progress.step("verifying")
            problem = wait_healthy(cfg, system, channel, sha, started)
        except Exception as error:
            problem = f"restart failed: {short(error)}"
        if problem is None:
            state.add_history({"at": iso(system.now()), "from": old, "result": "done", **history})
            end = progress.end("done")
        else:
            end = _roll_back(cfg, system, state, channel, old_path, old, problem, progress, history)
        prune(cfg)
        refresh(cfg, system, fetch=False)
        return end
    except Refused as refusal:
        return progress.end("failed", refusal.code, refusal.detail)
    except Exception as error:  # never leave a status file stuck on a running step
        print(f"tuz-release: switch failed: {error!r}", file=sys.stderr)
        return progress.end("failed", "HEALTH_FAILED", f"unexpected error: {short(error)}")


def _roll_back(cfg: Config, system: System, state: State, channel: Channel, old_path: Path | None,
               old: str, problem: str, progress: Progress, history: dict[str, str]) -> str:
    """Put the previous release back after a failed switch and say whether it came up."""
    progress.step("verifying", detail=short(f"{problem}; going back"))
    if old_path is None:
        return progress.end("failed_rollback", "HEALTH_FAILED", f"{problem}; nothing to go back to")
    started = system.now()
    swap(cfg, channel.link, old_path)
    (cfg.opt / channel.previous).write_text(f"{cfg.releases / history['to']}\n", encoding="utf-8")
    internal = state.internal
    internal.setdefault("seen", {})[channel.name] = old
    state.save_internal(internal)
    try:
        restart_channel(system, channel)
        again = wait_healthy(cfg, system, channel, old, started)
    except Exception as error:
        again = f"restart failed: {short(error)}"
    result = "rolled_back" if again is None else "failed_rollback"
    state.add_history({"at": iso(system.now()), "from": old, "result": result, **history})
    return progress.end(result, "HEALTH_FAILED",
                        problem if again is None else f"{problem}; and going back: {again}")


# -- commands ------------------------------------------------------------------------------


def cmd_status(cfg: Config, system: System) -> int:
    """One lock for everything that writes state: while a switch or a deploy runs, the status job
    skips its turn and the next one catches up."""
    try:
        with locked(cfg.lock_file, 0):
            refresh(cfg, system, fetch=True)
    except Refused:
        print("tuz-release: a release change is running; skipping this pass")
    return 0


def cmd_switch(cfg: Config, system: System) -> int:
    """Handle every request file in the drop folder, oldest first."""
    while True:
        files = sorted(cfg.requests.glob("*.json"), key=lambda path: path.stat().st_mtime) \
            if cfg.requests.is_dir() else []
        if not files:
            return 0
        path = files[0]
        state = State(cfg)
        try:
            request = read_request(cfg, path)
        except Refused as refusal:
            with contextlib.suppress(OSError):
                path.unlink()
            state.write_status({"id": "", "state": "failed", "channel": "", "from": "", "to": "",
                                "requested_by": "", "requested_at": "", "code": refusal.code,
                                "detail": short(refusal.detail), "updated_at": iso(system.now()),
                                "finished_at": iso(system.now())})
            continue
        # Gone before anything runs: a crash can never replay it, and the path unit stays quiet.
        with contextlib.suppress(OSError):
            path.unlink()
        try:
            with locked(cfg.lock_file, cfg.lock_wait_seconds):
                mark_interrupted(cfg, system, state)
                run_request(cfg, system, request)
        except Refused as refusal:
            Progress(cfg, system, state, request).end("failed", refusal.code, refusal.detail)


def cmd_prepare(cfg: Config, system: System, sha: str, channel_name: str, scratch: bool) -> int:
    """By hand: validate, build and try a release, then stop before the swap."""
    if not SHA.fullmatch(sha):
        print("a full 40-character commit id is needed", file=sys.stderr)
        return 2
    channel = CHANNELS[channel_name]
    with locked(cfg.lock_file, 0):
        system.fetch()
        state = State(cfg)
        facts = collect_facts(cfg, system, refresh_ci(cfg, system, state, [sha]))
        if not scratch:
            code = eligibility(system, facts, channel, sha)
            if code:
                print(f"refused: {code}")
                return 1
        try:
            folder = prepare(cfg, system, facts, channel, sha, scratch=scratch)
        except Refused as refusal:
            print(f"failed: {refusal.code} {refusal.detail}")
            return 1
        print(f"ready: {folder}")
        if scratch:
            shutil.rmtree(folder, ignore_errors=True)
            print("scratch folder removed; nothing live was touched")
    return 0


def main(argv: Sequence[str] | None = None, *, cfg: Config | None = None,
         system: System | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tuz-release", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="refresh the catalogue the dashboard shows")
    sub.add_parser("switch", help="handle the switch requests the site dropped")
    prep = sub.add_parser("prepare", help="validate, build and try a release; no swap")
    prep.add_argument("sha")
    prep.add_argument("--channel", choices=sorted(CHANNELS), default=EVERYONE)
    prep.add_argument("--scratch", action="store_true",
                      help="build into /opt/tuz/preflight, try it, remove it")
    args = parser.parse_args(argv)
    cfg = cfg or Config()
    system = system or System(cfg)
    try:
        if args.command == "status":
            return cmd_status(cfg, system)
        if args.command == "switch":
            return cmd_switch(cfg, system)
        return cmd_prepare(cfg, system, args.sha, args.channel, args.scratch)
    except Refused as refusal:
        print(f"tuz-release: {refusal}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
