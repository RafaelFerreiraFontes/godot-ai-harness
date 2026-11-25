"""Fast, isolated tests for the 02B local journal."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "agent_handoff.py"


def valid_result(**override):
    value = {"protocol": "AGENT_RESULT", "role": "coordenador", "task_id": "T02B-001", "status": "planned", "verdict": None, "next_agent": "Orquestrador", "scope_changed": False, "blocking_issue": False, "changed_files": [], "evidence": [], "limitations": [], "commit_performed": False, "push_performed": False, "human_approval": "pending"}
    value.update(override)
    return value


class AgentHandoffTests(unittest.TestCase):
    def run_cli(self, *args, cwd=ROOT, input=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd, input=input, text=True, capture_output=True, check=False)

    def test_validate_accepts_the_canonical_contract(self):
        with tempfile.TemporaryDirectory() as temp:
            result = Path(temp) / "result.json"
            result.write_text(json.dumps(valid_result()), encoding="utf-8")
            completed = self.run_cli("validate", str(result))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {"valid": True, "errors": []})

    def test_pre_code_policies_allow_zero_decisions_without_a_fixed_checklist(self):
        policies = (
            "AGENTS.md", "docs/harness/agent-handoffs-02b.md",
            "docs/harness/agent-result.md", ".claude/agents/coordenador.md",
            ".codex/agents/orquestrador.toml",
            ".github/agents/coordenador.agent.md",
            ".github/agents/orquestrador.agent.md",
        )
        for name in policies:
            with self.subTest(policy=name):
                policy = (ROOT / name).read_text(encoding="utf-8")
                self.assertRegex(policy, r"\bzero\b")
                self.assertNotRegex(policy, r"(?i)(?:exija|registr[ae]|persista)[^\n]*C1[–—-]C8")

    def test_orquestrador_to_code_accepts_contextual_decisions_without_weakening_controls(self):
        for count in (None, 0, 1, 3, 9):
            with self.subTest(decisions=count), tempfile.TemporaryDirectory() as temp:
                worktree = Path(temp)
                decisions = [f"Escolha contextual {i}" for i in range(count or 0)]
                metadata = {} if count is None else {"decisions": decisions}
                result = valid_result(
                    role="orquestrador", status="ready", next_agent="Code",
                    evidence=[{"criterion": "Preservar baseline e ownership"}],
                    metadata=metadata,
                )
                source = worktree / "result.json"
                source.write_text(json.dumps(result), encoding="utf-8")
                resume = worktree / "resume.md"
                resume_text = "Ownership: Code em exemplo.txt; baseline a conferir.\n" + json.dumps(decisions)
                resume.write_text(resume_text, encoding="utf-8")
                checked = self.run_cli("validate", "--strict", "--role", "orquestrador", "--task-id", "T02B-001", str(source))
                self.assertEqual(checked.returncode, 0, checked.stderr + checked.stdout)
                recorded = self.run_cli("--root", str(worktree), "record", "--strict", "--role", "orquestrador", "--task-id", "T02B-001", "--session-id", "contextual", "--result", str(source), "--prompt-log", str(resume), "--resume", str(resume))
                self.assertEqual(recorded.returncode, 0, recorded.stderr + recorded.stdout)
                handed = self.run_cli("--root", str(worktree), "handoff", "--task-id", "T02B-001", "--to", "Code")
                self.assertEqual(handed.returncode, 0, handed.stderr)
                package = json.loads(handed.stdout)
                self.assertEqual(package["from_role"], "orquestrador")
                self.assertEqual(package["to_role"], "Code")
                self.assertEqual(package["criteria"], ["Preservar baseline e ownership"])
                self.assertEqual(package["authorization"], "human_confirmation_required")
                self.assertTrue(package["baseline_required"])
                self.assertIn("available", package["baseline"])
                self.assertEqual(package["resume"].splitlines(), ["# Pacote de retomada", "", *resume_text.splitlines()])
                stored = json.loads((worktree / package["agent_result"]).read_text(encoding="utf-8"))
                self.assertEqual(stored["human_approval"], "pending")
                if count is None:
                    self.assertNotIn("decisions", stored["metadata"])
                else:
                    self.assertEqual(stored["metadata"]["decisions"], decisions)
                wrong = self.run_cli("--root", str(worktree), "handoff", "--task-id", "T02B-001", "--to", "Reviewer")
                self.assertEqual(wrong.returncode, 1, wrong.stderr)

    def test_validate_rejects_non_boolean_and_unapproved_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            result = Path(temp) / "result.json"
            result.write_text(json.dumps(valid_result(scope_changed=1, commit_performed=True)), encoding="utf-8")
            completed = self.run_cli("validate", str(result))
        self.assertEqual(completed.returncode, 1)
        codes = {item["code"] for item in json.loads(completed.stdout)["errors"]}
        self.assertEqual(codes, {"type", "const", "policy"})

    def test_record_redacts_secret_and_indexes_latest_result(self):
        with tempfile.TemporaryDirectory() as temp:
            worktree = Path(temp)
            result = worktree / "result.json"
            prompt = worktree / "prompt.md"
            resume = worktree / "resume.md"
            result.write_text(json.dumps(valid_result()), encoding="utf-8")
            prompt.write_text("token=do-not-store", encoding="utf-8")
            resume.write_text("plano curto", encoding="utf-8")
            completed = self.run_cli("--root", str(worktree), "record", "--role", "coordenador", "--task-id", "T02B-001", "--session-id", "s-1", "--result", str(result), "--prompt-log", str(prompt), "--resume", str(resume))
            self.assertEqual(completed.returncode, 0, completed.stderr)
            index = json.loads((worktree / ".chat-decisions" / "index.json").read_text(encoding="utf-8"))
            log = next((worktree / ".chat-decisions" / "coordenador").glob("prompt-log_*.md")).read_text(encoding="utf-8")
        self.assertEqual(index["tasks"]["T02B-001"]["next_agent"], "Orquestrador")
        self.assertIn("[REDACTED]", log)
        self.assertNotIn("do-not-store", log)

    def test_handoff_never_launches_a_provider_and_requires_contract_destination(self):
        with tempfile.TemporaryDirectory() as temp:
            worktree = Path(temp)
            result = worktree / "result.json"
            prompt = worktree / "prompt.md"
            resume = worktree / "resume.md"
            result.write_text(json.dumps(valid_result()), encoding="utf-8")
            prompt.write_text("entrada", encoding="utf-8")
            resume.write_text("resumo", encoding="utf-8")
            self.assertEqual(self.run_cli("--root", str(worktree), "record", "--role", "coordenador", "--task-id", "T02B-001", "--session-id", "s-1", "--result", str(result), "--prompt-log", str(prompt), "--resume", str(resume)).returncode, 0)
            completed = self.run_cli("--root", str(worktree), "handoff", "--task-id", "T02B-001", "--to", "Orquestrador")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        package = json.loads(completed.stdout)
        self.assertEqual(package["authorization"], "human_confirmation_required")
        self.assertTrue(package["baseline_required"])


class Regression02CTests(unittest.TestCase):
    """M1-M7 from the 02C plan; all fixes are additive and 02B records stay readable."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def cli(self, *args, input=None):
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), *args], input=input, text=True, capture_output=True, check=False)

    def record(self, session="s-1", result=None, prompt="log", resume="resumo curto"):
        files = {"result.json": json.dumps(result or valid_result(evidence=[{"criterion": "C1"}, {"criterion": "C2"}])), "prompt.md": prompt, "resume.md": resume}
        for name, text in files.items():
            (self.root / name).write_text(text, encoding="utf-8")
        return self.cli("record", "--role", "coordenador", "--task-id", "T02B-001", "--session-id", session, "--result", str(self.root / "result.json"), "--prompt-log", str(self.root / "prompt.md"), "--resume", str(self.root / "resume.md"))

    def test_m1_m2_handoff_carries_criteria_resume_log_and_baseline(self):
        self.assertEqual(self.record().returncode, 0)
        package = json.loads(self.cli("handoff", "--task-id", "T02B-001", "--to", "Orquestrador").stdout)
        self.assertEqual(package["criteria"], ["C1", "C2"])
        self.assertIn("resumo curto", package["resume"])
        self.assertTrue(package["prompt_log_path"].endswith(".md"))
        self.assertIn("available", package["baseline"])
        self.assertEqual(package["authorization"], "human_confirmation_required")

    def test_m3_second_record_in_same_session_keeps_the_first_resume(self):
        self.assertEqual(self.record(resume="primeiro").returncode, 0)
        self.assertEqual(self.record(resume="segundo").returncode, 0)
        resumes = sorted((self.root / ".chat-decisions" / "coordenador").glob("prompt-resume_*.md"))
        self.assertEqual(len(resumes), 2)
        self.assertEqual({"primeiro" in r.read_text(encoding="utf-8") for r in resumes}, {True, False})

    def test_m4_nan_is_rejected(self):
        path = self.root / "nan.json"
        path.write_text(json.dumps(valid_result()).replace("false", "NaN", 1), encoding="utf-8")
        done = self.cli("validate", str(path))
        self.assertEqual(done.returncode, 2)
        self.assertFalse(json.loads(done.stdout)["valid"])

    def test_m5_encodings(self):
        body = json.dumps(valid_result())
        path = self.root / "r.json"
        path.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
        self.assertEqual(self.cli("validate", str(path)).returncode, 0)
        path.write_bytes(body.encode("utf-16"))
        self.assertEqual(self.cli("validate", str(path)).returncode, 0)
        path.write_bytes("{\"x\": \"\u00e7\"}".encode("latin-1"))
        done = self.cli("validate", str(path))
        self.assertEqual(done.returncode, 2)
        self.assertNotIn("Traceback", done.stderr)

    def test_m6_orphan_lock_is_recovered_but_live_lock_still_blocks(self):
        lock = self.root / ".chat-decisions" / ".locks" / "T02B-001.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("pid=%d started=x\n" % (2**22 + 4321), encoding="utf-8")
        self.assertEqual(self.record().returncode, 0)
        self.assertFalse(lock.exists())
        lock.write_text("pid=%d started=x\n" % os.getpid(), encoding="utf-8")
        blocked = self.record(session="s-2")
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("bloqueada", blocked.stderr)

    def test_m7_no_python_311_only_apis_and_runs_on_older_python(self):
        self.assertNotIn("dt.UTC", SCRIPT.read_text(encoding="utf-8"))
        older = shutil.which("python")
        if not older:
            self.skipTest("sem interpretador 'python' no PATH")
        version = subprocess.run([older, "-c", "import sys; print(sys.version_info[:2] < (3, 11))"], capture_output=True, text=True).stdout.strip()
        if version != "True":
            self.skipTest("o 'python' do PATH não é anterior a 3.11")
        result = self.root / "r.json"
        result.write_text(json.dumps(valid_result()), encoding="utf-8")
        done = subprocess.run([older, str(SCRIPT), "--root", str(self.root), "record", "--role", "coordenador", "--task-id", "T02B-001", "--session-id", "old", "--result", str(result), "--prompt-log", str(result), "--resume", str(result)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.root / ".chat-decisions" / ".locks" / "T02B-001.lock").exists())


