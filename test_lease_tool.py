import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

TOOL = Path(__file__).with_name("lease-tool").resolve()


class LeaseToolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LEASE_", "BENCH_", "GIT_"))
        }
        self.env.update(
            LEASE_DIR=str(self.store),
            LEASE_HOLDER="worker",
            LEASE_RESOURCE="Probe",
            GIT_CEILING_DIRECTORIES=str(self.root.parent),
        )

    def run_cli(self, *args, cwd=None, env=None, **kwargs):
        return subprocess.run(
            [sys.executable, TOOL, *args],
            cwd=cwd or self.root,
            env=self.env if env is None else env,
            text=True,
            capture_output=True,
            timeout=20,
            **kwargs,
        )

    def cli(self, *args, expected=0, **kwargs):
        result = self.run_cli(*args, **kwargs)
        self.assertEqual(result.returncode, expected, (result.stdout, result.stderr))
        return (result.stdout if expected == 0 else result.stderr).strip()

    def database(self):
        return closing(sqlite3.connect(self.store / "leases.sqlite3"))

    def store_module(self, db):
        module = runpy.run_path(str(TOOL))
        return module["LeaseStore"](db), module

    def test_ownership_and_takeover(self):
        first = self.cli("claim")
        self.assertTrue(
            self.cli("claim", expected=1).startswith(
                "HELD     resource=probe holder=worker"
            )
        )
        for command in ("renew", "check", "release"):
            self.cli(command, expected=2)
        for args in [
            ("claim", "--f"),
            ("claim", "--token", first),
            ("check", "--token", first, "--ttl", "60"),
        ]:
            self.cli(*args, expected=2)
        second = self.cli("claim", "--force", "--holder", "next")
        for command in ("renew", "check"):
            self.assertEqual(
                self.cli(command, "--token", first, expected=1),
                "NO-GO    resource=probe",
            )
        self.assertEqual(
            self.cli("release", "--token", first, expected=1), "REPLACED resource=probe"
        )
        self.assertIn(
            "GO       resource=probe holder=next",
            self.cli("check", "--holder", "next", "--token", second),
        )
        self.assertEqual(
            self.cli("release", "--holder", "next", "--token", second),
            "RELEASED resource=probe",
        )
        self.assertEqual(
            self.cli("release", "--token", first), "ABSENT   resource=probe"
        )
        with self.database() as db:
            self.assertEqual(
                db.execute(
                    "SELECT event, holder, token, previous_holder FROM events"
                ).fetchall(),
                [
                    ("claim", "worker", first, None),
                    ("forced-claim", "next", second, "worker"),
                    ("release", "next", second, None),
                    ("absent-release", "worker", first, None),
                ],
            )

    def test_renew_expiry_and_notes(self):
        token = self.cli(
            "claim", "--note", "first\nsecond", env=self.env | {"LEASE_TTL": "45"}
        )
        self.cli("claim", "--resource", "pROBE", expected=1)
        with self.database() as db:
            original = db.execute("SELECT created, ttl, note FROM leases").fetchone()
        self.assertEqual(original[1:], (45, "first\nsecond"))
        renewed = self.cli(
            "renew", "--token", token, env=self.env | {"LEASE_TTL": "75"}
        )
        self.assertEqual(
            renewed,
            "RENEWED  resource=probe holder=worker ttl_left=45s note='first\\nsecond'",
        )
        with self.database() as db:
            self.assertEqual(
                db.execute("SELECT created, ttl, note FROM leases").fetchone(), original
            )
        self.cli("renew", "--ttl", "60", "--note", "", "--token", token)
        with self.database() as db:
            self.assertEqual(
                db.execute("SELECT ttl, note FROM leases").fetchone(), (60, "")
            )
            db.execute("UPDATE leases SET expires = 0")
            db.commit()
        self.assertIn("EXPIRED  resource=probe", self.cli("status"))
        self.cli("renew", "--token", token, expected=1)
        self.cli("check", "--token", token, expected=1)
        self.assertNotEqual(self.cli("claim", "--holder", "next"), token)
        with self.database() as db:
            self.assertEqual(
                db.execute(
                    "SELECT event, previous_holder FROM events ORDER BY id DESC"
                ).fetchone(),
                ("claim", "worker"),
            )

    def test_status_reports_store(self):
        self.assertEqual(
            self.cli("status"), f"STORE    path={self.store / 'leases.sqlite3'}"
        )
        self.assertIn(
            "FREE     resource=probe", self.cli("status", "--resource", "PROBE")
        )
        self.cli("status", "--holder", "worker", expected=2)

    def test_clock_is_shared_across_processes(self):
        boot, tick = runpy.run_path(str(TOOL))["lease_clock"]()
        time.sleep(0.2)
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                f"import runpy; print(*runpy.run_path({str(TOOL)!r})['lease_clock']())",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertEqual(child[0], boot)
        self.assertGreaterEqual(float(child[1]), tick + 0.2)

    def test_expiry_ignores_wall_clock_and_reboot(self):
        token = self.cli("claim")
        with self.database() as db:
            store, _ = self.store_module(db)
            db.execute("UPDATE leases SET boot = 'one', expires = 100")
            db.commit()
            check = Namespace(
                command="check", resource="probe", holder="worker", token=token
            )
            for wall, boot, tick, code in [
                (1000, "one", 50, 0),
                (1100, "one", 100, 1),
                (900, "one", 102, 1),
                (800, "two", 10, 1),
            ]:
                clock = Mock(return_value=(boot, tick))
                with (
                    patch("time.time", return_value=wall),
                    patch.dict(store.run.__globals__, lease_clock=clock),
                ):
                    self.assertEqual(store.run(check)[0], code)
                    self.assertIn(
                        "HELD" if code == 0 else "EXPIRED", store.status(None)[1]
                    )

    def test_release_when_clock_is_unavailable(self):
        token = self.cli("claim")
        with self.database() as db:
            store, _ = self.store_module(db)
            release = Namespace(
                command="release",
                resource="probe",
                holder="worker",
                token=token,
                note=None,
            )
            with patch.dict(store.run.__globals__, lease_clock=self.fail):
                self.assertEqual(store.run(release), (0, "RELEASED resource=probe"))

    def test_invalid_expiry_returns_store_error(self):
        token = self.cli("claim")
        with self.database() as db:
            db.execute("UPDATE leases SET expires = 'invalid'")
            db.commit()
        for args in [("status",), ("check", "--token", token), ("claim",)]:
            with self.subTest(args=args):
                self.assertIn("invalid expiry", self.cli(*args, expected=3))
        self.cli("release", "--token", token)

    def test_check_reads_during_write_contention(self):
        token = self.cli("claim")
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE leases SET holder = 'other'")
            self.cli("check", "--token", token)
            self.assertIn("holder=worker", self.cli("status"))
            self.cli("claim", "--force", expected=3)

    def test_audit_failure_rolls_back_lease_changes(self):
        token = self.cli("claim")
        with self.database() as db:
            db.execute(
                "CREATE TRIGGER fail BEFORE INSERT ON events "
                "BEGIN SELECT RAISE(ABORT, 'audit failed'); END"
            )
            db.commit()
            for args in [("claim", "--force"), ("release", "--token", token)]:
                self.assertIn("audit failed", self.cli(*args, expected=3))
                self.cli("check", "--token", token)
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone(), (1,))

    def test_environment_prefix(self):
        shared = self.root / "shared"
        shared.mkdir()
        custom = self.env | {
            "BENCH_DIR": str(shared),
            "BENCH_RESOURCE": "Port",
            "BENCH_HOLDER": "build",
            "BENCH_TTL": "90",
        }
        prefix = ("--env-prefix", "BENCH_")
        token = self.cli("claim", *prefix, env=custom)
        self.cli("check", *prefix, "--token", token, env=custom)
        self.assertIn(
            "resource=port holder=build", self.cli("status", *prefix, env=custom)
        )
        with closing(sqlite3.connect(shared / "leases.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT ttl FROM leases").fetchone(), (90,))
        self.assertNotIn(
            "HELD",
            self.cli("status", *prefix, "--lease-dir", str(self.store), env=custom),
        )

    def test_invalid_arguments_and_missing_store(self):
        for args in [
            ("claim", "--lease-dir", "relative"),
            ("claim", "--ttl", "29"),
            ("claim", "--resource", ".."),
            ("claim", "--holder", "x" * 129),
            ("check", "--token", "A" * 32),
        ]:
            self.cli(*args, expected=2)
        self.cli("claim", env=self.env | {"LEASE_TTL": ""}, expected=2)
        self.cli(
            "claim",
            env={k: v for k, v in self.env.items() if k != "LEASE_RESOURCE"},
            expected=2,
        )
        missing = self.root / "typo"
        self.assertIn(
            "does not exist", self.cli("claim", "--lease-dir", str(missing), expected=3)
        )
        self.assertFalse(missing.exists())
        no_dir = {k: v for k, v in self.env.items() if k != "LEASE_DIR"}
        self.assertIn("outside Git", self.cli("claim", env=no_dir, expected=3))

    def test_worktrees_share_a_private_store(self):
        main, linked = self.root / "main tree", self.root / "linked tree"
        env = {k: v for k, v in self.env.items() if k != "LEASE_DIR"}

        def git(*args):
            subprocess.run(
                ["git", *args], cwd=self.root, env=env, capture_output=True, check=True
            )

        git("init", "-q", main)
        git(
            "-C",
            main,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        )
        git("-C", main, "worktree", "add", "-q", "--detach", linked)
        nested = linked / "build"
        nested.mkdir()

        def claim(i):
            return self.run_cli(
                "claim", cwd=nested if i % 2 else main, env=env, umask=0o022
            )

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(claim, range(8)))
        self.assertEqual(sorted(r.returncode for r in results), [0] + [1] * 7)
        token = next(r.stdout.strip() for r in results if r.returncode == 0)
        git("-C", main, "clean", "-fdx")
        self.cli("check", "--token", token, cwd=nested, env=env)
        store = (main / ".git" / "lease-tool").resolve()
        self.assertEqual(store.stat().st_mode & 0o777, 0o700)
        self.assertIn(
            f"path={store / 'leases.sqlite3'}", self.cli("status", cwd=nested, env=env)
        )

    def test_shared_store_permissions(self):
        self.store.chmod(0o2770)
        self.cli("status", umask=0o002)
        self.assertEqual(self.store.stat().st_mode & 0o7777, 0o2770)
        self.assertEqual((self.store / "leases.sqlite3").stat().st_mode & 0o777, 0o664)

    def test_unrecognized_database(self):
        database = self.store / "leases.sqlite3"
        database.write_bytes(b"invalid database")
        self.cli("status", expected=3)
        database.unlink()
        self.cli("status")
        with self.database() as db:
            db.execute("PRAGMA user_version = 2")
        self.assertIn("version 2", self.cli("status", expected=3))
        with self.database() as db:
            db.execute("PRAGMA user_version = 0")
        self.assertIn("version 0", self.cli("status", expected=3))


if __name__ == "__main__":
    unittest.main()
