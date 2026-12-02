"""The root helper behind the Versions page (ops/digitalocean/server/tuz_release.py).

The helper never touches the machine except through System, so these tests run it against a real
git repository (standing in for the server's mirror) and a temporary /opt/tuz, with a System that
answers the questions systemd, the database and the network would.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "tuz_release", ROOT / "ops" / "digitalocean" / "server" / "tuz_release.py")
tr = importlib.util.module_from_spec(_SPEC)
sys.modules["tuz_release"] = tr
_SPEC.loader.exec_module(tr)

POSIX = os.name == "posix"
BASE = {
    "automotive/channels.py": "PROTOCOL = 1\n",
    "automotive/site_versions.py": "# the versions page\n",
    "automotive/messenger_turns.py": "# the testers' worker\n",
    "migrations/0001_first.up.sql": "select 1;\n",
    "ops/sql/provision.sql": "select 2;\n",
}
GREEN = [{"name": name, "status": "completed", "conclusion": "success"}
         for name in tr.REQUIRED_CHECKS]
RED = [{"name": "quality-and-security", "status": "completed", "conclusion": "failure"},
       {"name": "codeql", "status": "completed", "conclusion": "success"}]
WAITING = [{"name": "quality-and-security", "status": "in_progress", "conclusion": None}]


class Repo:
    """A real repository standing in for the server's mirror."""

    def __init__(self, work: Path, bare: Path) -> None:
        work.mkdir(parents=True)
        self.work, self.bare = work, bare
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c",
             "commit.gpgsign=false", "-c", "core.autocrlf=false", "-C", str(self.work), *args],
            capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def commit(self, files: dict[str, str | None], message: str) -> str:
        for path, text in files.items():
            target = self.work / path
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode())
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        self.git("push", "-q", "--force", "--all", str(self.bare))  # the mirror follows
        return self.git("rev-parse", "HEAD")

    def branch(self, name: str, files: dict[str, str | None], message: str) -> str:
        """A commit on a new branch from main; main is checked out again afterwards."""
        self.git("checkout", "-q", "-B", name, "main")
        sha = self.commit(files, message)
        self.git("checkout", "-q", "main")
        return sha


class FakeSystem(tr.System):
    """Answers what the server would, and records what the helper asked of it."""

    def __init__(self, world: World) -> None:
        super().__init__(world.cfg)
        self.world = world
        self.clock = 1_700_000_000.0
        self.runs: dict[str, list[dict[str, Any]]] = {}
        self.api_down = False
        self.api_calls: list[str] = []
        self.held: set[int] = set()
        self.journals: dict[str, str] = {}
        self.restarted: list[str] = []
        self.restart_fails: set[str] = set()
        self.broken: set[str] = set()  # releases whose workers never report in
        self.build_fails: set[str] = set()
        self.built: list[str] = []
        self.worker_problem: dict[str, str] = {}
        self.site_problem: str | None = None
        self.checked: list[tuple[str, str]] = []
        self.fetches = 0

    def now(self) -> float:
        return self.clock

    def sleep(self, seconds: float) -> None:
        self.clock += seconds

    def fetch(self) -> None:
        self.fetches += 1

    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        self.api_calls.append(sha)
        if self.api_down:
            raise OSError("no network")
        return self.runs.get(sha, [])

    def lock_keys(self) -> set[int]:
        return set(self.held)

    def unit_exists(self, unit: str) -> bool:
        return (self.cfg.unit_dir / unit).exists()

    def unit_active(self, unit: str) -> bool:
        return True

    def unit_restarts(self, unit: str) -> int:
        return 0

    def restart(self, unit: str) -> None:
        self.restarted.append(unit)
        if unit in self.restart_fails:
            raise RuntimeError(f"restart {unit} failed")
        for channel in tr.CHANNELS.values():
            if unit != channel.journal_unit:
                continue
            sha = tr.release_name(self.cfg.opt / channel.link)
            if sha in self.broken:
                self.held.discard(channel.lock_key)
            else:
                self.journals[unit] = self.journals.get(unit, "") + (
                    f"messenger_worker_release lane={channel.lane} release={sha} protocol=1\n")
                self.held.add(channel.lock_key)

    def try_restart(self, unit: str) -> None:
        self.restarted.append("try:" + unit)

    def journal(self, unit: str, since: float) -> str:
        return self.journals.get(unit, "")

    def probe(self, url: str) -> dict[str, Any] | None:
        sha = tr.release_name(self.cfg.opt / "current")
        return {"release": "" if sha in self.broken else sha, "catalog_loaded": True}

    def http_status(self, url: str) -> int:
        return 200

    def build(self, sha: str, dest: Path) -> None:
        self.built.append(sha)
        dest.mkdir(parents=True)
        if sha in self.build_fails:
            raise RuntimeError("uv sync failed")
        self.world.materialise(sha, dest)

    def check_worker(self, release: Path, channel: str) -> str | None:
        self.checked.append((release.name, channel))
        return self.worker_problem.get(release.name)

    def preflight_site(self, release: Path, sha: str) -> str | None:
        return self.site_problem