class Hardening02CJournalTests(unittest.TestCase):
    """H04/H06/H09: index race, lock takeover, partial writes and recovery (isolated temp dirs, no provider)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        sys.path.insert(0, str(ROOT / "scripts"))
        import agent_handoff

        self.mod = agent_handoff
        self.journal = agent_handoff.Journal(self.root)
        for role in agent_handoff.ROLES:
            self.journal.role_dir(role).mkdir(parents=True, exist_ok=True)

    def record(self, task, session="s", role="coordenador", **override):
        result = valid_result(task_id=task, role=role, **override)
        return self.journal.record(role, task, session, result, "log", "resumo")

    def index_tasks(self):
        return set(json.loads((self.root / ".chat-decisions" / "index.json").read_text(encoding="utf-8"))["tasks"])

    def test_two_tasks_recording_at_once_both_stay_indexed(self):
        """Deterministic interleaving: A scanned the journal, B finished, then A writes its (stale) index."""
        import threading

        real_write = self.mod.atomic_write
        a_at_write, b_done = threading.Event(), threading.Event()
        state = {"first": True}

        def slow_write(path, content):
            if path.name == "index.json" and state["first"] and threading.current_thread().name == "task-a":
                state["first"] = False
                a_at_write.set()
                b_done.wait(timeout=3)  # with the fix B cannot finish while A holds the index lock: time out and proceed
            return real_write(path, content)

        self.mod.atomic_write = slow_write
        self.addCleanup(setattr, self.mod, "atomic_write", real_write)
        errors = []

        def work(task):
            try:
                self.record(task)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        a = threading.Thread(target=work, args=("TASK-A",), name="task-a")
        a.start()
        self.assertTrue(a_at_write.wait(timeout=10))
        b = threading.Thread(target=work, args=("TASK-B",), name="task-b")
        b.start()
        b.join(timeout=1.0)
        if not b.is_alive():
            b_done.set()
        a.join(timeout=20)
        b.join(timeout=20)
        b_done.set()
        self.assertEqual(errors, [])
        self.assertEqual(self.index_tasks(), {"TASK-A", "TASK-B"})
        self.assertIn("TASK-B", (self.root / ".chat-decisions" / "INDEX.md").read_text(encoding="utf-8"))

    def test_many_processes_recording_different_tasks_lose_nothing(self):
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); import agent_handoff as h, json, pathlib, time\n"
            "root, task, start = pathlib.Path(sys.argv[2]), sys.argv[3], float(sys.argv[4])\n"
            "r = {'protocol':'AGENT_RESULT','role':'coordenador','task_id':task,'status':'planned','verdict':None,'next_agent':'Orquestrador','scope_changed':False,'blocking_issue':False,'changed_files':[],'evidence':[],'limitations':[],'commit_performed':False,'push_performed':False,'human_approval':'pending'}\n"
            "time.sleep(max(0, start - time.time()))\n"
            "h.Journal(root).record('coordenador', task, 's', r, 'l', 'r')\n"
        )
        for round_ in range(20):
            import time

            start = time.time() + 0.8
            tasks = [f"R{round_}-T{i}" for i in range(8)]
            procs = [subprocess.Popen([sys.executable, "-c", script, str(ROOT / "scripts"), str(self.root), task, str(start)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for task in tasks]
            outputs = [p.communicate(timeout=120) for p in procs]
            for proc, (out, err) in zip(procs, outputs):
                self.assertEqual(proc.returncode, 0, err)
            self.assertTrue(set(tasks) <= self.index_tasks(), f"rodada {round_}: {set(tasks) - self.index_tasks()} perdidas")
        self.assertEqual(len(list((self.root / ".chat-decisions" / "coordenador").glob("AGENT_RESULT_*.json"))), 160)
        self.assertEqual([p for p in (self.root / ".chat-decisions" / ".locks").glob("*") if not p.name.endswith(".takeover")], [])

    def test_stale_lock_is_taken_over_by_exactly_one_contender(self):
        import threading

        dead = 2**22 + 777
        for repetition in range(15):
            lock = self.journal.lock("T-RACE")
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.write_text(f"pid={dead} started=x\n", encoding="utf-8")
            barrier = threading.Barrier(6)
            holders, peak, owners = [], [0], []
            guard = threading.Lock()

            def contend():
                barrier.wait()
                for _ in range(400):
                    try:
                        mine = self.journal.acquire("T-RACE")
                    except RuntimeError:
                        time_sleep(0.002)
                        continue
                    with guard:
                        holders.append(1)
                        peak[0] = max(peak[0], len(holders))
                        owners.append(threading.get_ident())
                    time_sleep(0.03)
                    with guard:
                        holders.pop()
                    self.journal.release(mine)
                    return

            time_sleep = __import__("time").sleep
            threads = [threading.Thread(target=contend) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60)
            self.assertEqual(peak[0], 1, f"repetição {repetition}: dois donos simultâneos do mesmo lock")
            self.assertEqual(len(owners), 6)

    def test_live_lock_is_never_stolen(self):
        lock = self.journal.lock("T-LIVE")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(f"pid={os.getpid()} started=x\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.journal.acquire("T-LIVE")
        self.assertTrue(lock.exists())

    def test_failure_mid_write_leaves_no_result_without_its_artifacts_and_frees_the_lock(self):
        real_write = self.mod.atomic_write

        def failing(path, content):
            if path.name.startswith("prompt-resume_"):
                raise OSError("disco cheio")
            return real_write(path, content)

        self.mod.atomic_write = failing
        try:
            with self.assertRaises(OSError):
                self.record("T-FAIL")
        finally:
            self.mod.atomic_write = real_write
        self.assertEqual(list((self.root / ".chat-decisions" / "coordenador").glob("AGENT_RESULT_*.json")), [])
        self.assertFalse(self.journal.lock("T-FAIL").exists())
        self.assertFalse((self.root / ".chat-decisions" / ".locks" / "_index.lock").exists())
        self.record("T-FAIL", session="s2")  # recovery: the same task records normally afterwards
        self.assertIn("T-FAIL", self.index_tasks())

    def test_failure_while_rebuilding_the_index_releases_every_lock(self):
        real_write = self.mod.atomic_write

        def failing(path, content):
            if path.name == "index.json":
                raise OSError("falha no índice")
            return real_write(path, content)

        self.mod.atomic_write = failing
        try:
            with self.assertRaises(OSError):
                self.record("T-IDX")
        finally:
            self.mod.atomic_write = real_write
        self.assertEqual([p for p in (self.root / ".chat-decisions" / ".locks").glob("*") if not p.name.endswith(".takeover")], [])
        self.journal.rebuild_index()  # recoverable by a plain rebuild: the result file is intact
        self.assertIn("T-IDX", self.index_tasks())

    def test_index_tie_break_is_deterministic(self):
        first = self.record("T-TIE", session="a")
        data = json.loads((self.root / first["result"]).read_text(encoding="utf-8"))
        twin = self.root / ".chat-decisions" / "qa" / Path(first["result"]).name
        twin.write_text(json.dumps({**data, "role": "qa"}), encoding="utf-8")
        picks = set()
        for _ in range(3):
            self.journal.rebuild_index()
            picks.add(json.loads((self.root / ".chat-decisions" / "index.json").read_text(encoding="utf-8"))["tasks"]["T-TIE"]["role"])
        self.assertEqual(len(picks), 1)

    def test_strict_record_refuses_inconsistent_results_but_default_stays_lenient(self):
        bad = valid_result(task_id="T-S", blocking_issue=True)
        self.journal.record("coordenador", "T-S", "lenient", bad, "l", "r")
        with self.assertRaises(ValueError):
            self.journal.record("coordenador", "T-S", "strict", bad, "l", "r", strict=True)

    def test_historical_style_records_still_validate_leniently(self):
        legacy = valid_result(evidence=[{"criterion": "C1"}], status="blocked", blocking_issue=False)
        self.assertEqual(self.mod.validate(legacy), [])


class LockIdentityTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        global handoff
        import agent_handoff as handoff  # noqa: F811

    def test_a_live_pid_with_a_different_start_time_is_a_stale_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            start = handoff.process_start(os.getpid())
            self.assertIsNotNone(start)
            lock.write_text(f"pid={os.getpid()} nonce=a pstart={start}\n", encoding="utf-8")
            self.assertFalse(handoff.lock_is_stale(lock))  # same incarnation: really alive
            lock.write_text(f"pid={os.getpid()} nonce=a pstart={int(str(start)) + 12345}\n", encoding="utf-8")
            self.assertTrue(handoff.lock_is_stale(lock))  # pid reused by another process
            lock.write_text(f"pid={os.getpid()} nonce=a\n", encoding="utf-8")
            self.assertFalse(handoff.lock_is_stale(lock))  # legacy lock without start time: still treated as alive

    def test_unavailable_start_time_never_makes_a_live_lock_stale(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            lock.write_text(f"pid={os.getpid()} nonce=a pstart=unknown\n", encoding="utf-8")
            with patch.object(handoff, "process_start", return_value="456"):
                self.assertFalse(handoff.lock_is_stale(lock))  # unavailable -> available must not look like a different process
            lock.write_text(f"pid={os.getpid()} nonce=a pstart=123\n", encoding="utf-8")
            with patch.object(handoff, "process_start", return_value=None):
                self.assertFalse(handoff.lock_is_stale(lock))  # recorded but cannot be read now: keep the live owner
            with patch.object(handoff, "process_start", return_value="456"):
                self.assertTrue(handoff.lock_is_stale(lock))  # two real, different identities

    def test_release_needs_the_nonce_written_by_this_acquisition(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            self.assertTrue(handoff.take_lock(lock))
            self.assertIn("nonce=", lock.read_text(encoding="utf-8"))
            self.assertIn("pstart=", lock.read_text(encoding="utf-8"))
            lock.write_text(f"pid={os.getpid()} nonce=someone-else pstart=1\n", encoding="utf-8")
            handoff.release_lock(lock)
            self.assertTrue(lock.exists())  # same pid, other nonce: not ours
            lock.unlink()
            self.assertTrue(handoff.take_lock(lock))
            handoff.release_lock(lock)
            self.assertFalse(lock.exists())

    def test_stale_lock_with_reused_pid_is_taken_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            lock.write_text(f"pid={os.getpid()} nonce=a pstart=1\n", encoding="utf-8")
            self.assertTrue(handoff.take_lock(lock))
            handoff.release_lock(lock)


class LockContentionTests(unittest.TestCase):
    """C6/F1: an external reader (OneDrive, antivirus, a peer) holding the .lock open is contention, never a crash."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        global handoff
        import agent_handoff as handoff  # noqa: F811

    @staticmethod
    def hold_open(lock, seconds):
        """Keeps `lock` open (no FILE_SHARE_DELETE on Windows, so deleting it fails with WinError 32) for `seconds`."""
        import threading

        opened, done = threading.Event(), threading.Event()

        def work():
            with open(lock, "rb"):
                opened.set()
                done.wait(seconds)

        thread = threading.Thread(target=work)
        thread.start()
        opened.wait(5)
        return thread, done

    def stale(self, lock):
        lock.write_text(f"pid={2**22 + 4242} nonce=a\n", encoding="utf-8")  # a dead owner

    def test_takeover_while_a_reader_holds_the_lock_open_is_contention_not_an_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            self.stale(lock)
            thread, done = self.hold_open(lock, 2.5)  # longer than the old 6 retries (about 1 s)
            try:
                self.assertTrue(handoff.take_lock(lock, wait=15.0))  # no PermissionError; eventually owns it
            finally:
                done.set()
                thread.join()
            self.assertIn(f"pid={os.getpid()}", lock.read_text(encoding="utf-8"))
            handoff.release_lock(lock)
            self.assertFalse(lock.exists())

    def test_take_lock_never_reads_the_lock_outside_the_takeover_guard(self):
        """Review N3: the staleness read happens only while this contender holds the `.takeover` OS lock."""
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            self.stale(lock)
            guard = lock.with_name(lock.name + ".takeover")
            reads = []
            real = handoff.lock_is_stale

            def observed(path):
                probe = os.open(guard, os.O_CREAT | os.O_RDWR)
                try:
                    free = handoff._os_lock(probe)  # a second handle can lock only if nobody (us) holds the guard
                    if free:
                        handoff._os_unlock(probe)
                finally:
                    os.close(probe)
                reads.append("outside the guard" if free else "under the guard")
                return real(path)

            holder = os.open(guard, os.O_CREAT | os.O_RDWR)
            try:
                self.assertTrue(handoff._os_lock(holder))  # another contender is deciding right now
                with patch.object(handoff, "lock_is_stale", observed):
                    handoff._LAST_DECISION.clear()
                    self.assertFalse(handoff.take_lock(lock))  # contention: no read at all
                    self.assertEqual(reads, [])
            finally:
                handoff._os_unlock(holder)
                os.close(holder)
            with patch.object(handoff, "lock_is_stale", observed):
                handoff._LAST_DECISION.clear()
                self.assertTrue(handoff.take_lock(lock))
            self.assertEqual(reads, ["under the guard"])
            handoff.release_lock(lock)

    def test_a_thread_taking_the_lock_right_after_the_unlink_keeps_its_own_ownership(self):
        """The release must not wipe the nonce that another thread of this process registers as soon as the file is gone."""
        base = type(Path())

        hooks: list = []  # run once, right after the file is gone

        class Hooked(base):
            def unlink(self, missing_ok=False):
                super().unlink(missing_ok=missing_ok)
                while hooks:
                    hooks.pop()()

        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "x.lock"
            hooked = Hooked(tmp) / "x.lock"
            self.assertTrue(handoff.take_lock(plain))
            hooks.append(lambda: self.assertTrue(handoff.take_lock(plain)))  # the "other thread" wins the race window
            handoff.release_lock(hooked)
            self.assertTrue(plain.exists())  # the second owner's lock is intact
            handoff.release_lock(plain)  # ... and its own release still works
            self.assertFalse(plain.exists())

    def test_waiters_polling_the_guard_cannot_starve_a_release(self):
        """Review N3: many waiters polling `take_lock` in a tight loop still let the owner release within the limit."""
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            self.assertTrue(handoff.take_lock(lock))
            stop = threading.Event()
            waiters = [threading.Thread(target=lambda: [handoff.take_lock(lock) or time.sleep(0.0005) for _ in iter(stop.is_set, True)]) for _ in range(8)]
            [w.start() for w in waiters]
            try:
                time.sleep(0.05)
                started = time.monotonic()
                handoff.release_lock(lock, timeout=2.0)  # LockReleaseError if starved
                elapsed = time.monotonic() - started
            finally:
                stop.set()
                [w.join(10) for w in waiters]
            self.assertLess(elapsed, 2.0)

    def test_take_over_reports_false_on_a_sharing_violation_instead_of_raising(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            self.stale(lock)
            with patch.object(handoff, "_unlink", side_effect=PermissionError(32, "sharing violation")):
                self.assertFalse(handoff._take_over(lock, "pid=1 nonce=n\n"))
            self.assertTrue(handoff._take_over(lock, f"pid={os.getpid()} nonce=n\n"))  # next attempt works

    def test_release_retries_while_a_reader_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            self.assertTrue(handoff.take_lock(lock))
            thread, done = self.hold_open(lock, 1.0)
            try:
                handoff.release_lock(lock)  # waits for the reader, no exception
            finally:
                done.set()
                thread.join()
            self.assertFalse(lock.exists())

    def test_release_that_cannot_complete_is_a_typed_error_and_the_lock_is_not_forgotten(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            self.assertTrue(handoff.take_lock(lock))
            real_unlink = Path.unlink

            def stuck(self, *args, **kwargs):
                if self == lock:
                    raise PermissionError(32, "handle held forever")
                return real_unlink(self, *args, **kwargs)

            with patch.object(Path, "unlink", stuck):
                with self.assertRaises(handoff.LockReleaseError) as caught:
                    handoff.release_lock(lock, timeout=0.3)
            self.assertIn("lock_release_failed", str(caught.exception))
            self.assertTrue(lock.exists())  # never silently abandoned as released
            handoff.release_lock(lock)  # the ownership record survived: a later release succeeds
            self.assertFalse(lock.exists())

    def test_cli_reports_a_release_failure_with_exit_2_and_no_traceback(self):
        import contextlib
        import io
        from unittest.mock import patch

        def failing(args):
            raise handoff.LockReleaseError("lock_release_failed: x")

        err = io.StringIO()
        with patch.object(handoff, "cmd_handoff", failing), contextlib.redirect_stderr(err):
            code = handoff.main(["--root", ".", "handoff", "--task-id", "T", "--to", "HUMAN"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["code"], "lock_release_failed")
        self.assertNotIn("Traceback", err.getvalue())

    def test_concurrent_cycles_with_a_hammering_reader_never_raise(self):
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            stop, errors, peak, holders, guard = threading.Event(), [], [0], [], threading.Lock()

            def reader():
                while not stop.is_set():
                    try:
                        lock.read_bytes()
                    except OSError:
                        pass

            def cycle():
                try:
                    for _ in range(25):
                        while not handoff.take_lock(lock, wait=0.2):
                            pass
                        with guard:
                            holders.append(1)
                            peak[0] = max(peak[0], len(holders))
                        time.sleep(0.002)
                        with guard:
                            holders.pop()
                        handoff.release_lock(lock)
                except BaseException as exc:  # noqa: BLE001 - the test reports any escape
                    errors.append(repr(exc))

            readers = [threading.Thread(target=reader) for _ in range(2)]
            workers = [threading.Thread(target=cycle) for _ in range(4)]
            for thread in readers + workers:
                thread.start()
            for thread in workers:
                thread.join(120)
            stop.set()
            for thread in readers:
                thread.join(5)
            self.assertEqual(errors, [])
            self.assertEqual(peak[0], 1)


if __name__ == "__main__":
    unittest.main()
