#!/usr/bin/env python3
"""Tests for agent-memory/scripts/memw.py.

They run memw.py against a scripted stand-in for `memoryctl` and a throwaway Git vault,
so nothing here touches the real Runtime or the real memory vault.
"""
import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
MEMW_PATH = SKILL_DIR / "scripts" / "memw.py"

spec = importlib.util.spec_from_file_location("memw", MEMW_PATH)
memw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(memw)

# A stand-in for memoryctl. plan.json maps a call ("prepare", "apply", "list", "observe:pending",
# "retrieve", "closeout", ...) to a queue of responses; the last one in a queue repeats, and a call
# with no queue gets a successful default. Every call is appended to calls.jsonl.
FAKE_MEMORYCTL = r'''#!/usr/bin/env python3
import hashlib, json, os, sys

root = os.environ["FAKE_DIR"]
vault = os.environ["AGENT_MEMORY_VAULT_ROOT"]
plan_path, state_path = os.path.join(root, "plan.json"), os.path.join(root, "state.json")
plan = json.load(open(plan_path, encoding="utf-8")) if os.path.exists(plan_path) else {}
state = json.load(open(state_path, encoding="utf-8")) if os.path.exists(state_path) else {"prepared": 0, "read": 0, "last_sha": ""}
argv = sys.argv[1:]
actor, rest = argv[1], argv[2:]
payload = None
if rest[0] == "write":
    key = next(item for item in rest[1:] if item in ("read-target", "prepare", "apply", "cancel", "list", "status"))
    payload = json.load(sys.stdin)
elif rest[0] == "observe":
    key = "observe:" + rest[1]
else:
    key = rest[0]

def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def disk(relative):
    try:
        return open(os.path.join(vault, relative), encoding="utf-8").read()
    except OSError:
        return ""

def default():
    if key == "read-target":
        state["read"] += 1
        content = disk(payload["target_relative_path"])
        return {"ok": True, "exists": bool(content), "raw_sha256": sha(content) if content else None, "content": content,
                "generated_memory_id": "gen-mem-001", "read_token": "tok-%d" % state["read"]}
    if key == "prepare":
        return {"ok": True, "status": "prepared", "recommended_action": "UPDATE", "proposal_id": "@proposal",
                "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}
    if key == "apply":
        return {"ok": True, "receipt": {"outcome": "completed", "final_raw_sha256": "@sha", "git_commit": "abcdef123456"}}
    if key == "cancel":
        return {"ok": True, "status": "cancelled"}
    if key == "list":
        return {"ok": True, "items": []}
    if key == "observe:pending":
        return {"stdout": "ok=True\ntotal=0\nitems=[]\n"}
    if key.startswith("observe:"):
        return {"stdout": json.dumps({"ok": True, "event_id": 1})}
    if key == "retrieve":
        path = rest[rest.index("--file") + 1]
        return {"stdout": json.dumps({"ok": True, "results": [{"relative_path": path, "sha256": sha(disk(path)), "requires_live_verification": False}]})}
    return {"stdout": "ok\n"}

queue = plan.get(key) or []
if queue:
    response = queue[0]
    if len(queue) > 1:
        plan[key] = queue[1:]
        json.dump(plan, open(plan_path, "w", encoding="utf-8"), ensure_ascii=False)
    if key == "read-target" and response.get("ok"):
        state["read"] += 1
else:
    response = default()
if key == "prepare":
    state["prepared"] += 1
    state["last_sha"] = sha(payload["proposal_markdown"])

def fill(value):
    if isinstance(value, dict):
        return {name: fill(item) for name, item in value.items()}
    if isinstance(value, list):
        return [fill(item) for item in value]
    if value == "@sha":
        return sha(payload["proposal_markdown"])
    if value == "@lastsha":
        return state["last_sha"]
    if value == "@proposal":
        return "prop-%d" % state["prepared"]
    if value == "@disk":
        return disk(payload["target_relative_path"])
    return value

response = fill(response)
json.dump(state, open(state_path, "w", encoding="utf-8"))
with open(os.path.join(root, "calls.jsonl"), "a", encoding="utf-8") as log:
    seen_env = {k: os.environ[k] for k in ("AGENT_MEMORY_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID") if k in os.environ}
    log.write(json.dumps({"key": key, "actor": actor, "argv": rest, "payload": payload, "env": seen_env}, ensure_ascii=False) + "\n")
if "stdout" in response:
    sys.stdout.write(response["stdout"])
    sys.exit(response.get("rc", 0))
print(json.dumps(response, ensure_ascii=False))
'''

MAIN_ID = "a" * 64
PREF_ID = "b" * 64
FACT_ID = "c" * 64
MAIN = "项目/示例项目.md"
PREF = "用户记忆/偏好与边界.md"
FACT = "项目/示例项目事实-接口地址-2026-11-01.md"
VOLUME_1 = "项目/示例项目-历史记录-01.md"
VOLUME_2 = "项目/示例项目-历史记录-02.md"

MAIN_DOC = f"""---
memory_type: project
track: project
project_id: demo-proj
app_id: demo-app
risk_class: ordinary
verified_at: 2026-11-01
memory_id: {MAIN_ID}
related_workflows:
  - {VOLUME_1}
keywords:
  - 示例
---

# 示例项目

## 当前有效摘要

- 状态：示例项目用来演示写入助手，记录回放集、提示脚本和每日简报的位置与当前进度。
- 稳定路径：脚本在 `~/demo/tools/`，回放集在 `~/demo/replay/`，每日简报的操作手册在 `~/demo/RUNBOOK.md`。
- 下次优先看：“修法清单”。
- 已过时信息：无。

## 修法清单

- 旧的一条修法。

### 子节

- 子节里的内容。

## 还没做的

一段说明文字。
"""

PREF_DOC = f"""---
memory_type: user
track: user
project_id: global
app_id: codex
risk_class: ordinary
memory_id: {PREF_ID}
---

# 偏好与边界

## 当前有效摘要

- 状态：记录用户对回复方式、汇报格式和授权边界的长期偏好，各个 Agent 开工前按任务类型读取对应小节。

## 汇报

- 回复一律用中文。
"""

FACT_DOC = f"""---
memory_type: fact
project_id: demo-proj
app_id: demo-app
risk_class: action_sensitive
fact_key: demo-api-endpoint
memory_id: {FACT_ID}
---

# 接口地址

## 当前有效摘要

- 状态：接口地址是 example.invalid。
"""


def volume_doc(number, body_lines=4, covers=""):
    body = "\n".join(f"- 第 {index} 条经过。" for index in range(body_lines))
    covers = covers or f"示例项目的事件经过和验证结果，第 {number} 卷。"
    return f"""---
memory_type: project
track: project
project_id: demo-proj
app_id: demo-app
risk_class: ordinary
memory_id: {str(number) * 64}
---

# 示例项目 历史记录 0{number}

## 当前有效摘要

- 主文档是 项目/示例项目.md，当前有效事实回读主文档；本卷内容是事件发生后直接写入的记录。
- 收录：{covers}

## 2026-11-20：一次事故

{body}
"""


def comparison_text(relative, markdown):
    """What reconcile compares a summary with, for one document."""
    return f"{memw.doc_title(markdown)} {relative} {memw.doc_summary(markdown)}"