class World(unittest.TestCase):
    """main = a (running for everyone) <- b."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        opt = self.tmp / "opt"
        (opt / "releases").mkdir(parents=True)
        (self.tmp / "units").mkdir()
        self.cfg = tr.Config(
            opt=opt, state=self.tmp / "state", runtime=self.tmp / "run",
            lock_file=self.tmp / "release.lock", data_dir=self.tmp / "data",
            unit_dir=self.tmp / "units", chown=False, site_uid=os.getuid() if POSIX else 0,
            health_seconds=30, stable_seconds=1, poll_seconds=1, cooldown_seconds=60,
            preflight_seconds=5, ci_calls_per_hour=40)
        self.repo = Repo(self.tmp / "work", self.cfg.mirror)
        self.system = FakeSystem(self)
        self.a = self.repo.commit(BASE, "first release")
        self.b = self.repo.commit({"docs/note.md": "x\n"}, "a docs change")
        self.green(self.a, self.b)
        self.install(self.a, "everyone")

    def green(self, *shas: str) -> None:
        for sha in shas:
            self.system.runs[sha] = GREEN

    def materialise(self, sha: str, dest: Path) -> None:
        for path in self.system.git("ls-tree", "-r", "--name-only", sha).split():
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.system.git_bytes("show", f"{sha}:{path}"))

    def install(self, sha: str, channel: str) -> None:
        """Make sha the release a channel runs, with its worker up."""
        release = self.cfg.releases / sha
        if not release.exists():
            release.mkdir()
            self.materialise(sha, release)
        link = self.cfg.opt / tr.CHANNELS[channel].link
        if link.is_symlink():
            link.unlink()
        os.symlink(release, link)
        if channel == "testers":
            (self.cfg.unit_dir / "tuz-messenger-testers.service").write_text("[Unit]\n")
        lane = tr.CHANNELS[channel]
        self.system.held.add(lane.lock_key)
        self.system.journals[lane.journal_unit] = (
            f"messenger_worker_release lane={lane.lane} release={sha} protocol=1\n")

    def main_commit(self, message: str, files: dict[str, str | None] | None = None,
                    ci: list[dict[str, Any]] | None = GREEN) -> str:
        sha = self.repo.commit(files or {f"docs/{message}.md": message}, message)
        if ci is not None:
            self.system.runs[sha] = ci
        return sha

    def catalog(self) -> dict[str, Any]:
        tr.refresh(self.cfg, self.system, fetch=False)
        return json.loads((self.cfg.state / "catalog.json").read_text(encoding="utf-8"))

    def can(self, sha: str, channel: str = "everyone") -> str | None:
        found = {c["sha"]: c for c in self.catalog()["commits"]}
        return found[sha]["can"][channel]

    def status(self) -> dict[str, Any]:
        return json.loads((self.cfg.state / "status.json").read_text(encoding="utf-8"))

    def history(self) -> list[dict[str, Any]]:
        return json.loads((self.cfg.state / "history.json").read_text(encoding="utf-8"))

    def request(self, sha: str, channel: str = "everyone", user: str = "boss") -> dict[str, str]:
        return {"id": "a" * 32, "channel": channel, "sha": sha, "requested_by": user,
                "requested_at": tr.iso(self.system.now())}

    def switch(self, sha: str, channel: str = "everyone") -> str:
        return tr.run_request(self.cfg, self.system, self.request(sha, channel))

    def running(self, channel: str = "everyone") -> str:
        return tr.release_name(self.cfg.opt / tr.CHANNELS[channel].link)


class PureTests(unittest.TestCase):
    def test_the_check_runs_decide_the_ci_state(self) -> None:
        self.assertEqual(tr.ci_state([]), "none")
        self.assertEqual(tr.ci_state(GREEN), "success")
        self.assertEqual(tr.ci_state(RED), "failure")
        self.assertEqual(tr.ci_state(WAITING), "pending")
        self.assertEqual(tr.ci_state(GREEN[:1]), "pending")  # codeql has not reported
        self.assertEqual(tr.ci_state([{"name": "other", "status": "completed",
                                       "conclusion": "success"}]), "pending")

    def test_blob_ids_match_git_and_ignore_line_endings(self) -> None:
        self.assertEqual(tr.blob_id(b"hello\n"), "ce013625030ba8dba906f756967f9e9ca394464a")
        self.assertEqual(tr.blob_id(b"a\r\nb\r\n"), tr.blob_id(b"a\nb\n"))

    def test_protocol_is_read_from_the_source(self) -> None:
        self.assertEqual(tr.protocol_of(b"X = 1\nPROTOCOL = 2\n"), 2)
        self.assertIsNone(tr.protocol_of(b"nothing here\n"))

    def test_the_username_rule_is_the_sites(self) -> None:
        from automotive.site_auth import USERNAME

        self.assertEqual(tr.USERNAME.pattern, USERNAME.pattern)

    def test_status_text_is_one_capped_printable_line(self) -> None:
        self.assertEqual(tr.short("a\n\tb\x00c"), "a bc")
        self.assertEqual(len(tr.short("x" * 999)), tr.FIELD_CAP)

    def test_the_unit_of_a_switch_never_needs_a_shell(self) -> None:
        self.assertTrue(all(isinstance(unit, str) and unit.endswith(".service")
                            for channel in tr.CHANNELS.values() for unit in channel.units))


@unittest.skipUnless(POSIX, "needs symlinks")
class CatalogTests(World):
    def test_lists_the_main_line_and_branch_tips(self) -> None:
        tip = self.repo.branch("feat/x", {"x.txt": "1"}, "work on a feature")
        self.repo.branch("dependabot/pip/foo", {"d.txt": "1"}, "bump")
        self.repo.branch("server/abc", {"s.txt": "1"}, "snapshot")
        catalog = self.catalog()
        shas = [item["sha"] for item in catalog["commits"]]
        self.assertEqual(shas, [self.b, self.a, tip])
        found = {item["sha"]: item for item in catalog["commits"]}
        self.assertEqual(found[self.b]["branches"], ["main"])
        self.assertEqual(found[tip]["branches"], ["feat/x"])
        self.assertTrue(found[self.a]["main_line"])
        self.assertFalse(found[tip]["main_line"])
        self.assertEqual(found[self.b]["subject"], "a docs change")
        self.assertTrue(found[self.a]["on_server"])
        self.assertFalse(found[self.b]["on_server"])
        self.assertEqual(found[self.a]["ran_on"], ["everyone"])
        self.assertEqual(catalog["channels"]["everyone"]["sha"], self.a)
        self.assertTrue(catalog["channels"]["everyone"]["workers"]["running"])
        self.assertFalse(catalog["channels"]["testers"]["installed"])

    def test_what_each_channel_may_run(self) -> None:
        red = self.main_commit("red", ci=RED)
        waiting = self.main_commit("waiting", ci=WAITING)
        silent = self.main_commit("silent", ci=[])
        tip = self.repo.branch("feat/x", {"x.txt": "1"}, "work")
        self.assertEqual(self.can(self.a), "ALREADY_RUNNING")
        self.assertIsNone(self.can(self.b))
        self.assertEqual(self.can(red), "CI_FAILED")
        self.assertEqual(self.can(waiting), "CI_PENDING")
        self.assertEqual(self.can(silent), "CI_UNKNOWN")
        self.assertEqual(self.can(tip), "NOT_ON_MAIN")
        self.assertEqual(self.can(self.b, "testers"), "NOT_INSTALLED")
        self.install(self.a, "testers")
        self.assertIsNone(self.can(tip, "testers"))
        self.assertEqual(self.can(self.a, "testers"), "ALREADY_RUNNING")

    def test_a_commit_without_the_feature_is_refused_for_its_own_reason(self) -> None:
        self.repo.git("checkout", "-q", "--orphan", "old")
        self.repo.git("rm", "-rfq", ".")
        old = self.repo.commit({k: v for k, v in BASE.items() if "site_versions" not in k}, "old")
        self.repo.git("checkout", "-q", "-f", "main")
        self.assertEqual(self.can(old), "NOT_ON_MAIN")  # not on main's line at all
        no_feature = self.main_commit("drops it", {"automotive/site_versions.py": None})
        self.assertEqual(self.can(no_feature), "NO_VERSIONS_FEATURE")
        self.assertNotIn(no_feature, self.system.api_calls)  # CI is not asked for it

    def test_ci_is_asked_once_for_final_results_and_again_for_pending(self) -> None:
        waiting = self.main_commit("waiting", ci=WAITING)
        self.catalog()
        self.assertEqual(sorted(self.system.api_calls), sorted([self.a, self.b, waiting]))
        self.system.api_calls.clear()
        self.system.runs[waiting] = GREEN
        self.catalog()
        self.assertEqual(self.system.api_calls, [waiting])  # a and b are final, waiting was pending
        self.assertEqual(self.can(waiting), None)
        self.system.api_calls.clear()
        self.catalog()
        self.assertEqual(self.system.api_calls, [])

    def test_ci_calls_stay_inside_the_hourly_budget(self) -> None:
        for number in range(10):
            self.main_commit(f"c{number}", ci=WAITING)
        cfg = self.cfg
        object.__setattr__(cfg, "ci_calls_per_hour", 4)
        self.catalog()
        self.assertEqual(len(self.system.api_calls), 4)
        self.system.clock += 3601
        self.system.api_calls.clear()
        self.catalog()
        self.assertEqual(len(self.system.api_calls), 4)

    def test_an_unreachable_api_makes_ci_unknown_and_refuses(self) -> None:
        silent = self.main_commit("no answer", ci=GREEN)
        self.system.api_down = True
        self.assertEqual(self.can(silent), "CI_UNKNOWN")

    def test_migrations_must_match_the_running_release(self) -> None:
        # The running folder holds CRLF files: it was unpacked on a Windows laptop.
        folder = self.cfg.releases / self.a
        (folder / "migrations/0001_first.up.sql").write_bytes(b"select 1;\r\n")
        self.assertIsNone(self.can(self.b))
        added = self.main_commit("new migration", {"migrations/0002_more.up.sql": "select 3;\n"})
        changed = self.main_commit("edited migration", {"migrations/0001_first.up.sql": "x;\n"})
        roles = self.main_commit("new grants", {"ops/sql/provision.sql": "select 9;\n"})
        self.assertEqual(self.can(added), "NEEDS_MIGRATION")
        self.assertEqual(self.can(changed), "NEEDS_MIGRATION")
        self.assertEqual(self.can(roles), "NEEDS_MIGRATION")

    def test_both_channels_must_speak_the_same_protocol(self) -> None:
        self.install(self.a, "testers")
        newer = self.main_commit("protocol 2", {"automotive/channels.py": "PROTOCOL = 2\n"})
        self.assertEqual(self.can(newer), "PROTOCOL_MISMATCH")
        self.system.held.discard(tr.TESTERS_ALIVE)  # no testers' worker running: nobody to mix with
        self.assertIsNone(self.can(newer))

    def test_a_link_changed_over_ssh_goes_into_the_history(self) -> None:
        self.catalog()
        self.install(self.b, "everyone")
        self.catalog()
        self.catalog()
        entries = self.history()
        self.assertEqual([(e["channel"], e["from"], e["to"], e["by"]) for e in entries],
                         [("everyone", self.a, self.b, "ssh")])
        found = {item["sha"]: item for item in self.catalog()["commits"]}
        self.assertEqual(found[self.b]["ran_on"], ["everyone"])


@unittest.skipUnless(POSIX, "needs symlinks and file owners")
class RequestTests(World):
    def write(self, content: object, name: str = "r.json") -> Path:
        self.cfg.requests.mkdir(parents=True, exist_ok=True)
        path = self.cfg.requests / name
        path.write_text(content if isinstance(content, str) else json.dumps(content),
                        encoding="utf-8")
        return path

    def refused(self, path: Path) -> None:
        with self.assertRaises(tr.Refused) as caught:
            tr.read_request(self.cfg, path)
        self.assertEqual(caught.exception.code, "BAD_REQUEST")

    def test_a_good_request_is_read(self) -> None:
        request = self.request(self.b)
        self.assertEqual(tr.read_request(self.cfg, self.write(request)), request)

    def test_everything_else_is_refused(self) -> None:
        good = self.request(self.b)
        self.refused(self.write("not json"))
        self.refused(self.write([good]))
        self.refused(self.write({**good, "extra": "x"}))
        self.refused(self.write({k: v for k, v in good.items() if k != "sha"}))
        self.refused(self.write({**good, "id": "short"}))
        self.refused(self.write({**good, "channel": "everybody"}))
        self.refused(self.write({**good, "sha": "main"}))
        self.refused(self.write({**good, "requested_by": "Bad Name"}))
        self.refused(self.write({**good, "requested_at": "yesterday"}))
        self.refused(self.write({**good, "sha": "0" * 40, "note": "x" * 3000}))
        self.refused(self.cfg.requests / "missing.json")

    def test_a_symlink_or_another_owner_is_refused(self) -> None:
        real = self.write(self.request(self.b), "real.json")
        link = self.cfg.requests / "link.json"
        os.symlink(real, link)
        self.refused(link)
        other = tr.Config(**{**self.cfg.__dict__, "site_uid": os.getuid() + 1})
        with self.assertRaises(tr.Refused):
            tr.read_request(other, real)


@unittest.skipUnless(POSIX, "needs symlinks and flock")
class SwitchTests(World):
    def test_everyone_is_switched_and_checked(self) -> None:
        self.assertEqual(self.switch(self.b), "done")
        self.assertEqual(self.running(), self.b)
        self.assertEqual((self.cfg.opt / "previous").read_text().strip(),
                         str(self.cfg.releases / self.a))
        self.assertEqual(self.system.restarted, [
            "tuz-meta-receiver.service", "tuz-messenger.service", "tuz-site.service",
            "try:tuz-parts-crawler.service"])
        self.assertEqual(self.system.built, [self.b])
        self.assertEqual(self.system.checked, [(self.b, "everyone")])
        status = self.status()
        self.assertEqual((status["state"], status["code"], status["from"], status["to"]),
                         ("done", None, self.a, self.b))
        self.assertEqual([(e["to"], e["by"], e["result"]) for e in self.history()],
                         [(self.b, "panel:boss", "done")])
        found = {item["sha"]: item for item in self.catalog()["commits"]}
        self.assertEqual(found[self.b]["can"]["everyone"], "ALREADY_RUNNING")
        self.assertEqual(self.catalog()["channels"]["everyone"]["sha"], self.b)

    def test_testers_are_switched_without_touching_the_site(self) -> None:
        self.install(self.a, "testers")
        tip = self.repo.branch("feat/x", {"x.txt": "1"}, "work")
        self.assertEqual(self.switch(tip, "testers"), "done")
        self.assertEqual(self.running("testers"), tip)
        self.assertEqual(self.running("everyone"), self.a)
        self.assertEqual(self.system.restarted, ["tuz-messenger-testers.service"])
        self.assertEqual(self.system.checked, [(tip, "testers")])

    def test_what_already_runs_is_left_alone(self) -> None:
        self.assertEqual(self.switch(self.a), "failed")
        self.assertEqual(self.status()["code"], "ALREADY_RUNNING")
        self.assertEqual(self.system.restarted, [])

    def test_an_ineligible_commit_is_refused_before_anything_is_built(self) -> None:
        red = self.main_commit("red", ci=RED)
        self.assertEqual(self.switch(red), "failed")
        self.assertEqual(self.status()["code"], "CI_FAILED")
        self.assertEqual((self.system.built, self.system.restarted), ([], []))
        self.assertEqual(self.running(), self.a)

    def test_a_failed_build_leaves_nothing_behind(self) -> None:
        self.system.build_fails.add(self.b)
        self.assertEqual(self.switch(self.b), "failed")
        self.assertEqual(self.status()["code"], "BUILD_FAILED")
        self.assertFalse((self.cfg.releases / self.b).exists())
        self.assertEqual((self.running(), self.system.restarted), (self.a, []))

    def test_a_release_that_does_not_start_is_never_swapped_in(self) -> None:
        self.system.worker_problem[self.b] = "settings missing: ['X']"
        self.assertEqual(self.switch(self.b), "failed")
        status = self.status()
        self.assertEqual(status["code"], "PREFLIGHT_FAILED")
        self.assertIn("settings missing", status["detail"])
        self.assertFalse((self.cfg.releases / self.b).exists())
        self.assertEqual((self.running(), self.system.restarted), (self.a, []))
        self.system.worker_problem.clear()
        self.system.site_problem = "the preflight site stopped"
        self.cfg.requests.mkdir(parents=True, exist_ok=True)
        self.system.clock += 120
        self.assertEqual(self.switch(self.b), "failed")
        self.assertEqual(self.status()["code"], "PREFLIGHT_FAILED")

    def test_a_folder_that_was_there_is_rebuilt_once_unless_it_is_live(self) -> None:
        old = self.cfg.releases / self.b
        old.mkdir()
        (old / "half-built").write_text("x")
        self.system.worker_problem[self.b] = "no venv"
        self.assertEqual(self.switch(self.b), "failed")
        self.assertEqual(self.system.built, [self.b])  # rebuilt, then failed again
        # Everyone runs a; testers is asked to run a: a failing check must not delete a.
        self.install(self.a, "testers")
        self.system.worker_problem[self.a] = "boom"
        self.system.built.clear()
        self.system.clock += 120
        self.assertEqual(self.switch(self.a, "testers"), "failed")
        self.assertEqual(self.system.built, [])
        self.assertTrue((self.cfg.releases / self.a / "automotive/channels.py").exists())

    def test_a_release_that_comes_up_wrong_is_rolled_back(self) -> None:
        self.system.broken.add(self.b)
        self.assertEqual(self.switch(self.b), "rolled_back")
        self.assertEqual(self.running(), self.a)
        status = self.status()
        self.assertEqual((status["state"], status["code"]), ("rolled_back", "HEALTH_FAILED"))
        self.assertEqual(self.system.restarted.count("tuz-site.service"), 2)
        self.assertEqual((self.cfg.opt / "previous").read_text().strip(),
                         str(self.cfg.releases / self.b))
        self.assertEqual(self.history()[-1]["result"], "rolled_back")
        found = {item["sha"]: item for item in self.catalog()["commits"]}
        self.assertEqual(found[self.b]["ran_on"], [])  # it never ran for everyone

    def test_a_restart_that_fails_is_rolled_back_too(self) -> None:
        self.system.restart_fails.add("tuz-site.service")
        # The old site cannot be restarted either, so going back fails too.
        self.assertEqual(self.switch(self.b), "failed_rollback")
        self.assertEqual(self.running(), self.a)
        self.assertIn("restart", self.status()["detail"])

    def test_going_back_can_fail_and_is_said(self) -> None:
        self.system.broken.update({self.a, self.b})
        self.assertEqual(self.switch(self.b), "failed_rollback")
        self.assertEqual(self.status()["state"], "failed_rollback")
        self.assertEqual(self.history()[-1]["result"], "failed_rollback")

    def test_a_second_switch_must_wait(self) -> None:
        c = self.main_commit("third")
        self.assertEqual(self.switch(self.b), "done")
        self.assertEqual(self.switch(c), "failed")
        self.assertEqual(self.status()["code"], "COOLDOWN")
        self.system.clock += 61
        self.assertEqual(self.switch(c), "done")

    def test_a_stopped_switch_is_marked_interrupted_not_left_running(self) -> None:
        state = tr.State(self.cfg)
        state.write_status({"id": "x", "state": "building", "channel": "everyone", "from": "",
                            "to": self.b, "requested_by": "boss", "requested_at": "",
                            "updated_at": tr.iso(self.system.now() - 3600), "finished_at": None,
                            "code": None, "detail": ""})
        tr.mark_interrupted(self.cfg, self.system, state)
        self.assertEqual((self.status()["state"], self.status()["code"]), ("failed", "INTERRUPTED"))
        state.write_status({**self.status(), "state": "building",
                            "updated_at": tr.iso(self.system.now())})
        tr.mark_interrupted(self.cfg, self.system, state)
        self.assertEqual(self.status()["state"], "building")  # recent: still running

    def test_old_releases_go_but_never_one_a_link_or_a_previous_file_names(self) -> None:
        names = []
        for number in range(8):
            folder = self.cfg.releases / f"{number:040x}"
            folder.mkdir()
            os.utime(folder, (1000 + number, 1000 + number))
            names.append(folder.name)
        os.symlink(self.cfg.releases / names[0], self.cfg.opt / "testers")
        (self.cfg.opt / "previous").write_text(f"{self.cfg.releases / names[1]}\n")
        tr.prune(self.cfg)
        left = {path.name for path in self.cfg.releases.iterdir()}
        self.assertTrue({names[0], names[1], self.a} <= left)  # linked, previous, running
        self.assertTrue({names[7], names[6], names[5], names[4]} <= left)  # the newest
        self.assertNotIn(names[2], left)
        self.assertNotIn(names[3], left)

    def test_the_request_file_is_taken_and_answered(self) -> None:
        self.cfg.requests.mkdir(parents=True)
        path = self.cfg.requests / ("a" * 32 + ".json")
        path.write_text(json.dumps(self.request(self.b)), encoding="utf-8")
        self.assertEqual(tr.cmd_switch(self.cfg, self.system), 0)
        self.assertFalse(path.exists())
        self.assertEqual(self.status()["state"], "done")
        self.assertEqual(self.running(), self.b)

    def test_a_bad_request_file_is_removed_and_reported(self) -> None:
        self.cfg.requests.mkdir(parents=True)
        path = self.cfg.requests / "bad.json"
        path.write_text("{}", encoding="utf-8")
        self.assertEqual(tr.cmd_switch(self.cfg, self.system), 0)
        self.assertFalse(path.exists())
        self.assertEqual((self.status()["state"], self.status()["code"]), ("failed", "BAD_REQUEST"))
        self.assertEqual(self.system.restarted, [])

    def test_the_status_job_skips_a_pass_while_a_change_is_running(self) -> None:
        with tr.locked(self.cfg.lock_file, 0):
            self.assertEqual(tr.cmd_status(self.cfg, self.system), 0)
        self.assertFalse((self.cfg.state / "catalog.json").exists())
        self.assertEqual(tr.cmd_status(self.cfg, self.system), 0)
        self.assertTrue((self.cfg.state / "catalog.json").exists())

    def test_prepare_by_hand_builds_beside_the_live_release_and_removes_it(self) -> None:
        self.assertEqual(tr.cmd_prepare(self.cfg, self.system, self.a, "everyone", True), 0)
        self.assertEqual(self.system.built, [self.a])
        self.assertEqual(self.system.checked, [(self.a, "everyone")])
        self.assertFalse((self.cfg.opt / "preflight" / self.a).exists())
        self.assertEqual((self.running(), self.system.restarted), (self.a, []))
        self.assertEqual(tr.cmd_prepare(self.cfg, self.system, self.b, "everyone", False), 0)
        self.assertEqual(self.running(), self.a)  # prepared, not switched


class RecordingSystem(tr.System):
    """The real System with the processes replaced by a record, to read the commands it builds."""

    def __init__(self, cfg: tr.Config, answers: dict[str, str] | None = None) -> None:
        super().__init__(cfg)
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def run(self, argv, *, env=None, timeout=600):  # type: ignore[no-untyped-def]
        if argv[0] == "git":  # the mirror is real; only systemd, docker and the checks are not
            return super().run(argv, env=env, timeout=timeout)
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), 0, self.answers.get(argv[0], ""), "")


@unittest.skipUnless(POSIX, "needs symlinks")
class CommandTests(World):
    def test_the_lanes_are_read_from_pg_locks(self) -> None:
        (self.tmp / "pg.env").write_text("POSTGRES_USER=u\nPOSTGRES_DB='d'\n")
        cfg = tr.Config(**{**self.cfg.__dict__, "postgres_env": self.tmp / "pg.env"})
        system = RecordingSystem(cfg, {"docker": "11\n12\n"})
        self.assertEqual(system.lock_keys(), {11, 12})
        argv = system.calls[0]
        self.assertEqual(argv[:5], ["docker", "exec", "tuz-postgres-1", "psql", "-X"])
        self.assertIn("-U", argv)
        self.assertIn("u", argv)
        self.assertIn(f"classid = {tr.LOCK_SPACE}", argv[-1])
        self.assertEqual(system.workers_running(), {"everyone": True, "testers": True})

    def test_a_release_is_built_as_the_build_user_in_a_sandbox(self) -> None:
        system = RecordingSystem(self.cfg)
        dest = self.cfg.releases / self.b
        system.build(self.b, dest)
        self.assertTrue((dest / "automotive/channels.py").exists())
        self.assertFalse((dest / "docs").exists())  # only what a release holds
        self.assertEqual(os.readlink(dest / "data"), str(self.cfg.data_dir))
        argv = system.calls[0]
        self.assertEqual(argv[0], "systemd-run")
        for wanted in ("User=tuz-build", "ProtectSystem=strict", "NoNewPrivileges=yes",
                       f"ReadWritePaths={dest} /var/cache/tuz-uv-build",
                       "UV_PYTHON_DOWNLOADS=never", "UV_PYTHON_PREFERENCE=only-managed"):
            self.assertIn(wanted, argv)
        self.assertEqual(argv[-5:], ["/usr/local/bin/uv", "sync", "--locked", "--no-dev",
                                     "--compile-bytecode"][-5:])

    def test_the_preflight_site_runs_beside_the_live_one(self) -> None:
        class Answering(RecordingSystem):
            def probe(self, url: str) -> dict[str, Any] | None:
                return {"release": b}

        b = self.b
        system = Answering(self.cfg)
        self.assertIsNone(system.preflight_site(self.cfg.releases / self.b, self.b))
        start, stop = system.calls[0], system.calls[-1]
        self.assertIn("--unit=tuz-preflight-site", start)
        self.assertIn("User=tuz-site", start)
        files = [part for part in start if part.startswith("EnvironmentFile=")]
        self.assertEqual(files[0], "EnvironmentFile=/etc/tuz/site.env")
        self.assertTrue(files[1].endswith("override.env"))  # the later file wins
        self.assertEqual(start[-2:], ["--port", "8799"])
        self.assertEqual(stop, ["systemctl", "stop", "tuz-preflight-site.service"])
        self.assertFalse((self.cfg.runtime / "preflight").exists())

        class Wrong(RecordingSystem):
            def probe(self, url: str) -> dict[str, Any] | None:
                return {"release": "f" * 40}

        self.assertIn("reports", Wrong(self.cfg).preflight_site(self.cfg.releases / b, b) or "")

    def test_the_worker_check_is_the_servers_script(self) -> None:
        system = RecordingSystem(self.cfg)
        self.assertIsNone(system.check_worker(self.cfg.releases / self.a, "testers"))
        self.assertEqual(system.calls[0], [self.cfg.check_worker,
                                           str(self.cfg.releases / self.a), "testers"])

    def test_the_command_line_runs_a_status_pass(self) -> None:
        self.assertEqual(tr.main(["status"], cfg=self.cfg, system=self.system), 0)
        self.assertEqual(self.system.fetches, 1)
        self.assertEqual(json.loads((self.cfg.state / "catalog.json").read_text())["schema"], 1)


if __name__ == "__main__":
    unittest.main()
