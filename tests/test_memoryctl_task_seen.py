from __future__ import annotations

import contextlib
import os
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MEMORYCTL = ROOT / "scripts" / "memoryctl"
if str(MEMORYCTL.parent) not in sys.path:
    sys.path.insert(0, str(MEMORYCTL.parent))

import agent_memory_observability as observability
from state_fixture import initialize_full_state


class MemoryctlTaskSeenTests(unittest.TestCase):
    @staticmethod
    def sessionless_environment() -> dict[str, str]:
        environment = os.environ.copy()
        for key in (
            "AGENT_MEMORY_TASK_ID",
            "AGENT_MEMORY_SESSION_ID",
            "CODEX_THREAD_ID",
            "CLAUDE_SESSION_ID",
            "CLAUDE_CODE_SESSION_ID",
            "MEMORY_ACTOR",
        ):
            environment.pop(key, None)
        environment.update(
            {
                "AGENT_MEMORY_CONFIG_FILE": os.environ["AGENT_MEMORY_TEST_CONFIG_FILE"],
                "AGENT_MEMORY_ROOT": os.environ["AGENT_MEMORY_TEST_ROOT"],
                "AGENT_MEMORY_GIT_ROOT": os.environ["AGENT_MEMORY_TEST_ROOT"],
                "AGENT_MEMORY_STATE_DB": os.environ["AGENT_MEMORY_TEST_STATE_DB"],
            }
        )
        return environment

    def pending_command(self, environment: dict[str, str], *, actor: str = "codex", extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        self.assertEqual(os.environ.get("AGENT_MEMORY_TEST_ISOLATED"), "1")
        return subprocess.run(
            [str(MEMORYCTL), "--actor", actor, "observe", *extra, "pending", "--limit", "2", "--json"],
            cwd=ROOT, env=environment, text=True, capture_output=True, check=False,
        )

    def event_count(self) -> int:
        with contextlib.closing(sqlite3.connect(os.environ["AGENT_MEMORY_TEST_STATE_DB"])) as connection:
            return int(connection.execute("SELECT COUNT(*) FROM memory_use_events").fetchone()[0])

    def test_pending_without_stable_identity_is_unavailable_without_denominator(self) -> None:
        for identity in ("", "memoryctl-invocation-fixture"):
            with self.subTest(identity=identity):
                environment = self.sessionless_environment()
                if identity:
                    environment["AGENT_MEMORY_TASK_ID"] = identity
                before = self.event_count()
                completed = self.pending_command(environment)
                self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
                payload = json.loads(completed.stdout)
                self.assertFalse(payload["available"])
                self.assertIsNone(payload["total"])
                self.assertEqual(payload["reason_code"], "CURRENT_TASK_ID_UNAVAILABLE")
                self.assertEqual(self.event_count(), before)

    def test_pending_host_identity_wins_and_read_does_not_create_task_seen(self) -> None:
        for actor, host_key in (("codex", "CODEX_THREAD_ID"), ("claude", "CLAUDE_SESSION_ID")):
            with self.subTest(actor=actor):
                environment = self.sessionless_environment()
                environment[host_key] = "pending-host-fixture-" + actor
                environment["AGENT_MEMORY_TASK_ID"] = "wrong-inherited-task"
                before = self.event_count()
                completed = self.pending_command(environment, actor=actor)
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                payload = json.loads(completed.stdout)
                self.assertTrue(payload["available"])
                self.assertEqual(payload["task_id"], observability.task_ref(environment[host_key], actor))
                self.assertNotIn(environment[host_key], completed.stdout)
                self.assertNotIn("wrong-inherited-task", completed.stdout)
                self.assertEqual(self.event_count(), before)

    def test_pending_explicit_task_environment_is_usable_without_host(self) -> None:
        environment = self.sessionless_environment()
        environment["AGENT_MEMORY_TASK_ID"] = "stable-task-fixture"
        before = self.event_count()
        completed = self.pending_command(environment)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["task_id"], observability.task_ref("stable-task-fixture", "codex"))
        self.assertEqual(self.event_count(), before)

    def test_pending_child_actor_override_is_rejected_before_observation(self) -> None:
        environment = self.sessionless_environment()
        environment["CODEX_THREAD_ID"] = "pending-safe-fixture"
        before = self.event_count()
        for options in (("--actor", "claude"), ("--actor=claude",), ("--act", "claude")):
            with self.subTest(options=options):
                completed = self.pending_command(environment, extra=options)
                self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
                self.assertIn("observe actor override is forbidden", completed.stderr)
        self.assertEqual(self.event_count(), before)

    def test_search_child_and_denominator_share_authoritative_host_identity(self) -> None:
        self.assertEqual(os.environ.get("AGENT_MEMORY_TEST_ISOLATED"), "1")
        environment = self.sessionless_environment()
        environment["CODEX_THREAD_ID"] = "search-authoritative-host-fixture"
        environment["AGENT_MEMORY_TASK_ID"] = "search-stale-task-override"
        completed = subprocess.run(
            [str(MEMORYCTL), "--actor", "codex", "search", "host identity fixture", "--semantic-mode", "off", "--json"],
            cwd=ROOT, env=environment, text=True, capture_output=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        expected = observability.task_ref(environment["CODEX_THREAD_ID"], "codex")
        stale = observability.task_ref(environment["AGENT_MEMORY_TASK_ID"], "codex")
        with contextlib.closing(sqlite3.connect(os.environ["AGENT_MEMORY_TEST_STATE_DB"])) as connection:
            events = connection.execute(
                "SELECT task_id,event_type FROM memory_use_events WHERE actor='codex' AND task_id IN (?,?)",
                (expected, stale),
            ).fetchall()
            search = connection.execute("SELECT task_id FROM memory_search_log WHERE actor='codex' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertTrue(events)
        self.assertEqual({row[0] for row in events}, {expected})
        self.assertTrue({"task_seen", "search_completed"}.issubset({row[1] for row in events}))
        self.assertEqual(search[0], expected)

    def test_first_task_call_is_idempotently_observed(self) -> None:
        self.assertEqual(
            os.environ.get("AGENT_MEMORY_TEST_ISOLATED"),
            "1",
            "run tests through scripts/run_tests_isolated.py",
        )
        state_db = Path(os.environ["AGENT_MEMORY_TEST_STATE_DB"])
        test_root = os.environ["AGENT_MEMORY_TEST_ROOT"]
        child_env = os.environ.copy()
        child_env.update(
            {
                "AGENT_MEMORY_CONFIG_FILE": os.environ["AGENT_MEMORY_TEST_CONFIG_FILE"],
                "AGENT_MEMORY_ROOT": test_root,
                "AGENT_MEMORY_GIT_ROOT": test_root,
                "AGENT_MEMORY_STATE_DB": str(state_db),
                "AGENT_MEMORY_SESSION_ID": "memoryctl-task-seen-fixture",
            }
        )
        for _ in range(2):
            completed = subprocess.run(
                [str(MEMORYCTL), "observe", "current", "--json"],
                cwd=ROOT,
                env=child_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            payload = json.loads(completed.stdout)
            self.assertTrue(payload.get("enabled"), payload)
            self.assertTrue(payload.get("task_available"), payload)
        diagnostic = subprocess.run(
            [str(MEMORYCTL), "observe", "outcome", "--value", "success", "--json"],
            cwd=ROOT,
            env=child_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(diagnostic.returncode, 0, diagnostic.stdout + diagnostic.stderr)
        task_id = observability.task_ref("memoryctl-task-seen-fixture", "codex")
        with contextlib.closing(sqlite3.connect(state_db)) as connection:
            count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM memory_use_events "
                    "WHERE event_type='task_seen' AND source='tool_observed' "
                    "AND actor='codex' AND task_id=?",
                    (task_id,),
                ).fetchone()[0]
            )
        self.assertEqual(count, 1)

    def test_sessionless_human_and_migration_searches_get_complete_denominators(self) -> None:
        self.assertEqual(os.environ.get("AGENT_MEMORY_TEST_ISOLATED"), "1")
        source_config = Path(os.environ["AGENT_MEMORY_TEST_CONFIG_FILE"])
        with tempfile.TemporaryDirectory() as temporary:
            private_root = Path(temporary).resolve()
            state_db = private_root / "state.sqlite"
            config = private_root / "agent-memory.toml"
            initialize_full_state(state_db)
            config_text = source_config.read_text(encoding="utf-8")
            config_text, count = re.subn(
                r'(?m)^state_db\s*=\s*[^\r\n]+$',
                f'state_db = "{state_db.as_posix()}"',
                config_text,
                count=1,
            )
            self.assertEqual(count, 1)
            config.write_text(config_text, encoding="utf-8")
            if os.name == "posix":
                state_db.chmod(0o600)
                config.chmod(0o600)
            child_env = self.sessionless_environment()
            child_env["AGENT_MEMORY_CONFIG_FILE"] = str(config)
            child_env["AGENT_MEMORY_STATE_DB"] = str(state_db)
            for actor in ("human", "migration"):
                completed = subprocess.run(
                    [
                        str(MEMORYCTL),
                        "--actor",
                        actor,
                        "search",
                        "sessionless denominator fixture",
                        "--semantic-mode",
                        "off",
                        "--json",
                    ],
                    cwd=ROOT,
                    env=child_env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

            with contextlib.closing(sqlite3.connect(state_db)) as connection:
                connection.row_factory = sqlite3.Row
                rows = connection.execute(
                    "SELECT actor, task_id, query, used_paths FROM memory_search_log "
                    "WHERE actor IN ('human','migration') ORDER BY id DESC LIMIT 2"
                ).fetchall()
                self.assertEqual({str(row["actor"]) for row in rows}, {"human", "migration"})
                for row in rows:
                    actor = str(row["actor"])
                    task_id = str(row["task_id"] or "")
                    self.assertRegex(task_id, r"^[0-9a-f]{64}$")
                    self.assertEqual(str(row["query"] or ""), "")
                    self.assertEqual(str(row["used_paths"] or ""), "")
                    event_types = {
                        str(event[0])
                        for event in connection.execute(
                            "SELECT event_type FROM memory_use_events "
                            "WHERE actor=? AND task_id=?",
                            (actor, task_id),
                        )
                    }
                    self.assertIn("task_seen", event_types)
                    self.assertIn("search_completed", event_types)


if __name__ == "__main__":
    unittest.main()