class Sandbox:
    """A throwaway Git vault plus the scripted memoryctl, and a way to run memw.py against them."""

    def __init__(self, test):
        if os.name == "nt":
            test.skipTest("Write Gateway wrapper sandbox requires POSIX runtime")
        self._tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.git_root = self.root / "repo"
        self.vault = self.git_root / "记忆"
        self.fake_dir = self.root / "fake"
        self.fake_dir.mkdir()
        fake = self.fake_dir / "memoryctl"
        fake.write_text(FAKE_MEMORYCTL, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root),
            "AGENT_MEMORY_MEMORYCTL": str(fake),
            "AGENT_MEMORY_VAULT_ROOT": str(self.vault),
            "AGENT_MEMORY_GIT_ROOT": str(self.git_root),
            "FAKE_DIR": str(self.fake_dir),
            "MEMW_WAIT_SCALE": "0",
            "AGENT_MEMORY_SESSION_ID": "sess-1",
        }
        for relative, text in ((MAIN, MAIN_DOC), (PREF, PREF_DOC), (FACT, FACT_DOC), (VOLUME_1, volume_doc(1))):
            self.write(relative, text)
        self.git("init", "-q")
        self.commit()

    def write(self, relative, text):
        path = self.vault / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.git_root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       check=True, capture_output=True)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fixture")

    def plan(self, **queues):
        (self.fake_dir / "plan.json").write_text(json.dumps({key.replace("__", ":").replace("_", "-") if key.startswith("read") else key.replace("__", ":"): value
                                                              for key, value in queues.items()}, ensure_ascii=False), encoding="utf-8")

    def run(self, *args, env=None, stdin=None):
        return subprocess.run(
            [sys.executable, str(MEMW_PATH), *args],
            env=dict(self.env, **(env or {})),
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def calls(self, key=None):
        log = self.fake_dir / "calls.jsonl"
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return [row for row in rows if key is None or row["key"] == key]

    def keys(self):
        return [row["key"] for row in self.calls()]


def note(box, *extra, target=MAIN, text="新的一条修法", env=None):
    return box.run("note", target, text, "--date", "2026-12-02", *extra, env=env)


class WriteTests(unittest.TestCase):
    def test_resolve_session_id_per_actor(self):
        env = {"ANTIGRAVITY_CONVERSATION_ID": "agy-uuid-123", "CODEX_THREAD_ID": "codex-thread-456",
               "CLAUDE_SESSION_ID": "claude-native-321", "AGENT_MEMORY_SESSION_ID": "claude-sess-789"}
        self.assertEqual(memw.resolve_session_id("antigravity", env), "agy-uuid-123")
        self.assertEqual(memw.resolve_session_id("claude", env), "claude-sess-789")
        self.assertEqual(memw.resolve_session_id("codex", env), "codex-thread-456")
        # Claude falls back to CLAUDE_SESSION_ID / CLAUDE_CODE_SESSION_ID, never to CODEX_THREAD_ID or ANTIGRAVITY_CONVERSATION_ID.
        self.assertEqual(memw.resolve_session_id("claude", {"CLAUDE_SESSION_ID": "claude-native-321", "CODEX_THREAD_ID": "codex-outer"}), "claude-native-321")
        self.assertEqual(memw.resolve_session_id("claude", {"CLAUDE_CODE_SESSION_ID": "claude-code-654"}), "claude-code-654")
        self.assertEqual(memw.resolve_session_id("claude", {"CODEX_THREAD_ID": "codex-outer", "ANTIGRAVITY_CONVERSATION_ID": "agy-outer"}), "session")
        self.assertEqual(memw.resolve_session_id("antigravity", {"ANTIGRAVITY_CONVERSATION_ID": "agy-only"}), "agy-only")

    def test_actor_env_isolates_child_memoryctl_session_from_outer_host_leakage(self):
        box = Sandbox(self)
        proc = self.write_new_file(box, AGENT_MEMORY_SESSION_ID="outer-claude-sess", CLAUDE_SESSION_ID="outer-claude-native",
                                   CODEX_THREAD_ID="outer-codex-thread", ANTIGRAVITY_CONVERSATION_ID="00000000-0000-4000-8000-000000000001")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for row in box.calls():
            self.assertEqual(row["env"].get("AGENT_MEMORY_SESSION_ID"), "00000000-0000-4000-8000-000000000001")
            self.assertEqual(row["env"].get("ANTIGRAVITY_CONVERSATION_ID"), "00000000-0000-4000-8000-000000000001")
            self.assertNotIn("CLAUDE_SESSION_ID", row["env"])
            self.assertNotIn("CODEX_THREAD_ID", row["env"])

    @unittest.skipIf(os.name == "nt", "POSIX PATH separator test")
    def test_actor_env_places_macos_clt_git_before_usr_bin_without_shadowing_prefix_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            clt = Path(tmp) / "clt-bin"
            clt.mkdir()
            (clt / "git").write_text("#!/bin/sh\n", encoding="utf-8")
            (clt / "git").chmod(0o755)
            old_clt = memw.MACOS_CLT_BIN
            memw.MACOS_CLT_BIN = str(clt)
            try:
                out = memw.actor_env("antigravity", {"PATH": "/usr/bin:/bin", "ANTIGRAVITY_CONVERSATION_ID": "c1"}, platform="darwin")
                self.assertEqual(out["PATH"], f"{clt}:/usr/bin:/bin")
                pybin = Path(tmp) / "uv-bin"
                pybin.mkdir()
                ordered = memw.actor_env("antigravity", {"PATH": f"{pybin}:/usr/bin:/bin"}, platform="darwin")
                self.assertEqual(ordered["PATH"], f"{pybin}:{clt}:/usr/bin:/bin")
                custom = Path(tmp) / "custom-bin"
                custom.mkdir()
                (custom / "git").write_text("#!/bin/sh\n", encoding="utf-8")
                (custom / "git").chmod(0o755)
                kept = memw.actor_env("antigravity", {"PATH": f"{custom}:/usr/bin"}, platform="darwin")
                self.assertEqual(kept["PATH"], f"{custom}:/usr/bin")
            finally:
                memw.MACOS_CLT_BIN = old_clt

    def write_new_file(self, box, **env):
        proposal = box.root / "proposal.md"
        proposal.write_text("---\nmemory_id: {{MEMORY_ID}}\n---\n\n# Test\n", encoding="utf-8")
        return box.run("write", "项目/example.md", "--actor", "antigravity", "--app-id", "agent-memory", "--project-id", "test-proj",
                       "--proposal", str(proposal), "--summary", "test summary", "--source-class", "local_verified",
                       "--kind", "inference", "--asserted-by", "antigravity", "--evidence", "test:1", "--slug", "test-slug", env=env)

    def test_new_file_fills_memory_id_and_binds_confirmation_to_the_antigravity_session(self):
        box = Sandbox(self)
        proc = self.write_new_file(box, ANTIGRAVITY_CONVERSATION_ID="00000000-0000-4000-8000-000000000001")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "apply"])
        apply = box.calls("apply")[0]["payload"]
        self.assertIn("memory_id: gen-mem-001", apply["proposal_markdown"])
        self.assertEqual(apply["confirmation_reference"], "task:00000000-0000-4000-8000-000000000001:test-slug")
        self.assertEqual(apply["confirmed_by"], "antigravity")

    def test_stale_read_token_is_read_again_and_prepared_again(self):
        box = Sandbox(self)
        box.plan(prepare=[{"ok": False, "status": "blocked", "reason_code": "STALE_READ_TOKEN"},
                          {"ok": True, "status": "prepared", "recommended_action": "ADD", "proposal_id": "@proposal",
                           "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}])
        proc = self.write_new_file(box)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual([(row["key"], (row["payload"] or {}).get("read_token")) for row in box.calls()],
                         [("read-target", None), ("prepare", "tok-1"), ("read-target", None), ("prepare", "tok-2"), ("apply", None)])

    def test_existing_document_needs_neither_scope_nor_summary(self):
        box = Sandbox(self)
        ops = box.root / "ops.json"
        ops.write_text(json.dumps([{"op": "append", "text": "\n## 新节\n\n- 一条。\n"}]), encoding="utf-8")
        proc = box.run("write", MAIN, "--ops", str(ops), "--source-class", "local_verified", "--kind", "inference",
                       "--asserted-by", "claude", "--evidence", "test:3", "--slug", "auto-scope")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        prepare = box.calls("prepare")[0]["payload"]
        self.assertEqual((prepare["app_id"], prepare["project_id"]), ("demo-app", "demo-proj"))
        self.assertTrue(prepare["summary"].startswith("示例项目："))

    def test_write_dry_run_shows_the_diff_and_prepares_nothing(self):
        box = Sandbox(self)
        ops = box.root / "ops.json"
        ops.write_text(json.dumps([{"op": "replace", "old": "- 旧的一条修法。", "new": "- 改过的一条修法。"}]), encoding="utf-8")
        proc = box.run("write", MAIN, "--ops", str(ops), "--source-class", "local_verified", "--kind", "inference",
                       "--asserted-by", "claude", "--evidence", "test:4", "--slug", "preview", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("+- 改过的一条修法。", proc.stdout)
        self.assertEqual(box.keys(), ["read-target"])

    def test_new_document_without_summary_is_refused_before_prepare(self):
        box = Sandbox(self)
        proposal = box.root / "proposal.md"
        proposal.write_text("# New\n", encoding="utf-8")
        proc = box.run("write", "项目/新文档.md", "--app-id", "demo-app", "--project-id", "demo-proj", "--proposal", str(proposal),
                       "--source-class", "local_verified", "--kind", "inference", "--asserted-by", "claude", "--evidence", "t", "--slug", "s")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--summary", proc.stderr)
        self.assertEqual(box.keys(), ["read-target"])


class NotePlacementTests(unittest.TestCase):
    def test_bullet_lands_at_the_end_of_the_sections_own_text_with_scope_and_source_filled_in(self):
        box = Sandbox(self)
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"note: 已写入 {MAIN} §修法清单", proc.stdout)
        prepare = box.calls("prepare")[0]["payload"]
        self.assertIn("- 旧的一条修法。\n- 新的一条修法（2026-12-02）\n\n### 子节", prepare["proposal_markdown"])
        self.assertEqual(prepare["proposal_markdown"].replace("- 新的一条修法（2026-12-02）\n", ""), MAIN_DOC)
        self.assertEqual((prepare["app_id"], prepare["project_id"]), ("demo-app", "demo-proj"))
        self.assertEqual((prepare["source_class"], prepare["knowledge_kind"], prepare["asserted_by"]), ("local_verified", "inference", "claude"))
        apply = box.calls("apply")[0]["payload"]
        self.assertTrue(apply["confirmation_reference"].startswith("task:sess-1:note-"))
        self.assertEqual(apply["confirmed_by"], "claude")
        self.assertEqual(prepare["evidence_ref"], apply["confirmation_reference"])

    def test_generated_summary_lands_in_the_update_band_of_the_reconcile_test(self):
        box = Sandbox(self)
        self.assertEqual(note(box, "--section", "修法清单").returncode, 0)
        summary = box.calls("prepare")[0]["payload"]["summary"]
        comparison = f"示例项目 {MAIN} {memw.doc_summary(MAIN_DOC)}"
        self.assertGreaterEqual(memw.coverage(summary, comparison), 0.60)
        self.assertLessEqual(memw.coverage(summary, comparison), 0.86)
        self.assertIn("新的一条修法", summary)

    def test_top_line_goes_above_the_closing_summary_lines_and_verified_sets_the_date(self):
        box = Sandbox(self)
        proc = note(box, "--section", "修法清单", "--top", "修法清单新增一条", "--verified")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        proposal = box.calls("prepare")[0]["payload"]["proposal_markdown"]
        self.assertIn("`~/demo/RUNBOOK.md`。\n- 修法清单新增一条（2026-12-02）\n- 下次优先看：", proposal)
        self.assertIn("\nverified_at: 2026-12-02\n", proposal)
        self.assertNotIn("verified_at: 2026-11-01", proposal)

    def test_a_section_that_holds_a_paragraph_gets_the_bullet_as_a_new_block(self):
        box = Sandbox(self)
        self.assertEqual(note(box, "--section", "还没做的").returncode, 0)
        self.assertTrue(box.calls("prepare")[0]["payload"]["proposal_markdown"].endswith("一段说明文字。\n\n- 新的一条修法（2026-12-02）\n"))

    def test_new_section_is_appended_and_a_dated_sentence_keeps_its_own_date(self):
        box = Sandbox(self)
        proc = note(box, "--new-section", "第二轮结果", text="2026-11-30 复测通过")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(box.calls("prepare")[0]["payload"]["proposal_markdown"].endswith("一段说明文字。\n\n## 第二轮结果\n\n- 2026-11-30 复测通过\n"))

    def test_the_users_own_words_under_user_memory_are_a_user_preference_with_an_empty_project(self):
        box = Sandbox(self)
        proc = note(box, "--section", "汇报", "--user", target=PREF, text="表格里不要缩写")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        prepare = box.calls("prepare")[0]["payload"]
        self.assertEqual((prepare["app_id"], prepare["project_id"]), ("codex", ""))
        self.assertEqual((prepare["source_class"], prepare["knowledge_kind"], prepare["asserted_by"]), ("user_direct", "preference", "user"))
        self.assertEqual(box.calls("apply")[0]["payload"]["confirmed_by"], "claude")

    def test_dry_run_shows_the_diff_and_prepares_nothing(self):
        box = Sandbox(self)
        proc = note(box, "--section", "修法清单", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("+- 新的一条修法（2026-12-02）", proc.stdout)
        self.assertEqual(box.keys(), ["read-target"])


class CheckModeTests(unittest.TestCase):
    """--check runs the real prepare with a 15-minute hold and cancels it at once: nothing is written."""

    def test_check_prepares_with_a_short_hold_then_cancels_and_applies_nothing(self):
        box = Sandbox(self)
        proc = note(box, "--section", "修法清单", "--check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "cancel"])
        self.assertEqual(box.calls("prepare")[0]["payload"]["ttl_hours"], 0.25)
        self.assertEqual(box.calls("cancel")[0]["payload"]["proposal_id"], "prop-1")
        check = json.loads(next(line for line in proc.stdout.splitlines() if line.startswith("check: {"))[len("check: "):])
        self.assertEqual((check["would"], check["decision"], check["cancel"]), ("write", "UPDATE", "cancelled"))
        self.assertIn(f"会写入 {MAIN} §修法清单", proc.stdout)
        self.assertEqual((box.vault / MAIN).read_text(encoding="utf-8"), MAIN_DOC)

    def test_a_real_write_has_no_hold_on_its_proposal(self):
        box = Sandbox(self)
        self.assertEqual(note(box, "--section", "修法清单").returncode, 0)
        self.assertNotIn("ttl_hours", box.calls("prepare")[0]["payload"])

    def test_check_reports_a_refusal_with_the_same_exit_code_as_a_real_write(self):
        box = Sandbox(self)
        box.plan(prepare=[{"ok": False, "status": "blocked", "reason_code": "UNTRUSTED_SOURCE_REQUIRES_VERIFICATION"}])
        proc = note(box, "--section", "修法清单", "--check", "--source-class", "external_untrusted")
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("UNTRUSTED_SOURCE_REQUIRES_VERIFICATION", proc.stdout)
        self.assertEqual(box.calls("prepare")[0]["payload"]["source_class"], "external_untrusted")
        self.assertNotIn("apply", box.keys())
        self.assertNotIn("check: {", proc.stdout)

    def test_check_cancels_a_judged_duplicate_and_tries_another_summary_like_a_real_write(self):
        box = Sandbox(self)
        box.plan(prepare=[{"ok": True, "status": "prepared", "recommended_action": "NOOP", "proposal_id": "@proposal",
                           "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7},
                          {"ok": True, "status": "prepared", "recommended_action": "UPDATE", "proposal_id": "@proposal",
                           "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 8}])
        proc = note(box, "--section", "修法清单", "--check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual([call["payload"]["proposal_id"] for call in box.calls("cancel")], ["prop-1", "prop-2"])
        self.assertNotIn("apply", box.keys())

    def test_check_skips_a_target_with_an_unbacked_manual_edit(self):
        box = Sandbox(self)
        box.write(MAIN, MAIN_DOC + "\n用户在 Obsidian 里手写的一行。\n")
        self.assertEqual(note(box, "--section", "修法清单", "--check").returncode, 5)
        self.assertEqual(box.keys(), [])

    def test_write_check_runs_ops_through_prepare_and_cancels(self):
        box = Sandbox(self)
        ops = box.root / "ops.json"
        ops.write_text(json.dumps([{"op": "replace", "old": "- 旧的一条修法。", "new": "- 改过的修法。"}], ensure_ascii=False), encoding="utf-8")
        proc = box.run("write", MAIN, "--ops", str(ops), "--source-class", "local_verified", "--kind", "inference",
                       "--asserted-by", "claude", "--evidence", "task:x", "--slug", "t", "--check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "cancel"])
        self.assertIn("提案已撤回", proc.stdout)

    def test_check_and_dry_run_cannot_be_combined(self):
        box = Sandbox(self)
        self.assertEqual(note(box, "--section", "修法清单", "--check", "--dry-run").returncode, 2)
        self.assertEqual(box.keys(), [])

    def test_the_users_own_words_cannot_also_claim_another_source(self):
        box = Sandbox(self)
        proc = note(box, "--section", "汇报", "--user", "--source-class", "external_untrusted", target=PREF)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(box.keys(), [])


class NoteRefusalTests(unittest.TestCase):
    def test_unknown_section_lists_the_real_ones_and_prepares_nothing(self):
        box = Sandbox(self)
        proc = note(box, "--section", "不存在的小节")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("## 修法清单", proc.stderr)
        self.assertIn("### 子节", proc.stderr)
        self.assertEqual(box.keys(), ["read-target"])

    def test_missing_section_argument_lists_the_sections(self):
        box = Sandbox(self)
        proc = note(box)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--section", proc.stderr)
        self.assertIn("## 还没做的", proc.stderr)

    def test_target_with_an_uncommitted_manual_edit_is_skipped_without_touching_the_gateway(self):
        box = Sandbox(self)
        box.write(MAIN, MAIN_DOC + "\n用户在 Obsidian 里手写的一行。\n")
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 5)
        self.assertIn("没有写入", proc.stdout)
        self.assertEqual(box.keys(), [])

    def test_one_fact_per_file_record_is_never_edited_in_place(self):
        box = Sandbox(self)
        proc = note(box, "--section", "当前有效摘要", target=FACT)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("不能原地改", proc.stderr)
        self.assertEqual(box.keys(), ["read-target"])

    def test_history_goes_to_the_newest_volume_under_todays_heading(self):
        box = Sandbox(self)
        box.write(VOLUME_2, volume_doc(2))  # on disk but not yet listed in the main document's frontmatter
        box.commit()
        proc = note(box, "--history", text="夜班空跑第一天，预览 3 条")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        prepare = box.calls("prepare")[0]["payload"]
        self.assertEqual(prepare["target_relative_path"], VOLUME_2)
        self.assertTrue(prepare["proposal_markdown"].endswith("\n## 2026-12-02 记录\n\n- 夜班空跑第一天，预览 3 条（2026-12-02）\n"))

    def test_second_history_note_of_the_day_joins_the_existing_heading(self):
        box = Sandbox(self)
        box.write(VOLUME_1, volume_doc(1) + "\n## 2026-12-02 记录\n\n- 第一条。\n")
        box.commit()
        self.assertEqual(note(box, "--history", text="第二条").returncode, 0)
        self.assertTrue(box.calls("prepare")[0]["payload"]["proposal_markdown"].endswith("- 第一条。\n- 第二条（2026-12-02）\n"))

    def test_full_history_volume_is_refused_and_nothing_is_written(self):
        box = Sandbox(self)
        box.write(VOLUME_1, volume_doc(1, body_lines=130))
        box.commit()
        proc = note(box, "--history", text="再记一条")
        self.assertEqual(proc.returncode, 6)
        self.assertIn("开下一卷", proc.stderr)
        self.assertEqual(box.keys(), ["read-target"])

    def test_document_without_any_history_volume_says_so(self):
        box = Sandbox(self)
        proc = note(box, "--history", target=PREF, text="一条经过")
        self.assertEqual(proc.returncode, 6)
        self.assertEqual(box.keys(), [])


class NoteRecoveryTests(unittest.TestCase):
    def test_busy_write_lock_at_prepare_is_waited_out(self):
        box = Sandbox(self)
        box.plan(prepare=[{"ok": False, "status": "blocked", "reason_code": "WRITE_LOCK_TIMEOUT", "retryable": True},
                          {"ok": True, "status": "prepared", "recommended_action": "UPDATE", "proposal_id": "@proposal",
                           "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "read-target", "prepare", "apply"])
        self.assertIn("--lock-timeout", box.calls("prepare")[0]["argv"])

    def test_lock_that_never_frees_gives_up_with_the_gateways_reason(self):
        box = Sandbox(self)
        box.plan(prepare=[{"ok": False, "status": "blocked", "reason_code": "WRITE_LOCK_TIMEOUT", "retryable": True}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(len(box.calls("prepare")), memw.MAX_ATTEMPTS)
        self.assertEqual(box.calls("apply"), [])
        self.assertIn("WRITE_LOCK_TIMEOUT", proc.stdout)

    def test_apply_that_wrote_but_did_not_close_out_gets_one_closeout_and_then_counts_as_done(self):
        box = Sandbox(self)
        box.plan(apply=[{"ok": False, "stage": "apply", "reason_code": "CLOSEOUT_FAILED", "retryable": True}],
                 list=[{"ok": True, "items": [{"proposal_id": "prop-1", "intent_status": "validated", "recovery_action": "resume_closeout", "target_state": "final"}]},
                       {"ok": True, "items": [{"proposal_id": "prop-1", "intent_status": "completed", "receipt_verified": True, "recovery_action": "mark_succeeded",
                                               "final_raw_sha256": "@lastsha", "receipt": {"git_commit": "feedc0de1234"}}]}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "apply", "list", "closeout", "list"])
        closeout = box.calls("closeout")[0]["argv"]
        self.assertEqual(closeout[closeout.index("--zvec-timeout") + 1], str(memw.RESUME_ZVEC_TIMEOUT))
        self.assertIn('"matches_proposal": true', proc.stdout)
        self.assertEqual(len(box.calls("prepare")), 1)

    def test_closeout_that_still_fails_stops_without_writing_a_second_time(self):
        box = Sandbox(self)
        stuck = {"ok": True, "items": [{"proposal_id": "prop-1", "intent_status": "validated", "recovery_action": "resume_closeout", "target_state": "final",
                                        "lease_expires_at": "2026-12-02T15:24:11+00:00"}]}
        box.plan(apply=[{"ok": False, "reason_code": "CLOSEOUT_FAILED", "retryable": True}], list=[stuck],
                 closeout=[{"stdout": "GENERATED_INDEX_OTHER_SESSION_DIRTY\n", "rc": 1}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(len(box.calls("closeout")), 1)
        self.assertEqual(len(box.calls("prepare")), 1)
        self.assertIn("GENERATED_INDEX_OTHER_SESSION_DIRTY", proc.stderr)
        # The stop message says how long the lease lasts and what to run before it ends.
        self.assertIn(memw.local_time("2026-12-02T15:24:11+00:00"), proc.stderr)
        self.assertIn(f"closeout --zvec-timeout {memw.RESUME_ZVEC_TIMEOUT}", proc.stderr)

    def test_apply_blocked_before_writing_cancels_its_proposal_and_runs_the_write_again(self):
        box = Sandbox(self)
        pending = {"proposal_id": "prop-1", "intent_status": "prepared", "recovery_action": "manual_continue_or_cancel", "target_state": "base"}
        box.plan(apply=[{"ok": False, "reason_code": "WRITE_LOCK_TIMEOUT", "retryable": True},
                        {"ok": True, "receipt": {"outcome": "completed", "final_raw_sha256": "@sha", "git_commit": "abcdef123456"}}],
                 list=[{"ok": True, "items": [pending]}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "apply", "list", "cancel", "read-target", "prepare", "apply"])
        self.assertEqual(box.calls("cancel")[0]["payload"]["proposal_id"], "prop-1")
        self.assertEqual(box.calls("apply")[1]["payload"]["proposal_id"], "prop-2")

    def test_proposal_closed_by_another_sessions_pending_closeout_is_submitted_again(self):
        box = Sandbox(self)
        box.plan(apply=[{"ok": False, "reason_code": "OTHER_SESSION_CLOSEOUT_PENDING", "retryable": True},
                        {"ok": True, "receipt": {"outcome": "completed", "final_raw_sha256": "@sha", "git_commit": "abcdef123456"}}],
                 list=[{"ok": True, "items": [{"proposal_id": "prop-1", "intent_status": "cancelled", "recovery_action": "mark_terminal", "target_state": "base"}]}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.calls("cancel"), [])
        self.assertEqual(len(box.calls("apply")), 2)

    def test_target_changed_by_someone_else_before_apply_stops_and_cancels_nothing(self):
        box = Sandbox(self)
        box.plan(apply=[{"ok": False, "reason_code": "TARGET_CHANGED_AFTER_CLAIM", "retryable": True}],
                 list=[{"ok": True, "items": [{"proposal_id": "prop-1", "intent_status": "prepared", "recovery_action": "manual_recovery", "target_state": "other"}]}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(box.calls("cancel"), [])
        self.assertEqual(len(box.calls("prepare")), 1)
        self.assertIn("manual_recovery", proc.stderr)

    def test_summary_judged_noop_is_cancelled_and_rebuilt_with_less_overlap(self):
        box = Sandbox(self)
        prepared = {"ok": True, "status": "prepared", "proposal_id": "@proposal", "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}
        box.plan(prepare=[dict(prepared, recommended_action="NOOP"), dict(prepared, recommended_action="UPDATE")])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "cancel", "read-target", "prepare", "apply"])
        first, second = [row["payload"]["summary"] for row in box.calls("prepare")]
        comparison = f"示例项目 {MAIN} {memw.doc_summary(MAIN_DOC)}"
        self.assertLess(memw.coverage(second, comparison), memw.coverage(first, comparison))

    def test_summary_rejected_three_times_stops_with_the_proposal_cancelled(self):
        box = Sandbox(self)
        box.plan(prepare=[{"ok": True, "status": "prepared", "recommended_action": "MERGE_REQUIRED", "proposal_id": "@proposal",
                           "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(len(box.calls("prepare")), 3)
        self.assertEqual(len(box.calls("cancel")), 3)
        self.assertEqual(box.calls("apply"), [])

    def test_leftover_proposal_of_this_session_on_the_same_target_is_cancelled_first(self):
        box = Sandbox(self)
        leftover = {"proposal_id": "old-1", "target_relative_path": MAIN, "intent_status": "prepared", "recovery_action": "manual_continue_or_cancel",
                    "target_state": "base", "fencing_token": 3, "proposal_raw_sha256": "x", "proposal_canonical_sha256": "x"}
        box.plan(prepare=[{"ok": False, "status": "blocked", "reason_code": "ACTIVE_TARGET_CONFLICT", "retryable": True},
                          {"ok": True, "status": "prepared", "recommended_action": "UPDATE", "proposal_id": "@proposal",
                           "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}],
                 list=[{"ok": True, "items": [leftover]}])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.calls("cancel")[0]["payload"]["proposal_id"], "old-1")
        self.assertEqual(box.keys()[-1], "apply")


class SummaryRivalTests(unittest.TestCase):
    PREPARED = {"ok": True, "status": "prepared", "recommended_action": "UPDATE", "proposal_id": "@proposal",
                "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}

    def test_summary_for_an_older_history_volume_quotes_what_the_other_volumes_lack(self):
        box = Sandbox(self)
        first = volume_doc(1, covers="并发互锁和五笔卡单销账的经过、误导性报错和证据位置。")
        second = volume_doc(2, covers="写入助手升级各步的执行情况和三端验证结果。")
        box.write(VOLUME_1, first)
        box.write(VOLUME_2, second)
        box.commit()
        ops = box.root / "ops.json"
        ops.write_text(json.dumps([{"op": "replace", "old": "本卷内容是事件发生后直接写入的记录。", "new": "本卷已满，新的记录写 02 卷。"}]), encoding="utf-8")
        proc = box.run("write", VOLUME_1, "--ops", str(ops), "--source-class", "local_verified", "--kind", "inference",
                       "--asserted-by", "claude", "--evidence", "test:5", "--slug", "seal-volume")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        summary = box.calls("prepare")[0]["payload"]["summary"]
        own = memw.coverage(summary, comparison_text(VOLUME_1, first))
        other = memw.coverage(summary, comparison_text(VOLUME_2, second))
        self.assertGreaterEqual(own, 0.60)
        self.assertLessEqual(own, 0.86)
        self.assertGreaterEqual(own - other, 0.25, summary)
        self.assertIn("并发互锁", summary)

    def test_when_reconcile_prefers_foreign_document_memw_stops_and_cancels_without_retrying(self):
        box = Sandbox(self)
        rival_path = "项目/示例项目-机制细则.md"
        rival = MAIN_DOC.replace(MAIN_ID, "d" * 64).replace("# 示例项目\n", "# 示例项目 机制细则\n").replace(
            "- 稳定路径：脚本在 `~/demo/tools/`，回放集在 `~/demo/replay/`，每日简报的操作手册在 `~/demo/RUNBOOK.md`。", "- 稳定路径：见主文档。")
        box.write(rival_path, rival)
        box.commit()
        conflict = {"ok": True, "status": "merge_required", "recommended_action": "MERGE_REQUIRED", "reason_code": "TARGET_RECOMMENDATION_CONFLICT",
                    "target_relative_path": rival_path, "candidates": [{"relative_path": rival_path}, {"relative_path": MAIN}],
                    "proposal_id": "@proposal", "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}
        box.plan(prepare=[conflict, self.PREPARED])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "cancel"])
        self.assertIn("非同族文档", proc.stderr)
        self.assertIn(rival_path, proc.stderr)

        # Plain MERGE_REQUIRED pointing at a foreign target_relative_path also stops immediately.
        box2 = Sandbox(self)
        box2.write(rival_path, rival)
        box2.commit()
        plain_merge = dict(conflict, reason_code="MERGE_REQUIRED")
        box2.plan(prepare=[plain_merge, self.PREPARED])
        proc2 = note(box2, "--section", "修法清单")
        self.assertEqual(proc2.returncode, 3, proc2.stdout + proc2.stderr)
        self.assertEqual(box2.keys(), ["read-target", "prepare", "cancel"])

        # Same-target MERGE_REQUIRED still retries summary even when background search candidates include other vault docs.
        box3 = Sandbox(self)
        box3.write(rival_path, rival)
        box3.commit()
        same_target_merge = dict(conflict, reason_code="MERGE_REQUIRED", target_relative_path=MAIN,
                                 candidates=[{"relative_path": MAIN}, {"relative_path": rival_path}])
        box3.plan(prepare=[same_target_merge, self.PREPARED])
        proc3 = note(box3, "--section", "修法清单")
        self.assertEqual(proc3.returncode, 0, proc3.stdout + proc3.stderr)
        self.assertEqual(box3.keys(), ["read-target", "prepare", "cancel", "read-target", "prepare", "apply"])

    def test_when_reconcile_prefers_same_family_history_volume_summary_moves_to_unique_words(self):
        box = Sandbox(self)
        vol1 = MAIN_DOC.replace(MAIN_ID, "d" * 64).replace("# 示例项目\n", "# 示例项目 历史记录 01\n").replace(
            "- 稳定路径：脚本在 `~/demo/tools/`，回放集在 `~/demo/replay/`，每日简报的操作手册在 `~/demo/RUNBOOK.md`。", "- 稳定路径：见主文档。")
        box.write(VOLUME_1, vol1)
        box.commit()
        conflict = {"ok": True, "status": "merge_required", "recommended_action": "MERGE_REQUIRED", "reason_code": "TARGET_RECOMMENDATION_CONFLICT",
                    "target_relative_path": VOLUME_1, "candidates": [{"relative_path": VOLUME_1}, {"relative_path": MAIN}],
                    "proposal_id": "@proposal", "proposal_raw_sha256": "@sha", "proposal_canonical_sha256": "@sha", "fencing_token": 7}
        box.plan(prepare=[conflict, self.PREPARED])
        proc = note(box, "--section", "修法清单")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "cancel", "read-target", "prepare", "apply"])
        self.assertIn(VOLUME_1, proc.stderr)
        first, second = [row["payload"]["summary"] for row in box.calls("prepare")]
        pull = lambda text: memw.coverage(text, comparison_text(VOLUME_1, vol1))
        own = lambda text: memw.coverage(text, comparison_text(MAIN, MAIN_DOC))
        self.assertLess(pull(second), pull(first) - 0.15, second)
        self.assertGreaterEqual(own(second), 0.60)
        self.assertLessEqual(own(second), 0.86)
        self.assertIn("~/demo/", second)


def pending(*memory_ids, opened=()):
    items = [{"memory_id": memory_id, "returned": True, "opened": memory_id in opened, "latest_candidate_event_id": 9,
              "opened_content_sha256s": [], "disposition_state": "missing", "latest_disposition": None} for memory_id in memory_ids]
    return {"stdout": f"ok=True\ntotal={len(items)}\nitems={json.dumps(items)}\n"}


def declared(box):
    """[(action, value, document, has content hash)] in the order memw declared them."""
    names = {MAIN_ID: "main", PREF_ID: "pref", FACT_ID: "fact"}
    rows = []
    for row in box.calls():
        if row["key"] in ("observe:adoption", "observe:verify"):
            argv = row["argv"]
            rows.append((argv[1], argv[argv.index("--value") + 1], names[argv[argv.index("--memory-id") + 1]], "--content-sha256" in argv))
    return rows


class DoneTests(unittest.TestCase):
    def test_no_flags_lists_candidates_by_document_and_declares_nothing(self):
        box = Sandbox(self)
        box.plan(observe__pending=[pending(PREF_ID, MAIN_ID, opened=(MAIN_ID,))])
        proc = box.run("done")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"1. {PREF}  [只在搜索结果里]", proc.stdout)
        self.assertIn(f"2. {MAIN}  [打开过]", proc.stdout)
        self.assertEqual(declared(box), [])

    def test_used_is_opened_formally_and_adopted_ref_is_reference_and_the_rest_is_not_used(self):
        box = Sandbox(self)
        box.plan(observe__pending=[pending(PREF_ID, MAIN_ID, FACT_ID), pending()])  # read once before and once after declaring
        proc = box.run("done", "--used", MAIN, "--ref", "1")  # the list is sorted by path: 1 is the preferences document
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(declared(box), [("adoption", "adopted", "main", True), ("adoption", "reference_only", "pref", False),
                                         ("adoption", "rejected", "fact", False)])
        retrieve = box.calls("retrieve")[0]["argv"]
        self.assertEqual(retrieve[retrieve.index("--app-id") + 1], "demo-app")
        adopted = box.calls("observe:adoption")[0]["argv"]
        self.assertEqual(adopted[adopted.index("--content-sha256") + 1], hashlib.sha256(MAIN_DOC.encode("utf-8")).hexdigest())
        self.assertEqual(adopted[adopted.index("--reason") + 1], "existing_project")
        self.assertIn("采用 1", proc.stdout)
        self.assertIn("还剩待登记 0", proc.stdout)

    def test_document_needing_live_verification_is_only_reference_unless_it_was_checked(self):
        flagged = {"stdout": json.dumps({"ok": True, "results": [{"sha256": "f" * 64, "requires_live_verification": True}]})}
        box = Sandbox(self)
        box.plan(observe__pending=[pending(MAIN_ID)], retrieve=[flagged])
        proc = box.run("done", "--used", "1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(declared(box), [("adoption", "reference_only", "main", True)])
        self.assertIn("--checked", proc.stdout)

        box = Sandbox(self)
        box.plan(observe__pending=[pending(MAIN_ID)], retrieve=[flagged])
        proc = box.run("done", "--checked", "1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(declared(box), [("adoption", "adopted", "main", True), ("verify", "yes", "main", True)])
        self.assertIn("--requires-live-verification", box.calls("observe:verify")[0]["argv"])

    def test_none_records_every_candidate_as_not_used(self):
        box = Sandbox(self)
        box.plan(observe__pending=[pending(PREF_ID, MAIN_ID)])
        proc = box.run("done", "--none")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(declared(box), [("adoption", "rejected", "pref", False), ("adoption", "rejected", "main", False)])
        self.assertEqual(box.calls("retrieve"), [])

    def test_a_document_used_without_ever_being_searched_can_still_be_declared_by_path(self):
        box = Sandbox(self)
        proc = box.run("done", "--used", PREF)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(declared(box), [("adoption", "adopted", "pref", True)])
        adopted = box.calls("observe:adoption")[0]["argv"]
        self.assertEqual(adopted[adopted.index("--reason") + 1], "user_preference")

    def test_unknown_selector_or_none_mixed_with_used_declares_nothing(self):
        box = Sandbox(self)
        box.plan(observe__pending=[pending(MAIN_ID)])
        self.assertEqual(box.run("done", "--used", "项目/没有这篇.md").returncode, 2)
        self.assertEqual(box.run("done", "--none", "--used", "1").returncode, 2)
        self.assertEqual(box.run("done", "--used", "1", "--ref", MAIN).returncode, 2)
        self.assertEqual(declared(box), [])
        self.assertEqual(box.calls("retrieve"), [])

    def test_a_document_that_cannot_be_opened_formally_stops_before_anything_is_declared(self):
        box = Sandbox(self)
        box.plan(observe__pending=[pending(PREF_ID, MAIN_ID)], retrieve=[{"stdout": json.dumps({"ok": False, "results": []}), "rc": 1}])
        proc = box.run("done", "--used", "1", "2")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(declared(box), [])

    def test_failed_declaration_is_reported_and_not_counted_as_done(self):
        box = Sandbox(self)
        box.plan(observe__pending=[pending(MAIN_ID)], observe__adoption=[{"stdout": json.dumps({"ok": False, "error": "declared_version_not_source_opened"}), "rc": 1}])
        proc = box.run("done", "--used", "1")
        self.assertEqual(proc.returncode, 4)
        self.assertIn("declared_version_not_source_opened", proc.stderr)
        self.assertNotIn("done:", proc.stdout)

    def test_done_passes_opened_content_sha256_on_ref_none_and_non_pending_path(self):
        sha_main, sha_pref = "a" * 64, "b" * 64
        items = [
            {"memory_id": MAIN_ID, "returned": True, "opened": True, "latest_candidate_event_id": 9,
             "opened_content_sha256s": [sha_main], "disposition_state": "missing", "latest_disposition": None},
            {"memory_id": PREF_ID, "returned": True, "opened": True, "latest_candidate_event_id": 10,
             "opened_content_sha256s": [sha_pref], "disposition_state": "missing", "latest_disposition": None},
        ]
        box = Sandbox(self)
        box.plan(observe__pending=[{"stdout": f"ok=True\ntotal=2\nitems={json.dumps(items)}\n"}, pending()])
        proc = box.run("done", "--ref", MAIN)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        adoptions = box.calls("observe:adoption")
        self.assertEqual(len(adoptions), 2)
        by_val = {call["argv"][call["argv"].index("--value") + 1]: call["argv"] for call in adoptions}
        self.assertEqual(by_val["reference_only"][by_val["reference_only"].index("--content-sha256") + 1], sha_main)
        self.assertEqual(by_val["rejected"][by_val["rejected"].index("--content-sha256") + 1], sha_pref)

        # --none 同样透传 opened_content_sha256s
        box2 = Sandbox(self)
        box2.plan(observe__pending=[{"stdout": f"ok=True\ntotal=1\nitems={json.dumps([items[0]])}\n"}, pending()])
        proc2 = box2.run("done", "--none")
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        argv2 = box2.calls("observe:adoption")[0]["argv"]
        self.assertEqual(argv2[argv2.index("--content-sha256") + 1], sha_main)

        # 不在 pending 中、按路径直接 --ref 的文档也带盘上文件哈希
        box3 = Sandbox(self)
        proc3 = box3.run("done", "--ref", PREF)
        self.assertEqual(proc3.returncode, 0, proc3.stdout + proc3.stderr)
        argv3 = box3.calls("observe:adoption")[0]["argv"]
        expected_pref_sha = hashlib.sha256((box3.vault / PREF).read_bytes()).hexdigest()
        self.assertEqual(argv3[argv3.index("--content-sha256") + 1], expected_pref_sha)


class HelperTests(unittest.TestCase):
    def test_tokens_match_the_runtime_rule_for_latin_words_and_chinese_bigrams(self):
        self.assertEqual(memw.tokenize("Agent 记忆迭代方案 v2"), {"agent", "v2", "记忆迭代方案", "记忆", "忆迭", "迭代", "代方", "方案"})
        self.assertEqual(memw.tokenize("这一段中文超过六个字"), {"这一", "一段", "段中", "中文", "文超", "超过", "过六", "六个", "个字"})

    def test_frontmatter_reads_scalars_inline_lists_and_block_lists(self):
        parsed = memw.parse_frontmatter("---\napp_id: demo\nkeywords: [甲, 乙]\nrelated_workflows:\n  - a.md\n  - b.md\nempty:\n---\n\n# T\n")
        self.assertEqual(parsed["app_id"], "demo")
        self.assertEqual(parsed["keywords"], ["甲", "乙"])
        self.assertEqual(parsed["related_workflows"], ["a.md", "b.md"])
        self.assertEqual(memw.fm_text(parsed, "empty"), "")

    def test_headings_inside_code_fences_and_frontmatter_are_not_sections(self):
        lines = "---\n# not: heading\n---\n\n# T\n\n```\n## fake\n```\n\n## real\n".split("\n")
        self.assertEqual([(level, title) for _, level, title in memw.outline(lines)], [(1, "T"), (2, "real")])

    def test_section_name_may_be_a_unique_part_but_an_ambiguous_one_is_refused(self):
        lines = "# T\n\n## 第三轮方案\n\n- a\n\n## 第三轮发版结果\n\n- b\n".split("\n")
        self.assertEqual(memw.locate_section(lines, "发版结果")[2], "第三轮发版结果")
        with self.assertRaises(memw.NoteError):
            memw.locate_section(lines, "第三轮")

    def test_warm_git_recovery_cache_reads_regular_files_without_following_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / ".git"
            rec = git_dir / "agent-memory-closeout-recovery"
            rec.mkdir(parents=True)
            (git_dir / "index").write_bytes(b"DIRC")
            (rec / "a.manifest.json").write_text("{}", encoding="utf-8")
            (rec / "dangling.link").symlink_to(Path(tmp) / "missing")
            old = os.environ.get("AGENT_MEMORY_GIT_ROOT"), os.environ.get("AGENT_MEMORY_VAULT_ROOT")
            os.environ["AGENT_MEMORY_GIT_ROOT"] = tmp
            os.environ["AGENT_MEMORY_VAULT_ROOT"] = tmp
            try:
                memw.warm_git_recovery_cache()
            finally:
                for key, val in zip(("AGENT_MEMORY_GIT_ROOT", "AGENT_MEMORY_VAULT_ROOT"), old):
                    if val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = val


class SatelliteForwardTests(unittest.TestCase):
    def _setup_fake_ssh(self, box, rc=0, stdout="REMOTE_OK\n", stderr=""):
        ssh_dir = box.root / "fake-ssh-bin"
        ssh_dir.mkdir(exist_ok=True)
        log_path = box.root / "ssh-calls.jsonl"
        script = ssh_dir / "ssh"
        script.write_text(
            f"#!/usr/bin/env python3\n"
            f"import json, sys\n"
            f"with open({str(log_path)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}, ensure_ascii=False) + '\\n')\n"
            f"sys.stdout.write({stdout!r})\n"
            f"sys.stderr.write({stderr!r})\n"
            f"sys.exit({rc})\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        role_file = box.root / "dual-mac-role.json"
        role_file.write_text(
            json.dumps(
                {
                    "role": "satellite",
                    "host": "macbook-air",
                    "master_ssh": "master-host@198.51.100.7",
                    "master_memw": "/opt/agent-memory/scripts/memw.py",
                }
            ),
            encoding="utf-8",
        )
        queue_file = box.root / "offline-notes-queue.jsonl"
        env = {
            "PATH": f"{ssh_dir}:{box.env['PATH']}",
            "AGENT_MEMORY_ROLE_FILE": str(role_file),
            "AGENT_MEMORY_OFFLINE_QUEUE": str(queue_file),
            "CLAUDE_SESSION_ID": "sess-air-001",
        }
        return env, log_path, queue_file

    def test_satellite_forwards_online_calls_with_air_session_prefix(self):
        box = Sandbox(self)
        env, log_path, _ = self._setup_fake_ssh(box, rc=0, stdout="done: 没有待登记的记忆候选\n")
        proc = box.run("--actor", "claude", "done", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("没有待登记的记忆候选", proc.stdout)
        calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        exec_calls = [c for c in calls if c["argv"][-1] != "true"]
        self.assertEqual(len(exec_calls), 1)
        remote_cmd = exec_calls[0]["argv"][-1]
        self.assertIn("MEMW_LOCAL_ONLY=1", remote_cmd)
        self.assertIn("AGENT_MEMORY_SESSION_ID=air-sess-1", remote_cmd)
        self.assertIn("/opt/agent-memory/scripts/memw.py", remote_cmd)
        self.assertEqual(box.calls(), [])  # local memoryctl untouched

    def test_satellite_offline_queues_note_and_does_not_block_done(self):
        box = Sandbox(self)
        env, _, queue_file = self._setup_fake_ssh(box, rc=255, stdout="", stderr="ssh: connect to host failed")
        proc_note = box.run("--actor", "claude", "note", MAIN, "离线记录一条结论", "--section", "修法清单", env=env)
        self.assertEqual(proc_note.returncode, 0, proc_note.stderr)
        self.assertIn("offline-notes-queue.jsonl", proc_note.stdout)
        self.assertTrue(queue_file.exists())
        self.assertEqual(stat.S_IMODE(queue_file.stat().st_mode), 0o600)
        queued = [json.loads(line) for line in queue_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["actor"], "claude")
        self.assertTrue(queued[0]["session_id"].startswith("air-"))
        self.assertTrue(queued[0].get("request_id"))
        self.assertRegex(queued[0].get("queued_date", ""), r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn("离线记录一条结论", queued[0]["argv"])

        proc_done = box.run("--actor", "claude", "done", env=env)
        self.assertEqual(proc_done.returncode, 0)
        self.assertIn("satellite offline", proc_done.stdout)

        proc_read = box.run("--actor", "claude", "read", MAIN, env=env)
        self.assertEqual(proc_read.returncode, 4)

    def test_satellite_write_trampoline_is_valid_python_and_handles_equals_flag(self):
        import ast
        ast.parse(memw.REMOTE_WRITE_TRAMPOLINE)
        box = Sandbox(self)
        env, log_path, _ = self._setup_fake_ssh(box, rc=0, stdout="apply: ok\n")
        proposal = box.root / "prop.md"
        proposal.write_text("# Remote Proposal\n", encoding="utf-8")
        # Test both `--proposal FILE` and `--proposal=FILE`
        proc1 = box.run("write", MAIN, "--actor", "claude", "--proposal", str(proposal), "--dry-run", env=env)
        proc2 = box.run("write", MAIN, "--actor", "claude", f"--proposal={proposal}", "--dry-run", env=env)
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        exec_calls = [c for c in calls if c["argv"][-1] != "true"]
        self.assertEqual(len(exec_calls), 2)
        for c in exec_calls:
            payload = json.loads(c["stdin"])
            self.assertEqual(payload["files"]["--proposal"], "# Remote Proposal\n")
            self.assertIn("__INLINE_--proposal__", payload["argv"])

        # Actually execute REMOTE_WRITE_TRAMPOLINE against a stub script to prove zero runtime errors
        stub = box.root / "stub_memw.py"
        stub.write_text(
            "import json, sys\n"
            "idx = sys.argv.index('--proposal') + 1\n"
            "print(open(sys.argv[idx], encoding='utf-8').read().strip())\n",
            encoding="utf-8",
        )
        run = subprocess.run(
            [sys.executable, "-c", memw.REMOTE_WRITE_TRAMPOLINE, str(stub)],
            input=exec_calls[1]["stdin"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "# Remote Proposal")

    def test_satellite_corrupt_role_file_or_missing_master_fails_closed(self):
        box = Sandbox(self)
        bad_role = box.root / "bad-role.json"
        bad_role.write_text("{broken json", encoding="utf-8")
        p1 = box.run("--actor", "claude", "done", env={"AGENT_MEMORY_ROLE_FILE": str(bad_role)})
        self.assertEqual(p1.returncode, 2)
        self.assertEqual(box.calls(), [])

        no_master = box.root / "no-master.json"
        no_master.write_text(json.dumps({"role": "satellite"}), encoding="utf-8")
        p2 = box.run("--actor", "claude", "done", env={"AGENT_MEMORY_ROLE_FILE": str(no_master)})
        self.assertEqual(p2.returncode, 2)
        self.assertEqual(box.calls(), [])

    def test_satellite_mid_flight_timeout_marks_uncertain_instead_of_auto_queue(self):
        box = Sandbox(self)
        ssh_dir = box.root / "fake-ssh-slow"
        ssh_dir.mkdir(exist_ok=True)
        script = ssh_dir / "ssh"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "if sys.argv[-1] == 'true': sys.exit(0)\n"
            "time.sleep(3)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        role_file = box.root / "slow-role.json"
        role_file.write_text(
            json.dumps({
                "role": "satellite",
                "master_ssh": "master-host@198.51.100.7",
                "connect_timeout": 1,
                "ssh_timeout": 1,
            }),
            encoding="utf-8",
        )
        queue_file = box.root / "offline-notes-queue.jsonl"
        env = {
            "PATH": f"{ssh_dir}:{box.env['PATH']}",
            "AGENT_MEMORY_ROLE_FILE": str(role_file),
            "AGENT_MEMORY_OFFLINE_QUEUE": str(queue_file),
        }
        proc = box.run("--actor", "claude", "note", MAIN, "中途超时测试", "--section", "修法清单", env=env)
        self.assertEqual(proc.returncode, 4)
        self.assertFalse(queue_file.exists())
        uncertain = box.root / "offline-uncertain-notes.jsonl"
        self.assertTrue(uncertain.exists())
        self.assertIn("中途超时测试", uncertain.read_text(encoding="utf-8"))

    def test_satellite_fast_drop_after_probe_marks_uncertain_never_auto_queues(self):
        box = Sandbox(self)
        ssh_dir = box.root / "fake-ssh-fastdrop"
        ssh_dir.mkdir(exist_ok=True)
        script = ssh_dir / "ssh"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if sys.argv[-1] == 'true': sys.exit(0)\n"
            "sys.stderr.write('Connection reset by peer\\n')\n"
            "sys.exit(255)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        role_file = box.root / "fastdrop-role.json"
        role_file.write_text(
            json.dumps({
                "role": "satellite",
                "master_ssh": "master-host@198.51.100.7",
                "connect_timeout": 4,
            }),
            encoding="utf-8",
        )
        queue_file = box.root / "offline-notes-queue.jsonl"
        env = {
            "PATH": f"{ssh_dir}:{box.env['PATH']}",
            "AGENT_MEMORY_ROLE_FILE": str(role_file),
            "AGENT_MEMORY_OFFLINE_QUEUE": str(queue_file),
        }
        proc = box.run("--actor", "claude", "note", MAIN, "快断线测试", "--section", "修法清单", env=env)
        self.assertEqual(proc.returncode, 4)
        self.assertFalse(queue_file.exists())
        uncertain = box.root / "offline-uncertain-notes.jsonl"
        self.assertTrue(uncertain.exists())
        self.assertIn("快断线测试", uncertain.read_text(encoding="utf-8"))

    def test_apply_receipt_hash_mismatch_fails_closed(self):
        box = Sandbox(self)
        box.plan(
            apply=[
                {
                    "ok": True,
                    "receipt": {
                        "outcome": "completed",
                        "final_raw_sha256": "0" * 64,
                        "git_commit": "abcdef123456",
                    },
                }
            ]
        )
        proc = box.run("--actor", "claude", "note", MAIN, "校验回执哈希不一致必须拦截", "--section", "修法清单")
        self.assertEqual(proc.returncode, 4)
        self.assertIn('"matches_proposal": false', proc.stdout)
        self.assertIn("回执哈希与本次提案不一致", proc.stderr)

    def test_write_full_proposal_aborts_when_target_changes_on_retry(self):
        box = Sandbox(self)
        initial_sha = hashlib.sha256(MAIN_DOC.encode("utf-8")).hexdigest()
        concurrent_doc = MAIN_DOC + "\n- 另一会话刚刚并发提交的新内容。\n"
        concurrent_sha = hashlib.sha256(concurrent_doc.encode("utf-8")).hexdigest()
        box.plan(
            read_target=[
                {"ok": True, "exists": True, "raw_sha256": initial_sha, "content": MAIN_DOC, "read_token": "tok-1"},
                {"ok": True, "exists": True, "raw_sha256": concurrent_sha, "content": concurrent_doc, "read_token": "tok-2"},
            ],
            prepare=[
                {"ok": False, "status": "blocked", "reason_code": "STALE_READ_TOKEN"},
            ],
        )
        proposal = box.root / "full-proposal.md"
        proposal.write_text(MAIN_DOC.replace("旧的一条修法。", "本会话的全文改写。"), encoding="utf-8")
        proc = box.run(
            "write",
            MAIN,
            "--actor",
            "claude",
            "--proposal",
            str(proposal),
            "--source-class",
            "local_verified",
            "--kind",
            "inference",
            "--asserted-by",
            "claude",
            "--evidence",
            "test:cas",
            "--slug",
            "cas-pin",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("target changed", proc.stderr)
        self.assertEqual(box.keys(), ["read-target", "prepare", "read-target"])

    def test_note_accepts_stdin_body_and_rejects_mixed_stdin_and_positional(self):
        box = Sandbox(self)
        proc = box.run(
            "--actor",
            "claude",
            "note",
            MAIN,
            "--stdin",
            "--section",
            "修法清单",
            "--date",
            "2026-12-11",
            stdin="通过标准输入写入的私密结论\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        apply_md = box.calls("apply")[0]["payload"]["proposal_markdown"]
        self.assertIn("- 通过标准输入写入的私密结论（2026-12-11）", apply_md)

        proc_dash = box.run(
            "--actor",
            "claude",
            "note",
            MAIN,
            "-",
            "--section",
            "修法清单",
            "--date",
            "2026-12-11",
            stdin="短横线读取标准输入\n",
        )
        self.assertEqual(proc_dash.returncode, 0, proc_dash.stdout + proc_dash.stderr)

        proc_both = box.run(
            "--actor",
            "claude",
            "note",
            MAIN,
            "位置参数正文",
            "--stdin",
            "--section",
            "修法清单",
            stdin="标准输入正文\n",
        )
        self.assertEqual(proc_both.returncode, 2)

    def test_satellite_note_never_exposes_note_text_in_ssh_argv_and_preserves_offline_queue(self):
        box = Sandbox(self)
        env, log_path, _ = self._setup_fake_ssh(box, rc=0, stdout="note: 已写入\n")
        secret_note = "绝不能出现在进程参数里的私密笔记-SYNTHETIC-7788"
        # Both positional and --stdin invocations must scrub note text from SSH argv and pipe via stdin
        p1 = box.run("--actor", "claude", "note", MAIN, secret_note, "--section", "修法清单", env=env)
        p2 = box.run("--actor", "claude", "note", MAIN, "--stdin", "--section", "修法清单", env=env, stdin=secret_note + "\n")
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertEqual(p2.returncode, 0, p2.stderr)
        calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        exec_calls = [c for c in calls if c["argv"][-1] != "true"]
        self.assertEqual(len(exec_calls), 2)
        for c in exec_calls:
            joined_argv = " ".join(c["argv"])
            self.assertNotIn(secret_note, joined_argv)
            self.assertIn("--stdin", joined_argv)
            self.assertEqual(c["stdin"], secret_note)

        # Offline queue must still capture the note text inside the 0600 queue file when --stdin was used
        box_off = Sandbox(self)
        env_off, _, queue_file = self._setup_fake_ssh(box_off, rc=255, stdout="", stderr="ssh: connect failed")
        p_off = box_off.run(
            "--actor",
            "claude",
            "note",
            MAIN,
            "--stdin",
            "--section",
            "修法清单",
            env=env_off,
            stdin=secret_note + "\n",
        )
        self.assertEqual(p_off.returncode, 0, p_off.stderr)
        self.assertEqual(stat.S_IMODE(queue_file.stat().st_mode), 0o600)
        queued = [json.loads(line) for line in queue_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(queued), 1)
        self.assertIn(secret_note, queued[0]["argv"])


if __name__ == "__main__":
    unittest.main()
