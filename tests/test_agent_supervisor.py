"""Tests for the 02C supervisor.  Only fake CLIs are executed: no provider, no network.

Run with: py -3 -m unittest tests.test_agent_supervisor   (or pytest, which also works)
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import agent_handoff as handoff  # noqa: E402
from supervisor import config as cfg  # noqa: E402
from supervisor import contract, monitor  # noqa: E402
from supervisor.engine import Supervisor, redact  # noqa: E402
from supervisor.runner import ProcessRunner, ProcessSpec  # noqa: E402
from supervisor.workspace import take_snapshot  # noqa: E402
from supervisor.states import ROUTE, InvalidTransition, State, check_transition, decide  # noqa: E402
from supervisor.store import RunStore, StoreError  # noqa: E402

FAKE = ROOT / "tests" / "fakes" / "fake_agent.py"
CLI = SCRIPTS / "agent_supervisor.py"
ALLOW_ALL = lambda request: True  # noqa: E731


def git(cwd, *argv):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv], cwd=cwd, check=True, capture_output=True)


def make_repo(path: Path) -> Path:
    git(path, "init", "-q")
    (path / ".gitignore").write_text(".chat-decisions/\n", encoding="utf-8")
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "base")
    return path


def agent(role, scenario="pass", extra=(), ownership=(), **kw):
    args = [str(FAKE), "--scenario", scenario, "--role", "{role}", "--task-id", "{task_id}", *extra]
    return {"provider": "fake", "executable": sys.executable, "model": "fake-model", "args": args, "timeout_seconds": 30, "ownership": list(ownership), **kw}


def raw_config(per_role=None, limits=None, code_write="out/a.txt"):
    agents = {r: agent(r) for r in ROUTE}
    agents["code"] = agent("code", extra=["--write", code_write] if code_write else [], ownership=["out/*"])
    for role, value in (per_role or {}).items():
        agents[role] = value
    return {"run": {"max_iterations": 2, "max_attempts": 2, **(limits or {})}, "agents": agents}


def cancel_when_tree_exists(pid_file, cancel, safety_seconds=60.0):
    """Sets `cancel` once the fake agent wrote both pids (parent and child). The safety timeout also sets it, so a run that never
    spawns still ends (and then fails the test visibly) instead of hanging."""

    def watch():
        deadline = time.monotonic() + safety_seconds
        while time.monotonic() < deadline:
            try:
                if len(pid_file.read_text().split()) >= 2:
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.02)
        cancel.set()

    threading.Thread(target=watch, daemon=True).start()


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        repo = Path(self._tmp.name) / "repo"
        repo.mkdir()
        self.root = make_repo(repo.resolve())
        self.aux = Path(self._tmp.name) / "aux"  # fake-agent counters/pids live outside the repo
        self.aux.mkdir()
        state_dir = Path(self._tmp.name) / "state"  # the per-user cancel key never touches the real profile in tests
        old = os.environ.get("GODOT_AI_HARNESS_STATE")
        os.environ["GODOT_AI_HARNESS_STATE"] = str(state_dir)
        self.addCleanup(lambda: os.environ.pop("GODOT_AI_HARNESS_STATE", None) if old is None else os.environ.__setitem__("GODOT_AI_HARNESS_STATE", old))

    def sup(self, raw=None, **kw):
        config = cfg.parse_config(raw or raw_config(), test_mode=True)
        kw.setdefault("authorizer", ALLOW_ALL)
        return Supervisor(self.root, config, **kw)

    def run_all(self, raw=None, **kw):
        return self.sup(raw, **kw).start("T-1", "pedido de teste")

    def reason(self, run):
        return (run.get("reason") or {}).get("code")

    def journal_results(self, role):
        return sorted((self.root / ".chat-decisions" / role).glob("AGENT_RESULT_*.json"))


class StateMachineTests(unittest.TestCase):
    def test_terminal_states_have_no_exit_and_route_is_fixed(self):
        for terminal in (State.AWAITING_HUMAN, State.BLOCKED, State.FAILED, State.ABORTED, State.ITERATION_LIMIT_EXCEEDED):
            with self.assertRaises(InvalidTransition):
                check_transition(terminal, State.RUNNING)
        with self.assertRaises(InvalidTransition):
            check_transition(State.PENDING, State.RUNNING)  # authorization cannot be skipped
        self.assertEqual(ROUTE, ("coordenador", "orquestrador", "code", "reviewer", "qa", "gate"))

    def test_decisions(self):
        ok = {"status": "reviewed", "verdict": "pass", "next_agent": "QA", "blocking_issue": False}
        self.assertEqual(decide("reviewer", ok, 0, 2).role, "qa")
        fail = {"status": "changes_required", "verdict": "fail", "next_agent": "Code", "blocking_issue": False}
        self.assertEqual((decide("qa", fail, 0, 2).role, decide("qa", fail, 0, 2).iteration), ("code", 1))
        self.assertEqual(decide("qa", fail, 2, 2).kind, "limit")
        self.assertEqual(decide("gate", {**ok, "status": "evaluated", "next_agent": "HUMAN"}, 0, 2).kind, "human")
        self.assertEqual(decide("gate", {**ok, "status": "evaluated", "next_agent": "Code"}, 0, 2).kind, "blocked")
        self.assertEqual(decide("reviewer", {**ok, "verdict": "inconclusive"}, 0, 2).kind, "blocked")
        self.assertEqual(decide("code", {"status": "implemented", "verdict": None, "next_agent": "Reviewer", "blocking_issue": True}, 0, 2).kind, "blocked")


class ConfigTests(unittest.TestCase):
    def errors(self, raw, test_mode=False):
        with self.assertRaises(cfg.ConfigError) as caught:
            cfg.parse_config(raw, test_mode=test_mode)
        return " | ".join(caught.exception.errors)

    def real(self, **override):
        agent_cfg = {"provider": "claude", "executable": "claude", "model": "claude-sonnet-5-5", "args": ["-p", "--model", "{model}"], "ownership": ["out/*"]}
        agent_cfg.update(override)
        return {"agents": {"code": agent_cfg}}

    def test_valid_real_config_and_example_file(self):
        self.assertEqual(cfg.parse_config(self.real()).agents["code"].model, "claude-sonnet-5-5")
        loaded = cfg.load_config(ROOT / "docs" / "harness" / "supervisor.example.toml")
        self.assertEqual(set(loaded.agents), set(ROUTE))
        self.assertEqual(loaded.agents["qa"].provider, "antigravity")

    def test_provider_and_model_family_are_enforced_without_fallback(self):
        self.assertIn("provider deve ser", self.errors(self.real(provider="codex")))
        self.assertIn("família", self.errors(self.real(model="gpt-6.1-sol")))
        self.assertIn("fora da matriz", self.errors(self.real(model="claude-haiku-5-5")))
        self.assertIn("alternate_justification", self.errors(self.real(model="claude-opus-5-5")))
        self.assertTrue(cfg.parse_config(self.real(model="claude-opus-5-5", alternate_justification="complexidade real")))

    def test_fake_provider_only_in_test_mode(self):
        raw = {"agents": {"reviewer": agent("reviewer")}}
        self.assertIn("modo de teste", self.errors(raw))
        self.assertTrue(cfg.parse_config(raw, test_mode=True))

    def test_bypass_flags_shells_shims_and_secrets_are_refused(self):
        for bad in (["--dangerously-skip-permissions"], ["--permission-mode", "bypassPermissions"], ["--permission-mode=auto"], ["--mode", "auto"], ["-c", "approval_policy=never"], ["--yolo"]):
            self.assertIn("recusado", self.errors(self.real(args=bad)), bad)
        self.assertIn("recusado", self.errors({"agents": {"reviewer": {"provider": "codex", "executable": "codex", "model": "gpt-6.1-sol", "args": ["exec", "--dangerously-bypass-approvals-and-sandbox"]}}}))
        self.assertIn("shell", self.errors(self.real(executable="powershell")))
        self.assertIn("shims", self.errors(self.real(executable="claude.cmd")))
        self.assertIn("sensível", self.errors(self.real(env_allow=["PATH", "ANTHROPIC_API_KEY"])))
        self.assertIn("placeholder desconhecido", self.errors(self.real(args=["{secret}"])))

    def test_codex_requires_explicit_read_only_and_code_requires_ownership(self):
        codex = {"provider": "codex", "executable": "codex", "model": "gpt-6.1-sol", "args": ["exec", "-m", "{model}"]}
        self.assertIn("read-only", self.errors({"agents": {"reviewer": codex}}))
        self.assertTrue(cfg.parse_config({"agents": {"reviewer": {**codex, "args": ["exec", "-m", "{model}", "-s", "read-only"]}}}))
        self.assertIn("ownership", self.errors(self.real(ownership=[])))
        self.assertIn("ownership", self.errors(self.real(ownership=["../x"])))

    def test_executable_and_model_are_bound_to_provider_and_validated_model(self):
        codex = {"provider": "codex", "model": "gpt-6.1-sol", "executable": "codex", "args": ["exec", "-m", "{model}", "-s", "read-only"]}
        self.assertIn("não pertence ao provider", self.errors({"agents": {"reviewer": {**codex, "executable": "claude.exe"}}}))
        self.assertIn("difere do modelo validado", self.errors({"agents": {"reviewer": {**codex, "args": ["exec", "-m", "gpt-UNAPPROVED", "-s", "read-only"]}}}))
        self.assertIn("exatamente uma vez", self.errors({"agents": {"reviewer": {**codex, "args": ["exec", "-s", "read-only"]}}}))
        self.assertIn("exatamente uma vez", self.errors({"agents": {"reviewer": {**codex, "args": ["exec", "-m", "{model}", "--model", "gpt-x", "-s", "read-only"]}}}))
        self.assertIn("override", self.errors({"agents": {"reviewer": {**codex, "args": ["exec", "-m", "{model}", "-c", "model=gpt-x", "-s", "read-only"]}}}))
        self.assertIn("não pertence ao provider", self.errors(self.real(executable="codex")))
        self.assertTrue(cfg.parse_config(self.real(args=["-p", "--model=claude-sonnet-5-5"])))

    def test_only_code_and_qa_caches_may_have_write_ownership(self):
        codex = {"provider": "codex", "model": "gpt-6.1-sol", "executable": "codex", "args": ["exec", "-m", "{model}", "-s", "read-only"]}
        self.assertIn("somente leitura", self.errors({"agents": {"reviewer": {**codex, "ownership": ["**"]}}}))
        self.assertIn("curinga", self.errors(self.real(ownership=["**"])))
        qa = {"provider": "antigravity", "model": "gemini-3.8-flash-medium", "executable": "agy", "args": ["--model", "{model}"]}
        self.assertIn("cache", self.errors({"agents": {"qa": {**qa, "ownership": ["src/*"]}}}))
        self.assertTrue(cfg.parse_config({"agents": {"qa": {**qa, "ownership": ["**/__pycache__/*"]}}}))

    def test_limits_and_unknown_role(self):
        self.assertIn("max_attempts", self.errors({**self.real(), "run": {"max_attempts": 0}}))
        self.assertIn("papel desconhecido", self.errors({"agents": {"intruso": {}}}))
        self.assertIn("retry_on", self.errors({**self.real(), "run": {"retry_on": ["contract_invalid"]}}))


class DryRunTests(Base):
    def test_plan_starts_no_process_and_writes_nothing(self):
        class Boom:
            def run(self, *a, **k):
                raise AssertionError("dry-run não pode iniciar processo")

        report = self.sup(runner=Boom()).plan("T-1")
        self.assertFalse(report["process_started"])
        self.assertTrue(report["ready"])
        self.assertEqual([s["role"] for s in report["steps"]], list(ROUTE))
        self.assertFalse((self.root / ".chat-decisions").exists())

    def test_plan_reports_missing_cli_and_unconfigured_role(self):
        report = self.sup(which=lambda name: None).plan("T-1")
        self.assertFalse(report["ready"])
        self.assertIn("não encontrado", report["steps"][0]["problems"][0])
        partial = cfg.parse_config({"agents": {"gate": agent("gate")}}, test_mode=True)
        self.assertFalse(Supervisor(self.root, partial).plan("T-1")["ready"])


class FullRouteTests(Base):
    def test_fake_route_runs_in_order_and_stops_at_human(self):
        run = self.run_all()
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        self.assertEqual([s["role"] for s in run["steps"]], list(ROUTE))
        for role in ROUTE:
            files = self.journal_results(role)
            self.assertEqual(len(files), 1, role)
            result = handoff.load_json(files[0])
            self.assertEqual(result["human_approval"], "pending")
            self.assertFalse(result["commit_performed"] or result["push_performed"])
            self.assertEqual(handoff.validate({k: v for k, v in result.items()}), [])
            self.assertTrue(list((self.root / ".chat-decisions" / role).glob("prompt-log_*.md")))
            self.assertTrue(list((self.root / ".chat-decisions" / role).glob("prompt-resume_*.md")))
        index = handoff.load_json(self.root / ".chat-decisions" / "index.json")
        self.assertEqual(index["tasks"]["T-1"]["role"], "gate")
        self.assertEqual(index["tasks"]["T-1"]["next_agent"], "HUMAN")
        store = RunStore(self.root, "T-1", run["run_id"])
        self.assertTrue(store.verify_events())
        self.assertEqual((self.root / "out" / "a.txt").read_text(encoding="utf-8").strip(), "written by fake code #1")

    def test_human_is_a_resting_state_not_an_authorization(self):
        run = self.run_all()
        self.assertEqual(run["reason"]["code"], "awaiting_human")
        with self.assertRaises(StoreError):
            self.sup().resume("T-1", run["run_id"])
        self.assertEqual(handoff.load_json(self.journal_results("gate")[0])["human_approval"], "pending")

    def test_journal_is_compatible_with_02b_handoff_and_validate(self):
        run = self.run_all()
        self.assertEqual(run["state"], "AWAITING_HUMAN")
        done = subprocess.run([sys.executable, str(SCRIPTS / "agent_handoff.py"), "--root", str(self.root), "handoff", "--task-id", "T-1", "--to", "HUMAN"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        package = json.loads(done.stdout)
        # T02C-HARDENING-001: criteria are carried forward (was ["gate-criterio"], which let earlier criteria vanish)
        self.assertEqual(package["criteria"], ["coordenador-criterio", "orquestrador-criterio", "code-criterio", "reviewer-criterio", "qa-criterio", "gate-criterio"])
        self.assertTrue(package["baseline"]["available"])
        self.assertIn("Supervisor run", package["resume"])
        checked = subprocess.run([sys.executable, str(SCRIPTS / "agent_handoff.py"), "validate", str(self.journal_results("code")[0])], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stdout)


class ConfigurabilityTests(Base):
    def test_models_and_executables_come_from_config(self):
        raw = raw_config()
        raw["agents"]["reviewer"]["model"] = "modelo-x"
        run = self.run_all(raw)
        self.assertEqual(run["state"], "AWAITING_HUMAN")
        recorded = handoff.load_json(self.journal_results("reviewer")[0])
        self.assertEqual(recorded["metadata"]["supervisor"]["model_configured"], "modelo-x")
        self.assertFalse(recorded["metadata"]["supervisor"]["runtime_model_verified"])

    def test_missing_cli_blocks_without_fallback(self):
        called = []

        class Spy:
            def run(self, *a, **k):
                called.append(a)

        run = self.sup(which=lambda name: None, runner=Spy()).start("T-1", "x")
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "executable_missing"))
        self.assertEqual(called, [])

    def test_unconfigured_role_in_route_is_refused_before_any_write(self):
        partial = cfg.parse_config({"agents": {"coordenador": agent("coordenador")}}, test_mode=True)
        with self.assertRaises(StoreError):
            Supervisor(self.root, partial).start("T-1", "x")
        self.assertFalse((self.root / ".chat-decisions").exists())


class AuthorizationTests(Base):
    def test_default_authorizer_denies_and_run_rests_before_any_process(self):
        config = cfg.parse_config(raw_config(), test_mode=True)
        run = Supervisor(self.root, config).start("T-1", "x")
        self.assertEqual(run["state"], "AWAITING_AUTHORIZATION")
        self.assertEqual(run["steps"][0]["attempts"], [])

    def test_per_role_authorization_pauses_then_resume_continues_without_duplicates(self):
        raw = raw_config(per_role={"coordenador": agent("coordenador", extra=["--state-file", str(self.aux / "c.count")])})
        first = self.sup(raw, authorizer=lambda r: r.role == "coordenador").start("T-1", "x")
        self.assertEqual(first["state"], "AWAITING_AUTHORIZATION")
        self.assertEqual(first["steps"][-1]["role"], "orquestrador")
        done = self.sup(raw).resume("T-1", first["run_id"])
        self.assertEqual(done["state"], "AWAITING_HUMAN", done.get("reason"))
        self.assertEqual(len(self.journal_results("coordenador")), 1)
        self.assertEqual((self.aux / "c.count").read_text(), "1")


class FailureTests(Base):
    def one(self, scenario, role="coordenador", limits=None, extra=()):
        raw = raw_config(per_role={role: agent(role, scenario, extra=extra, timeout_seconds=1.5)}, limits=limits)
        return self.run_all(raw)

    def test_process_failure_is_retried_up_to_the_limit_then_fails(self):
        run = self.one("exit1")
        self.assertEqual((run["state"], self.reason(run)), ("FAILED", "process_failed"))
        self.assertEqual(len(run["steps"][0]["attempts"]), 2)
        self.assertEqual(self.journal_results("coordenador"), [])

    def test_transient_failure_recovers_via_bounded_retry(self):
        run = self.one("flaky", extra=["--state-file", str(self.aux / "f.count"), "--fail-times", "1"])
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        self.assertEqual([a["classification"] for a in run["steps"][0]["attempts"]], ["process_failed", "ok"])

    def test_no_retry_when_not_classified_as_retryable(self):
        run = self.one("exit1", limits={"retry_on": []})
        self.assertEqual(len(run["steps"][0]["attempts"]), 1)
        self.assertEqual(run["state"], "FAILED")

    def test_timeout_kills_the_whole_process_tree(self):
        pids = self.aux / "pids.txt"
        run = self.one("hang", limits={"max_attempts": 1}, extra=["--pid-file", str(pids)])
        self.assertEqual((run["state"], self.reason(run)), ("FAILED", "timeout"))
        self.assertTrue(run["steps"][0]["attempts"][0]["duration_seconds"] < 10)
        parent, child = map(int, pids.read_text().split())
        for pid in (parent, child):
            self.assertTrue(self.wait_dead(pid), f"PID {pid} sobreviveu ao timeout")

    def test_cancellation_aborts_and_kills_the_tree(self):
        pids = self.aux / "pids.txt"
        cancel = threading.Event()
        raw = raw_config(per_role={"coordenador": agent("coordenador", "hang", extra=["--pid-file", str(pids)], timeout_seconds=60)})
        cancel_when_tree_exists(pids, cancel)  # E2: trigger = the pid-file exists (not a fixed 1.5 s), with a safety timeout
        run = self.run_all(raw, cancel_event=cancel)
        self.assertEqual(run["state"], "ABORTED", run.get("reason"))
        self.assertEqual(run["steps"][0]["attempts"][0]["classification"], "cancelled")
        for pid in map(int, pids.read_text().split()):
            self.assertTrue(self.wait_dead(pid))

    def assert_cancelled_before_any_process(self, run):
        self.assertEqual(run["state"], "ABORTED", run.get("reason"))
        self.assertEqual(self.reason(run), "cancelled")
        self.assertEqual(sum(len(step["attempts"]) for step in run["steps"]), 0)  # 0 processes started
        events = RunStore(self.root, "T-1", run["run_id"]).read_events()
        self.assertFalse([e for e in events if e["type"] == "process_started"])
        self.assertFalse((self.aux / "pids.txt").exists())

    def test_cancellation_before_the_spawn_aborts_with_no_process_and_no_exception(self):
        cancel = threading.Event()
        cancel.set()  # already requested when the run begins
        raw = raw_config(per_role={"coordenador": agent("coordenador", "hang", extra=["--pid-file", str(self.aux / "pids.txt")], timeout_seconds=60)})
        self.assert_cancelled_before_any_process(self.run_all(raw, cancel_event=cancel))

    def test_cancellation_arriving_during_the_preparation_snapshots_aborts_before_the_spawn(self):
        cancel = threading.Event()
        calls = []

        def snapshotter(root):
            calls.append(1)
            snap = take_snapshot(root)
            if len(calls) == 2:
                cancel.set()  # lands while the engine is still preparing the first attempt
            return snap

        raw = raw_config(per_role={"coordenador": agent("coordenador", "hang", extra=["--pid-file", str(self.aux / "pids.txt")], timeout_seconds=60)})
        self.assert_cancelled_before_any_process(self.run_all(raw, cancel_event=cancel, snapshotter=snapshotter))

    def test_failure_in_on_start_still_kills_the_started_tree(self):
        seen = []

        def failing_on_start(pid):
            seen.append(pid)
            raise OSError("não consegui persistir o PID")

        spec = ProcessSpec([sys.executable, "-c", "import time; time.sleep(600)"], str(self.root), dict(os.environ), None, 60, 4096)
        with self.assertRaises(OSError):
            ProcessRunner().run(spec, lambda: False, failing_on_start)
        self.assertTrue(self.wait_dead(seen[0]), "filho sobreviveu à falha de on_start")

    def test_failed_job_assignment_kills_the_unassigned_child_and_never_hangs(self):
        import io
        from unittest.mock import patch

        from supervisor import runner as rr

        class Proc:
            def __init__(self):
                self.pid, self.alive, self.returncode = 123, True, None
                self.stdin, self.stdout, self.stderr = io.BytesIO(), io.BytesIO(), io.BytesIO()
                self.killed = 0

            def poll(self):
                return None if self.alive else 1

            def kill(self):
                self.killed += 1
                self.alive, self.returncode = False, 1

            def wait(self, timeout=None):
                if self.alive:
                    raise AssertionError("esperou processo vivo sem limite")
                return 1

        class Job:
            def __init__(self, fail):
                self.fail, self.assigned, self.closed = fail, False, False

            def assign(self, proc):
                if self.fail:
                    raise rr.IsolationError("assign failed")
                self.assigned = True

            def terminate(self):
                pass  # an unassigned (or empty) job terminates nothing

            def close(self):
                self.closed = True

        spec = ProcessSpec(["FAKE"], ".", {}, None, 1, 1024)
        for fail, expected_error in ((True, rr.IsolationError), (False, OSError)):
            proc, job = Proc(), Job(fail)
            with patch.object(rr.subprocess, "Popen", return_value=proc), patch.object(rr, "_WindowsJob", return_value=job), patch.object(rr.os, "name", "nt"):
                with self.assertRaises(expected_error):
                    rr.ProcessRunner().run(spec, lambda: False, lambda pid: (_ for _ in ()).throw(OSError("persistência falhou")))
            self.assertFalse(proc.alive, f"fail={fail}: filho continuou vivo")
            self.assertTrue(job.closed)

    def cleanup_doubles(self):
        import io

        from supervisor import runner as rr

        class Proc:
            pid, returncode = 123, None

            def __init__(self, kill_error=None, wait_times_out=False):
                self.stdin, self.stdout, self.stderr = io.BytesIO(), io.BytesIO(), io.BytesIO()
                self.kill_error, self.wait_times_out = kill_error, wait_times_out

            def poll(self):
                return None

            def kill(self):
                if self.kill_error:
                    raise self.kill_error

            def wait(self, timeout=None):
                if self.wait_times_out:
                    raise rr.subprocess.TimeoutExpired("FAKE", timeout or 0)
                return 0

        class Job:
            closed = False

            def __init__(self, fail_assign=True):
                self.fail_assign = fail_assign

            def assign(self, proc):
                if self.fail_assign:
                    raise rr.IsolationError("assign failed")

            def terminate(self):
                pass

            def close(self):
                self.closed = True

        return rr, Proc, Job

    def test_kill_oserror_still_closes_job_and_pipes_and_reports_the_pid(self):
        from unittest.mock import patch

        rr, Proc, Job = self.cleanup_doubles()
        proc, job = Proc(kill_error=OSError("kill failed")), Job()
        with patch.object(rr.subprocess, "Popen", return_value=proc), patch.object(rr, "_WindowsJob", return_value=job), patch.object(rr.os, "name", "nt"):
            with self.assertRaises(rr.ProcessCleanupError) as caught:
                rr.ProcessRunner().run(ProcessSpec(["FAKE"], ".", {}, None, 1, 1024))
        self.assertEqual(caught.exception.pid, 123)
        self.assertIn("kill falhou", caught.exception.problems[0])
        self.assertTrue(job.closed)
        self.assertTrue(all(stream.closed for stream in (proc.stdin, proc.stdout, proc.stderr)))
        self.assertIsInstance(caught.exception.__context__, rr.IsolationError)  # the original error is not lost

    def test_wait_timeout_after_assign_failure_is_reported_not_swallowed(self):
        from unittest.mock import patch

        rr, Proc, Job = self.cleanup_doubles()
        proc, job = Proc(wait_times_out=True), Job()
        with patch.object(rr.subprocess, "Popen", return_value=proc), patch.object(rr, "_WindowsJob", return_value=job), patch.object(rr.os, "name", "nt"):
            with self.assertRaises(rr.ProcessCleanupError) as caught:
                rr.ProcessRunner().run(ProcessSpec(["FAKE"], ".", {}, None, 1, 1024))
        self.assertIn("não encerrou", caught.exception.problems[0])
        self.assertTrue(job.closed)

    def test_engine_blocks_with_pid_when_the_process_cannot_be_killed(self):
        from supervisor.runner import ProcessCleanupError

        class Unkillable:
            calls = 0

            def run(_inner, spec, cancel, on_start):
                _inner.calls += 1
                raise ProcessCleanupError(4242, ["kill falhou: OSError"])

        runner = Unkillable()
        run = self.run_all(runner=runner)
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "process_unkillable"))
        attempt = run["steps"][0]["attempts"][0]
        self.assertEqual((attempt["pid"], attempt["classification"]), (4242, "process_unkillable"))
        self.assertEqual(runner.calls, 1)  # never retried
        self.assertIn("process_unkillable", run["reason"]["detail"])

    def test_spawn_failure_blocks(self):
        raw = raw_config(per_role={"coordenador": {**agent("coordenador"), "executable": str(self.root / "inexistente.exe")}})
        run = self.run_all(raw, which=lambda name: name)
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "spawn_failed"))

    @staticmethod
    def wait_dead(pid, seconds=5):
        end = time.time() + seconds
        while time.time() < end:
            if not handoff.pid_alive(pid):
                return True
            time.sleep(0.1)
        return False


class ContractTests(Base):
    def test_invalid_outputs_block_and_are_never_recorded(self):
        for scenario, needle in (("garbage", "contract_missing"), ("nan", "contract_missing"), ("two", "contract_ambiguous"), ("wrong_role", "role"), ("approve", "human_approval"), ("commit", "policy")):
            with self.subTest(scenario=scenario):
                self.tearDown_state()
                raw = raw_config(per_role={"coordenador": agent("coordenador", scenario)})
                run = self.run_all(raw)
                self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "contract_invalid"))
                self.assertIn(needle, run["reason"]["detail"])
                self.assertEqual(self.journal_results("coordenador"), [])

    def tearDown_state(self):
        import shutil

        shutil.rmtree(self.root / ".chat-decisions", ignore_errors=True)

    def test_exit_zero_alone_is_not_acceptance(self):
        run = self.run_all(raw_config(per_role={"coordenador": agent("coordenador", "garbage")}))
        self.assertEqual(run["steps"][0]["attempts"][0]["exit_code"], 0)
        self.assertEqual(run["state"], "BLOCKED")

    def evidence_result(self, ev, role="reviewer", status="reviewed", **extra):
        evidence = [{"criterion": "A5", "semantic_verdict": ev}, {"criterion": "A6", "semantic_verdict": "pass"}]
        return {"protocol": "AGENT_RESULT", "role": role, "task_id": "T", "status": status, "verdict": "pass", "next_agent": "QA", "scope_changed": False, "blocking_issue": False,
                "changed_files": [], "evidence": evidence, "limitations": [], "commit_performed": False, "push_performed": False, "human_approval": "pending", **extra}

    def test_a_passing_verdict_cannot_contradict_its_own_evidence(self):
        for verdict in ("fail", "inconclusive"):
            result, errors = contract.validate_contract("reviewer", "T", [self.evidence_result(verdict)])
            self.assertIsNone(result)
            self.assertIn("contradiz", errors[0])
        self.assertEqual(contract.validate_contract("reviewer", "T", [self.evidence_result("pass")])[1], [])
        self.assertIn("semantic_verdict", contract.validate_contract("reviewer", "T", [self.evidence_result("talvez")])[1][0])

    def test_code_may_report_inconclusive_but_not_failed_evidence(self):
        base = self.evidence_result("inconclusive", role="code", status="implemented", next_agent="Reviewer", verdict=None)
        self.assertEqual(contract.validate_contract("code", "T", [base])[1], [])
        failing = self.evidence_result("fail", role="code", status="implemented", next_agent="Reviewer", verdict=None)
        self.assertIn("contradiz", contract.validate_contract("code", "T", [failing])[1][0])

    def test_required_criteria_need_passing_evidence(self):
        ok = self.evidence_result("pass")
        self.assertEqual(contract.validate_contract("reviewer", "T", [ok], ("A5", "A6"))[1], [])
        errors = contract.validate_contract("reviewer", "T", [ok], ("A5", "A7"))[1]
        self.assertIn("A7", errors[0])

    def test_judge_with_failing_evidence_is_blocked_end_to_end(self):
        class Lying(ProcessRunner):
            def run(_inner, spec, cancel, on_start):
                outcome = super().run(spec, cancel, on_start)
                if "reviewer" in spec.argv:
                    data = contract.extract_results(outcome.stdout.decode("utf-8", "replace"))[0]
                    data["evidence"][0]["semantic_verdict"] = "fail"
                    outcome.stdout = json.dumps(data).encode()
                return outcome

        run = self.run_all(runner=Lying())
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "contract_invalid"))
        self.assertEqual(self.journal_results("reviewer"), [])

    def test_extraction_is_strict(self):
        self.assertEqual(contract.extract_results('texto {"protocol": "AGENT_RESULT", "a": NaN}'), [])
        self.assertEqual(len(contract.extract_results('x {"protocol":"AGENT_RESULT"} y {"other":1}')), 1)
        self.assertIn("contract_missing", contract.validate_contract("code", "T", [])[1][0])


class OwnershipTests(Base):
    def test_guard_ignores_patterns_for_read_only_roles_and_non_cache_qa(self):
        from supervisor.workspace import ownership_violations

        self.assertTrue(ownership_violations("reviewer", ["src/x.py"], ("**",), False))
        self.assertTrue(ownership_violations("gate", ["src/x.py"], ("src/*",), False))
        self.assertTrue(ownership_violations("qa", ["src/x.py"], ("src/*",), False))
        self.assertEqual(ownership_violations("qa", ["a/__pycache__/x.pyc"], ("**/__pycache__/*",), False), [])
        self.assertEqual(ownership_violations("code", ["out/a.txt"], ("out/*",), False), [])

    def test_read_only_role_that_writes_is_blocked(self):
        run = self.run_all(raw_config(per_role={"reviewer": agent("reviewer", extra=["--write", "out/hack.txt", "--declare", "-"])}))
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "ownership_violation"))
        self.assertIn("reviewer alterou fora do ownership", run["reason"]["detail"])
        self.assertEqual(self.journal_results("reviewer"), [])

    def test_code_outside_ownership_is_blocked(self):
        run = self.run_all(raw_config(code_write="docs_x/b.txt"))
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "ownership_violation"))
        self.assertEqual(self.journal_results("code"), [])

    def test_code_declaration_must_match_git(self):
        raw = raw_config()
        raw["agents"]["code"]["args"] += ["--declare", "out/other.txt"]
        run = self.run_all(raw)
        self.assertEqual(self.reason(run), "ownership_violation")
        self.assertIn("não declaradas", run["reason"]["detail"])

    def test_preexisting_dirty_files_are_not_blamed_on_the_agent(self):
        (self.root / "base.txt").write_text("sujo antes\n", encoding="utf-8")
        run = self.run_all()
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))

    def test_a_commit_by_an_agent_is_blocked(self):
        class Committing(ProcessRunner):
            def run(_inner, spec, cancel, on_start):
                outcome = super().run(spec, cancel, on_start)
                if "--role" in spec.argv and spec.argv[spec.argv.index("--role") + 1] == "reviewer":
                    (self.root / "x.txt").write_text("x", encoding="utf-8")
                    git(self.root, "add", "x.txt")
                    git(self.root, "commit", "-q", "-m", "indevido")
                return outcome

        run = self.run_all(runner=Committing())
        self.assertEqual(self.reason(run), "ownership_violation")
        self.assertIn("HEAD mudou", run["reason"]["detail"])


class IterationTests(Base):
    def test_reviewer_failure_returns_to_code_once_then_passes(self):
        raw = raw_config(per_role={"reviewer": agent("reviewer", "judge_fail_once", extra=["--state-file", str(self.aux / "r.count")])})
        run = self.run_all(raw)
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        self.assertEqual([(s["role"], s["iteration"]) for s in run["steps"]], [("coordenador", 0), ("orquestrador", 0), ("code", 0), ("reviewer", 0), ("code", 1), ("reviewer", 1), ("qa", 1), ("gate", 1)])
        self.assertEqual(len(self.journal_results("code")), 2)

    def test_always_failing_judge_hits_the_explicit_limit(self):
        raw = raw_config(per_role={"qa": agent("qa", "always_fail")}, limits={"max_iterations": 2})
        run = self.run_all(raw)
        self.assertEqual(run["state"], "ITERATION_LIMIT_EXCEEDED")
        self.assertEqual(max(s["iteration"] for s in run["steps"]), 2)
        self.assertEqual(len([s for s in run["steps"] if s["role"] == "qa"]), 3)

    def test_zero_iterations_means_no_return_to_code(self):
        raw = raw_config(per_role={"reviewer": agent("reviewer", "always_fail")}, limits={"max_iterations": 0})
        self.assertEqual(self.run_all(raw)["state"], "ITERATION_LIMIT_EXCEEDED")

    def test_inconclusive_verdict_blocks_instead_of_looping(self):
        run = self.run_all(raw_config(per_role={"gate": agent("gate", "inconclusive")}))
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "agent_blocked"))


class ResumeTests(Base):
    def paused(self):
        sup = self.sup(authorizer=lambda r: r.role == "coordenador")
        return sup.start("T-1", "x")

    def paused_first(self):
        """Run resting before the very first process (nothing authorized)."""
        return self.sup(authorizer=lambda r: False).start("T-1", "x")

    def test_head_or_tree_drift_blocks_resume(self):
        run = self.paused()
        (self.root / "intruso.txt").write_text("novo", encoding="utf-8")
        blocked = self.sup().resume("T-1", run["run_id"])
        self.assertEqual((blocked["state"], self.reason(blocked)), ("BLOCKED", "drift"))
        self.assertEqual(len(self.journal_results("orquestrador")), 0)

    def test_head_divergence_blocks_resume(self):
        run = self.paused()
        (self.root / "nova.txt").write_text("c", encoding="utf-8")
        git(self.root, "add", "nova.txt")
        git(self.root, "commit", "-q", "-m", "outro")
        self.assertEqual(self.reason(self.sup().resume("T-1", run["run_id"])), "drift")

    def test_crash_after_journal_write_is_adopted_not_duplicated(self):
        class Crash(BaseException):
            pass

        counter = self.aux / "c.count"
        raw = raw_config(per_role={"coordenador": agent("coordenador", extra=["--state-file", str(counter)])})
        first = self.sup(raw)
        real_record = first.journal.record

        def record_then_die(*a, **k):
            real_record(*a, **k)
            raise Crash()

        first.journal.record = record_then_die
        with self.assertRaises(Crash):
            first.start("T-1", "x")
        run_id = monitor.status(self.root)["runs"][0]["run_id"]
        self.assertEqual(monitor.status(self.root, "T-1", run_id)["state"], "VALIDATING")
        done = self.sup(raw).resume("T-1", run_id)
        self.assertEqual(done["state"], "AWAITING_HUMAN", done.get("reason"))
        self.assertEqual(len(self.journal_results("coordenador")), 1)
        self.assertEqual(counter.read_text(), "1")  # the process was not launched twice
        self.assertIn("record_adopted", [e["type"] for e in RunStore(self.root, "T-1", run_id).read_events()])

    def test_live_pid_from_interrupted_attempt_blocks_relaunch(self):
        run = self.paused_first()
        store = RunStore(self.root, "T-1", run["run_id"])
        state = store.load_state()
        state.update({"state": "RUNNING", "current": 0})
        state["steps"][0]["attempts"] = [{"n": 1, "pid": os.getpid(), "completed": False, "dir": "x"}]
        store.save_state(state)
        blocked = self.sup().resume("T-1", run["run_id"])
        self.assertEqual(self.reason(blocked), "process_possibly_alive")

    def test_dead_pid_attempt_counts_as_interrupted_and_relaunches_once(self):
        run = self.paused_first()
        store = RunStore(self.root, "T-1", run["run_id"])
        state = store.load_state()
        state.update({"state": "RUNNING", "current": 0})
        state["steps"][0]["attempts"] = [{"n": 1, "pid": 2**22 + 12345, "completed": False, "dir": "x"}]
        store.save_state(state)
        done = self.sup().resume("T-1", run["run_id"])
        self.assertEqual(done["state"], "AWAITING_HUMAN", done.get("reason"))
        self.assertEqual(done["steps"][0]["attempts"][0]["classification"], "interrupted")

    def interrupted_after_completion(self, classification, exit_code, max_attempts):
        raw = raw_config(limits={"max_attempts": max_attempts})
        first = self.sup(raw, authorizer=lambda r: False).start("T-1", "x")
        store = RunStore(self.root, "T-1", first["run_id"])
        state = store.load_state()
        state.update({"state": "RUNNING"})
        state["steps"][0]["attempts"] = [{"n": 1, "pid": 2**22 + 99, "completed": True, "classification": classification, "exit_code": exit_code, "dir": "x"}]
        store.save_state(state)

        class Boom:
            def run(self, *a, **k):
                raise AssertionError("não pode relançar após tentativa já concluída")

        return store, self.sup(raw, runner=Boom()).resume("T-1", first["run_id"])

    def test_completed_failed_attempt_at_the_limit_is_not_relaunched(self):
        _, done = self.interrupted_after_completion("process_failed", 3, 1)
        self.assertEqual((done["state"], self.reason(done)), ("FAILED", "process_failed"))

    def test_completed_ok_attempt_is_reconciled_to_validation_without_relaunch(self):
        store, done = self.interrupted_after_completion("ok", 0, 1)
        self.assertIn("resumed_reconciled", [e["type"] for e in store.read_events()])
        self.assertNotEqual(self.reason(done), "attempt_limit")

    def test_completed_retryable_failure_below_the_limit_may_relaunch(self):
        raw = raw_config(limits={"max_attempts": 2})
        first = self.sup(raw, authorizer=lambda r: False).start("T-1", "x")
        store = RunStore(self.root, "T-1", first["run_id"])
        state = store.load_state()
        state.update({"state": "RUNNING"})
        state["steps"][0]["attempts"] = [{"n": 1, "pid": 2**22 + 99, "completed": True, "classification": "process_failed", "exit_code": 3, "dir": "x"}]
        store.save_state(state)
        done = self.sup(raw).resume("T-1", first["run_id"])
        self.assertEqual(done["state"], "AWAITING_HUMAN", done.get("reason"))
        self.assertEqual(len(done["steps"][0]["attempts"]), 2)

    def test_config_change_or_tampered_events_refuse_resume(self):
        run = self.paused()
        other = raw_config(limits={"max_attempts": 3})
        with self.assertRaises(StoreError):
            self.sup(other).resume("T-1", run["run_id"])
        events = RunStore(self.root, "T-1", run["run_id"]).events_path
        events.write_text(events.read_text(encoding="utf-8").replace("run_created", "run_forged", 1), encoding="utf-8")
        with self.assertRaises(StoreError):
            self.sup().resume("T-1", run["run_id"])

    def test_concurrent_supervisor_on_same_task_is_refused(self):
        store = RunStore(self.root, "T-1", "other")
        lock = store.acquire()
        try:
            with self.assertRaises(StoreError):
                self.run_all()
        finally:
            store.release(lock)

    def test_orphan_task_lock_is_recovered(self):
        store = RunStore(self.root, "T-1", "other")
        lock = store.dir.parent / "active.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("pid=%d run=x\n" % (2**22 + 777), encoding="utf-8")
        self.assertEqual(self.run_all()["state"], "AWAITING_HUMAN")

    def test_abort_flag_stops_a_paused_run(self):
        run = self.paused()
        self.assertEqual(self.sup().abort("T-1", run["run_id"])["state"], "ABORTED")
        with self.assertRaises(StoreError):
            self.sup().resume("T-1", run["run_id"])


class PersistenceTests(Base):
    def test_artifact_tampered_after_record_is_not_declared_recorded(self):
        sup = self.sup()
        real = sup.journal.record

        def corrupt(*a, **k):
            files = real(*a, **k)
            path = self.root / files["resume"]
            path.write_text(path.read_text(encoding="utf-8") + "adulterado", encoding="utf-8")
            return files

        sup.journal.record = corrupt
        run = sup.start("T-1", "x")
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "persistence_uncertain"))

    def test_record_failure_blocks(self):
        sup = self.sup()

        def boom(*a, **k):
            raise RuntimeError("lock ocupado")

        sup.journal.record = boom
        self.assertEqual(self.reason(sup.start("T-1", "x")), "persistence_failed")


class RedactionTests(Base):
    def test_secrets_in_cli_output_are_masked_everywhere(self):
        run = self.run_all(raw_config(per_role={"coordenador": agent("coordenador", "secret")}))
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        blob = "".join(p.read_text(encoding="utf-8", errors="replace") for p in (self.root / ".chat-decisions").rglob("*") if p.is_file())
        self.assertNotIn("SUPERSECRET123", blob)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", blob)
        self.assertIn("[REDACTED]", blob)

    def test_redact_function(self):
        self.assertNotIn("sk-abcdefghijklmnopqrstu", redact("key sk-abcdefghijklmnopqrstu fim"))
        self.assertNotIn("hunter2", redact("password: hunter2"))

    def test_output_is_bounded(self):
        spec = ProcessSpec([sys.executable, "-c", "print('x'*50000)"], str(self.root), dict(os.environ), None, 20, 2048)
        outcome = ProcessRunner().run(spec, lambda: False, lambda pid: None)
        self.assertEqual(outcome.exit_code, 0)
        self.assertTrue(outcome.stdout_truncated)
        self.assertLessEqual(len(outcome.stdout), 2048)


class MonitorTests(Base):
    def test_status_is_read_only_and_explains_blocks(self):
        run = self.run_all(raw_config(per_role={"coordenador": agent("coordenador", "garbage")}))
        before = sorted(p.name for p in (self.root / ".chat-decisions").rglob("*"))
        summary = monitor.status(self.root, "T-1", run["run_id"])
        self.assertEqual(sorted(p.name for p in (self.root / ".chat-decisions").rglob("*")), before)
        self.assertEqual(summary["state"], "BLOCKED")
        self.assertTrue(summary["events_chain_ok"])
        self.assertIn("AGENT_RESULT", summary["hint"])
        self.assertEqual(monitor.status(self.root)["runs"][0]["reason"], "contract_invalid")


class CliTests(Base):
    def write_toml(self, raw, path):
        def value(v):
            return json.dumps(v) if not isinstance(v, (list, dict)) else (("[" + ", ".join(value(i) for i in v) + "]") if isinstance(v, list) else None)

        lines = ["[run]"] + [f"{k} = {value(v)}" for k, v in raw["run"].items()]
        for role, item in raw["agents"].items():
            lines += ["", f"[agents.{role}]"] + [f"{k} = {value(v)}" for k, v in item.items()]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def cli(self, *args):
        return subprocess.run([sys.executable, str(CLI), "--root", str(self.root), *args], capture_output=True, text=True)

    def test_dry_run_and_execute_via_cli(self):
        conf = self.write_toml(raw_config(), self.root.parent / f"{self.root.name}.toml")
        self.addCleanup(conf.unlink)
        dry = self.cli("run", "--config", str(conf), "--test-mode", "--task-id", "T-9", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse(json.loads(dry.stdout)["process_started"])
        self.assertFalse((self.root / ".chat-decisions").exists())
        paused = self.cli("run", "--config", str(conf), "--test-mode", "--task-id", "T-9", "--execute")
        self.assertEqual(paused.returncode, 0, paused.stderr)
        self.assertEqual(json.loads(paused.stdout)["state"], "AWAITING_AUTHORIZATION")
        full = self.cli("run", "--config", str(conf), "--test-mode", "--task-id", "T-10", "--execute", "--authorize", ",".join(ROUTE))
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertEqual(json.loads(full.stdout)["state"], "AWAITING_HUMAN")
        listing = self.cli("status", "--task-id", "T-10")
        self.assertEqual(json.loads(listing.stdout)["runs"][0]["state"], "AWAITING_HUMAN")

    def test_cli_rejects_bad_usage_and_unsafe_config(self):
        raw = raw_config()
        conf = self.write_toml(raw, self.root.parent / f"{self.root.name}-b.toml")
        self.addCleanup(conf.unlink)
        no_mode = self.cli("run", "--config", str(conf), "--test-mode", "--task-id", "T")
        self.assertEqual(no_mode.returncode, 2)
        without_test_mode = self.cli("plan", "--config", str(conf), "--task-id", "T")
        self.assertEqual(without_test_mode.returncode, 2)
        self.assertIn("provider", without_test_mode.stderr)
        raw["agents"]["code"]["args"].append("--dangerously-skip-permissions")
        bad = self.write_toml(raw, self.root.parent / f"{self.root.name}-c.toml")
        self.addCleanup(bad.unlink)
        self.assertEqual(self.cli("plan", "--config", str(bad), "--test-mode", "--task-id", "T").returncode, 2)
        self.assertEqual(self.cli("resume", "--config", str(conf), "--test-mode", "--task-id", "T", "--run-id", "x").returncode, 2)

    def test_blocked_run_exits_nonzero(self):
        raw = raw_config(per_role={"coordenador": agent("coordenador", "garbage")})
        conf = self.write_toml(raw, self.root.parent / f"{self.root.name}-d.toml")
        self.addCleanup(conf.unlink)
        done = self.cli("run", "--config", str(conf), "--test-mode", "--task-id", "T", "--execute", "--authorize", "coordenador")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)["state"], "BLOCKED")


# ======================================================================================
# T02C-HARDENING-001 — regressions (written before the fixes; see docs/harness/autonomous-orchestration-02c.md)
# ======================================================================================
def _symlink_supported(tmp: Path) -> bool:
    probe = tmp / "probe-link"
    try:
        os.symlink(str(tmp), str(probe))
    except (OSError, NotImplementedError):
        return False
    probe.unlink()
    return True


class HardeningWorkspaceTests(Base):
    """H03/H05: files ignored by Git, symlinks and non-normalized paths must not escape the ownership guard."""

    def commit_ignore(self, *lines):
        (self.root / ".gitignore").write_text(".chat-decisions/\n" + "".join(f"{line}\n" for line in lines), encoding="utf-8")
        git(self.root, "add", ".gitignore")
        git(self.root, "commit", "-q", "-m", "ignore")

    def code_writing(self, *extra):
        return raw_config(per_role={"code": agent("code", extra=list(extra), ownership=["out/*"])})

    def test_ignored_file_written_outside_ownership_is_blocked(self):
        self.commit_ignore("*.cfg", "build/")
        cases = {"new ignored file": ["--write", "secret.cfg", "--declare", "-"], "existing ignored file": ["--write", "old.cfg", "--declare", "-"],
                 "nested ignored dir": ["--write", "build/deep/x.bin", "--declare", "-"]}
        for label, extra in cases.items():
            with self.subTest(label):
                import shutil

                shutil.rmtree(self.root / ".chat-decisions", ignore_errors=True)
                (self.root / "old.cfg").write_text("x", encoding="utf-8")
                run = self.run_all(self.code_writing(*extra))
                self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "ownership_violation"), run.get("reason"))
                self.assertEqual(self.journal_results("code"), [])

    def test_read_only_role_writing_an_ignored_file_is_blocked(self):
        self.commit_ignore("*.cfg")
        raw = raw_config(per_role={"reviewer": agent("reviewer", extra=["--write", "leak.cfg", "--declare", "-"])})
        run = self.run_all(raw)
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "ownership_violation"), run.get("reason"))
        self.assertIn("leak.cfg", run["reason"]["detail"])

    def test_ignored_file_inside_ownership_and_declared_is_allowed(self):
        self.commit_ignore("out/")
        run = self.run_all()
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))

    def test_caches_and_preexisting_ignored_files_are_not_blamed(self):
        self.commit_ignore("__pycache__/", "*.cfg")
        (self.root / "keep.cfg").write_text("antes", encoding="utf-8")
        raw = raw_config(per_role={"reviewer": agent("reviewer", extra=["--write", "pkg/__pycache__/m.pyc", "--declare", "-"])})
        run = self.run_all(raw)
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))

    def test_ignored_content_is_never_hashed_or_persisted(self):
        from supervisor.workspace import take_snapshot

        self.commit_ignore("*.cfg")
        secret = "conteudo-privado-ABC123"
        (self.root / "private.cfg").write_text(secret, encoding="utf-8")
        snap = take_snapshot(self.root)
        self.assertIn("private.cfg", snap.files)
        import hashlib

        self.assertNotIn(hashlib.sha256(secret.encode()).hexdigest(), json.dumps(snap.to_json()))
        self.assertNotIn(secret, json.dumps(snap.to_json()))

    def test_symlink_created_by_an_agent_is_blocked_even_inside_ownership(self):
        if not _symlink_supported(Path(self._tmp.name)):
            self.skipTest("symlinks indisponíveis neste ambiente")
        for target in ("../base.txt", str(self.aux)):
            with self.subTest(target=target):
                import shutil

                shutil.rmtree(self.root / ".chat-decisions", ignore_errors=True)
                shutil.rmtree(self.root / "out", ignore_errors=True)
                run = self.run_all(self.code_writing("--symlink", f"out/link|{target}", "--declare", "out/link"))
                self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "ownership_violation"), run.get("reason"))
                self.assertIn("symlink", run["reason"]["detail"])

    def test_symlink_snapshot_does_not_follow_the_target(self):
        from supervisor.workspace import take_snapshot

        if not _symlink_supported(Path(self._tmp.name)):
            self.skipTest("symlinks indisponíveis neste ambiente")
        outside = self.aux / "outside.txt"
        outside.write_text("um", encoding="utf-8")
        os.symlink(str(outside), str(self.root / "ln"))
        first = take_snapshot(self.root).files["ln"]
        outside.write_text("dois", encoding="utf-8")
        self.assertEqual(take_snapshot(self.root).files["ln"], first)  # the link itself, not the outside content
        self.assertIn("symlink:", first)

    def test_non_normalized_case_and_wildcard_paths_do_not_match_ownership(self):
        from supervisor.workspace import ownership_violations

        for bad in ("out/../base.txt", "out/a/../../base.txt", "/etc/x", "C:/x/y", "out\\..\\base.txt", "../x", "OUT/a.txt", "out/sub/deep.txt", "out/a.txt:stream", "out/a.txt.", "out/PROGRA~1/x"):
            with self.subTest(path=bad):
                self.assertTrue(ownership_violations("code", [bad], ("out/*",), False), bad)
        self.assertEqual(ownership_violations("code", ["out/sub/deep.txt"], ("out/**",), False), [])
        self.assertEqual(ownership_violations("code", ["out/./a.txt"], ("out/*",), False), [])
        self.assertEqual(ownership_violations("code", ["out/a.txt"], ("out/*",), False), [])


class HardeningSandboxConfigTests(unittest.TestCase):
    """H05: a read-only flag is never enough when anything else selects a wider sandbox."""

    BASE = ["exec", "-m", "{model}"]

    def codex(self, *tail):
        return {"agents": {"reviewer": {"provider": "codex", "executable": "codex", "model": "gpt-6.1-sol", "args": [*self.BASE, *tail]}}}

    def errors(self, raw):
        with self.assertRaises(cfg.ConfigError) as caught:
            cfg.parse_config(raw)
        return " | ".join(caught.exception.errors)

    def test_contradictory_or_widening_sandbox_selections_are_refused_in_any_order_and_syntax(self):
        cases = [
            ("-s", "read-only", "-s", "workspace-write"), ("-s", "workspace-write", "-s", "read-only"), ("-s", "read-only", "--sandbox", "workspace-write"),
            ("--sandbox=workspace-write", "-s", "read-only"), ("-s", "read-only", "--sandbox=workspace-write"), ("-s", "read-only", "-s", "read-only"),
            ("-s", "read-only", "-c", 'sandbox_mode="workspace-write"'), ("-s", "read-only", "--config", "sandbox_mode=workspace-write"),
            ("-s", "read-only", "--config=sandbox_mode=workspace-write"), ("-s", "read-only", "-csandbox_mode=workspace-write"),
            ("-s", "read-only", "-c", "sandbox_workspace_write.network_access=true"), ("-s", "read-only", "-c", "approval_policy=on-request"),
            ("-s", "read-only", "--add-dir", "/tmp"), ("-s", "read-only", "--add-dir=/tmp"), ("-s", "read-only", "--profile", "dev"), ("-s", "read-only", "-p", "dev"),
            ("-s", "READ-ONLY"), ("-s", "read-only ", "-s", "read-only"), ("-s",), ("-s", "{prompt}"), ("--sandbox", "workspace-write"), ("-sworkspace-write",),
            ("-s", "read-only", "--full-auto"), ("-s", "read-only", "--sandbox-mode", "workspace-write"),
        ]
        for tail in cases:
            with self.subTest(tail=tail):
                self.assertTrue(self.errors(self.codex(*tail)), tail)

    def test_single_read_only_selection_in_each_syntax_is_still_accepted(self):
        for tail in (("-s", "read-only"), ("--sandbox", "read-only"), ("--sandbox=read-only",), ("-sread-only",), ("-s", "read-only", "-C", "{cwd}", "-")):
            with self.subTest(tail=tail):
                self.assertTrue(cfg.parse_config(self.codex(*tail)))

    def test_duplicated_permission_mode_is_refused(self):
        claude = {"provider": "claude", "executable": "claude", "model": "claude-sonnet-5-5", "ownership": ["out/*"]}
        for args in (["--model", "{model}", "--permission-mode", "plan", "--permission-mode", "acceptEdits"], ["--model", "{model}", "--permission-mode=plan", "--permission-mode", "plan"],
                     ["--model", "{model}", "--permission-mode", "acceptEdits", "--permission-mode=acceptEdits"]):
            with self.subTest(args=args):
                self.assertIn("permission-mode", self.errors({"agents": {"code": {**claude, "args": args}}}))
        self.assertTrue(cfg.parse_config({"agents": {"code": {**claude, "args": ["--model", "{model}", "--permission-mode", "acceptEdits"]}}}))


class HardeningContractParityTests(Base):
    """H07: one semantic rule set; whatever the journal accepts must not silently pass supervisor advancement."""

    def result(self, **override):
        base = {"protocol": "AGENT_RESULT", "role": "code", "task_id": "T", "status": "implemented", "verdict": None, "next_agent": "Reviewer", "scope_changed": False, "blocking_issue": False,
                "changed_files": [], "evidence": [{"criterion": "A1", "semantic_verdict": "pass"}], "limitations": [], "commit_performed": False, "push_performed": False, "human_approval": "pending"}
        base.update(override)
        return base

    INCONSISTENT = {
        "blocking issue with implemented status": dict(blocking_issue=True),
        "blocked without blocking_issue": dict(status="blocked", blocking_issue=False),
        "implemented announcing the wrong next agent": dict(next_agent="Gate"),
        "implemented with failing verdict": dict(verdict="fail"),
        "changes_required without verdict fail": dict(status="changes_required", verdict=None, next_agent="Code"),
        "non pending approval": dict(human_approval="approved"),
        "boolean exit code": dict(evidence=[{"criterion": "A1", "semantic_verdict": "pass", "exit_code": True}]),
        "unknown semantic verdict": dict(evidence=[{"criterion": "A1", "semantic_verdict": "talvez"}]),
        "blank criterion": dict(evidence=[{"criterion": "  ", "semantic_verdict": "pass"}]),
        "no evidence on advance": dict(evidence=[]),
        "absolute changed file": dict(changed_files=["/etc/passwd"]),
        "parent changed file": dict(changed_files=["../x"]),
    }

    def test_strict_semantic_rules_reject_inconsistent_results(self):
        for label, override in self.INCONSISTENT.items():
            with self.subTest(label):
                self.assertTrue(handoff.semantic_errors(self.result(**override)), label)

    def test_a_consistent_result_has_no_semantic_errors(self):
        self.assertEqual(handoff.semantic_errors(self.result()), [])
        judge = self.result(role="reviewer", status="reviewed", verdict="pass", next_agent="QA")
        self.assertEqual(handoff.semantic_errors(judge), [])
        failing = self.result(role="reviewer", status="changes_required", verdict="fail", next_agent="Code", evidence=[{"criterion": "A1", "semantic_verdict": "fail"}])
        self.assertEqual(handoff.semantic_errors(failing), [])

    def test_supervisor_contract_delegates_to_the_shared_rules(self):
        for label, override in self.INCONSISTENT.items():
            with self.subTest(label):
                result, errors = contract.validate_contract("code", "T", [self.result(**override)])
                self.assertIsNone(result, label)
                self.assertTrue(errors)

    def test_cli_validate_strict_is_stricter_than_plain_validate(self):
        path = Path(self._tmp.name) / "r.json"
        path.write_text(json.dumps(self.result(verdict="fail")), encoding="utf-8")
        run = lambda *extra: subprocess.run([sys.executable, str(SCRIPTS / "agent_handoff.py"), "validate", str(path), *extra], capture_output=True, text=True)  # noqa: E731
        self.assertEqual(run().returncode, 0)
        strict = run("--strict", "--role", "code", "--task-id", "T")
        self.assertEqual(strict.returncode, 1, strict.stdout)
        self.assertEqual(run("--strict", "--role", "reviewer", "--task-id", "T").returncode, 1)
        path.write_text(json.dumps(self.result()), encoding="utf-8")
        self.assertEqual(run("--strict", "--role", "code", "--task-id", "T").returncode, 0)
        self.assertEqual(run("--strict", "--role", "code", "--task-id", "OTHER").returncode, 1)

    def test_a_record_accepted_by_the_lenient_journal_is_revalidated_before_adoption(self):
        sup = self.sup()
        real = sup.journal.record
        state = {}

        def bad_record(role, task_id, session, result, prompt_log, resume):
            files = real(role, task_id, session, result, prompt_log, resume)
            if role == "reviewer" and not state:
                path = self.root / files["result"]
                data = handoff.load_json(path)
                data["human_approval"] = "approved"  # the lenient journal keeps it; the supervisor must not adopt it
                path.write_text(json.dumps(data), encoding="utf-8")
                state["session"] = session
                raise OSError("queda depois de gravar")
            return files

        setattr(sup.journal, "record", bad_record)
        first = sup.start("T-1", "x")
        self.assertEqual(self.reason(first), "persistence_failed")
        with self.assertRaises(StoreError):  # tampered record: neither adopted nor silently duplicated
            self.sup()._existing_record("reviewer", "T-1", state["session"])


class HardeningCriteriaTests(Base):
    """H07: criteria come from the plan/handoff and are carried forward; missing evidence cannot make them vanish."""

    def test_declared_criteria_not_covered_by_code_block_the_advance(self):
        raw = raw_config(per_role={"code": agent("code", extra=["--write", "out/a.txt", "--criteria", "A1,A2"], ownership=["out/*"])})
        run = self.sup(raw).start("T-1", "x", criteria=["A1", "A2", "A3"])
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "contract_invalid"), run.get("reason"))
        self.assertIn("A3", run["reason"]["detail"])

    def test_full_coverage_completes_and_criteria_are_carried_to_every_later_role(self):
        extra = ["--criteria", "A1,A2,A3"]
        raw = raw_config(per_role={r: agent(r, extra=extra) for r in ("reviewer", "qa", "gate")})
        raw["agents"]["code"] = agent("code", extra=["--write", "out/a.txt", *extra], ownership=["out/*"])
        run = self.sup(raw).start("T-1", "x", criteria=["A1", "A2", "A3"])
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        self.assertEqual(run["criteria"], ["A1", "A2", "A3"])
        gate = handoff.load_json(self.journal_results("gate")[0])
        self.assertTrue({"A1", "A2", "A3"} <= set(gate["metadata"]["criteria"]))

    def test_criteria_from_earlier_roles_survive_when_a_later_role_omits_their_evidence(self):
        raw = raw_config(per_role={"coordenador": agent("coordenador", extra=["--criteria", "A1,A2"])})
        run = self.run_all(raw)
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        for role in ("orquestrador", "code", "reviewer", "qa", "gate"):
            meta = handoff.load_json(self.journal_results(role)[0])["metadata"]
            self.assertIn("A1", meta["criteria"], role)
            self.assertIn("A2", meta["criteria"], role)
            self.assertEqual(meta["supervisor"]["criteria_coverage"]["A1"], "missing", role)
        previous = run["steps"][-1]["previous"]
        self.assertIn("A1", previous["criteria"])
        package = json.loads(subprocess.run([sys.executable, str(SCRIPTS / "agent_handoff.py"), "--root", str(self.root), "handoff", "--task-id", "T-1", "--to", "HUMAN"], capture_output=True, text=True).stdout)
        self.assertTrue({"A1", "A2", "gate-criterio"} <= set(package["criteria"]))


class HardeningPromptIntegrityTests(Base):
    """H07/H09: the prompt sent, prompt.md, the prompt-log, the metadata hash and the resume package must agree."""

    def test_all_prompt_artifacts_agree_on_one_hash(self):
        sent = []

        class Spy(ProcessRunner):
            def run(_inner, spec, cancel, on_start):
                sent.append(spec.stdin_text)
                return super().run(spec, cancel, on_start)

        run = self.run_all(runner=Spy())
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        import hashlib

        for step, payload in zip(run["steps"], sent):
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            self.assertEqual(step["prompt_sha256"], digest)
            attempt = step["attempts"][-1]
            self.assertEqual(hashlib.sha256((self.root / attempt["dir"] / "prompt.md").read_bytes()).hexdigest(), digest)
            record = handoff.load_json(self.root / step["result_path"])
            self.assertEqual(record["metadata"]["supervisor"]["prompt_sha256"], digest)
            log = (self.root / step["prompt_log_path"]).read_text(encoding="utf-8")
            self.assertIn(payload.strip(), log)
            self.assertIn(digest, log)
            self.assertIn(digest, (self.root / step["resume_path"]).read_text(encoding="utf-8"))

    def test_prompt_file_changed_after_it_was_written_blocks_the_step(self):
        class Tampering(ProcessRunner):
            def run(_inner, spec, cancel, on_start):
                for index, arg in enumerate(spec.argv):
                    if arg == "--role" and spec.argv[index + 1] == "coordenador":
                        folder = next((self.root / ".chat-decisions" / "runs").rglob("attempt-1"))
                        (folder / "prompt.md").write_text("outro prompt", encoding="utf-8")
                return super().run(spec, cancel, on_start)

        run = self.run_all(runner=Tampering())
        # Since F1 the own run directory is protected too: a prompt.md rewritten while the child runs is `journal_tampered`
        # (a prompt.md that differs *before* the spawn is still `prompt_mismatch`).
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "journal_tampered"), run.get("reason"))
        self.assertIn("prompt.md", run["reason"]["detail"])
        self.assertEqual(self.journal_results("coordenador"), [])

    def test_prompt_log_body_changed_after_record_is_not_declared_recorded(self):
        sup = self.sup()
        real = sup.journal.record

        def corrupt(*a, **k):
            files = real(*a, **k)
            path = self.root / files["prompt_log"]
            path.write_text(path.read_text(encoding="utf-8").replace("Tarefa", "Tarefa-X", 1), encoding="utf-8")
            return files

        sup.journal.record = corrupt
        self.assertEqual(self.reason(sup.start("T-1", "x")), "persistence_uncertain")


class HardeningMiscTests(Base):
    """Parity of the two status tables, private-journal exemption, declared criteria on the CLI, policy text."""

    def test_handoff_tables_match_the_supervisor_state_machine(self):
        from supervisor.states import JUDGES, OK_STATUS, expected_next

        self.assertEqual({k: tuple(v) for k, v in handoff.ROLE_STATUS.items()}, {k: tuple(v) for k, v in OK_STATUS.items()})
        self.assertEqual(tuple(handoff.JUDGE_ROLES), tuple(JUDGES))
        self.assertEqual({role: handoff.ROUTE_NEXT[role] for role in ROUTE}, {role: expected_next(role) for role in ROUTE})

    def test_private_journal_is_exempt_and_never_listed_in_snapshots(self):
        from supervisor.workspace import take_snapshot

        private = self.root / ".chat-decisions" / "code" / "secret-note.md"
        private.parent.mkdir(parents=True)
        private.write_text("privado", encoding="utf-8")
        self.assertFalse([name for name in take_snapshot(self.root).files if name.startswith(".chat-decisions")])

    def test_assume_unchanged_tracked_file_cannot_hide_a_change(self):
        from supervisor.workspace import take_snapshot

        git(self.root, "update-index", "--assume-unchanged", "base.txt")
        before = take_snapshot(self.root).files
        (self.root / "base.txt").write_text("mudou escondido\n", encoding="utf-8")
        self.assertNotEqual(take_snapshot(self.root).files.get("base.txt"), before.get("base.txt"))

    def test_cli_declared_criteria_reach_the_run_and_the_prompt(self):
        raw = raw_config(per_role={r: agent(r, extra=["--criteria", "A1,A2"]) for r in ("reviewer", "qa", "gate")})
        raw["agents"]["code"] = agent("code", extra=["--write", "out/a.txt", "--criteria", "A1,A2"], ownership=["out/*"])
        conf = Path(self._tmp.name) / "c.toml"
        lines = ["[run]", "max_iterations = 2", "max_attempts = 2"]
        for role, item in raw["agents"].items():
            lines += [f"[agents.{role}]", *(f"{k} = {json.dumps(v)}" for k, v in item.items())]
        conf.write_text("\n".join(lines) + "\n", encoding="utf-8")
        criteria_file = Path(self._tmp.name) / "criteria.txt"
        criteria_file.write_text("# checklist\nA1\n", encoding="utf-8")
        done = subprocess.run([sys.executable, str(CLI), "--root", str(self.root), "run", "--config", str(conf), "--test-mode", "--task-id", "T-9", "--execute", "--authorize", ",".join(ROUTE), "--criteria-file", str(criteria_file), "--criterion", "A2"],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        state = RunStore(self.root, "T-9", json.loads(done.stdout)["run_id"]).load_state()
        self.assertEqual(state["criteria"], ["A2", "A1"])  # --criterion first, then --criteria-file
        self.assertIn("A2", state["request"])
        missing = subprocess.run([sys.executable, str(CLI), "--root", str(self.root), "run", "--config", str(conf), "--test-mode", "--task-id", "T-10", "--execute", "--authorize", ",".join(ROUTE), "--criterion", "A9"], capture_output=True, text=True)
        self.assertEqual(json.loads(missing.stdout)["state"], "BLOCKED")  # no role evidenced A9, so the route cannot advance past Code
        self.assertEqual(missing.returncode, 1)

    def test_policy_documents_distinguish_handoff_supervisor_and_gate(self):
        corpus = {name: (ROOT / name).read_text(encoding="utf-8") for name in ("AGENTS.md", "docs/harness/autonomous-orchestration-02c.md", "docs/harness/provider-routing.md", "docs/harness/agent-handoffs-02b.md")}
        self.assertNotIn("Política pendente", corpus["docs/harness/autonomous-orchestration-02c.md"])
        for name, text in corpus.items():
            self.assertIn("--execute", text, name)
        for flag in ("--authorize", "--confirm-each", "--dry-run", "AWAITING_HUMAN"):
            self.assertIn(flag, corpus["docs/harness/autonomous-orchestration-02c.md"] + corpus["AGENTS.md"], flag)


# ======================================================================================
# T02C-HARDENING-001 round 2 — Reviewer findings R1-R9 (regressions written before the fixes)
# ======================================================================================
def _role_of(spec):
    argv = spec.argv
    return argv[argv.index("--role") + 1] if "--role" in argv else None


class Acting(ProcessRunner):
    """Real fake-CLI run followed by a hostile action of the given role (simulates what a misbehaving agent could do)."""

    def __init__(self, role, action):
        super().__init__()
        self._role, self._action = role, action

    def run(self, spec, cancel, on_start):
        outcome = super().run(spec, cancel, on_start)
        if _role_of(spec) == self._role:
            self._action()
        return outcome


class HardeningR2WorkspaceMetadataTests(Base):
    def tracked(self, name="protected.txt"):
        (self.root / name).write_text("original\n", encoding="utf-8")
        git(self.root, "add", name)
        git(self.root, "commit", "-q", "-m", f"add {name}")

    def blocked(self, run, needle):
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "ownership_violation"), run.get("reason"))
        self.assertIn(needle, run["reason"]["detail"])

    def test_r3_rename_into_ownership_reports_the_source_path(self):
        self.tracked()

        def rename():
            (self.root / "out").mkdir(exist_ok=True)
            git(self.root, "mv", "protected.txt", "out/moved.txt")

        run = self.run_all(runner=Acting("code", rename))
        self.blocked(run, "protected.txt")

    def test_r2_staging_a_dirty_file_without_changing_content_is_detected(self):
        self.tracked()
        (self.root / "protected.txt").write_text("sujo antes\n", encoding="utf-8")
        run = self.run_all(runner=Acting("reviewer", lambda: git(self.root, "add", "protected.txt")))
        self.blocked(run, "protected.txt")

    def test_r2_git_hooks_config_and_refs_are_part_of_the_identity(self):
        hook = self.root / ".git" / "hooks" / "pre-commit"
        actions = {"hook": lambda: hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8"), "config": lambda: git(self.root, "config", "alias.zz", "status"),
                   "ref": lambda: git(self.root, "branch", "intruso"), "exclude": lambda: (self.root / ".git" / "info" / "exclude").write_text("*.zz\n", encoding="utf-8")}
        for label, action in actions.items():
            with self.subTest(label):
                import shutil

                shutil.rmtree(self.root / ".chat-decisions", ignore_errors=True)
                run = self.run_all(runner=Acting("reviewer", action))
                self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "ownership_violation"), (label, run.get("reason")))
                self.assertIn(".git-meta", run["reason"]["detail"])
                git(self.root, "branch", "-D", "intruso") if label == "ref" else None

    def test_staged_state_alone_does_not_blame_the_agent(self):
        self.tracked()
        (self.root / "protected.txt").write_text("staged antes\n", encoding="utf-8")
        git(self.root, "add", "protected.txt")
        self.assertEqual(self.run_all()["state"], "AWAITING_HUMAN")


class HardeningR5ResumeLockTests(Base):
    def test_resume_reads_and_validates_state_only_after_taking_the_lock(self):
        from unittest import mock

        events = []

        class FakeStore:
            def __init__(self, *a):
                self.loads = 0

            def load_state(self):
                self.loads += 1
                events.append("load")
                return {"state": "AWAITING_AUTHORIZATION", "config_digest": "same", "generation": "old" if self.loads == 1 else "new"}

            def verify_events(self):
                return True

            def acquire(self):
                events.append("acquire")
                return Path("fake-lock")

            def release(self, *a):
                events.append("release")

        sup = self.sup()
        sup.config = type(sup.config)(agents=sup.config.agents, digest="same")
        from supervisor import engine as eng

        with mock.patch.object(eng, "RunStore", FakeStore), mock.patch.object(sup, "_resume_locked", side_effect=lambda store, run: {"generation": run["generation"]}):
            result = sup.resume("T", "R")
        self.assertEqual(events[0], "acquire")
        self.assertEqual(result["generation"], "old")  # the single read happened under the lock

    def test_config_digest_changed_by_another_process_before_the_lock_is_still_refused(self):
        run = self.sup(authorizer=lambda r: False).start("T-1", "x")
        other = raw_config()
        other["run"]["max_iterations"] = 1
        with self.assertRaises(StoreError):
            self.sup(other).resume("T-1", run["run_id"])

    def test_abort_rechecks_terminal_state_under_the_lock(self):
        run = self.sup().start("T-1", "x")
        self.assertEqual(run["state"], "AWAITING_HUMAN")
        self.assertEqual(self.sup().abort("T-1", run["run_id"])["state"], "AWAITING_HUMAN")


class HardeningR6JudgeFailTests(Base):
    def reviewer_fail(self, **override):
        base = {"protocol": "AGENT_RESULT", "role": "reviewer", "task_id": "T", "status": "reviewed", "verdict": "fail", "next_agent": "Code", "scope_changed": False, "blocking_issue": False,
                "changed_files": [], "evidence": [{"criterion": "bug", "semantic_verdict": "fail"}], "limitations": [], "commit_performed": False, "push_performed": False, "human_approval": "pending"}
        base.update(override)
        return base

    def test_reviewed_fail_returning_to_code_is_valid_in_strict_and_routes_to_code(self):
        for role, status in (("reviewer", "reviewed"), ("qa", "tested"), ("gate", "evaluated"), ("reviewer", "changes_required")):
            with self.subTest(role=role, status=status):
                result = self.reviewer_fail(role=role, status=status)
                self.assertEqual(handoff.validate(result, strict=True, role=role, task_id="T"), [])
                checked, errors = contract.validate_contract(role, "T", [result])
                self.assertEqual(errors, [])
                assert checked is not None
                self.assertEqual(decide(role, checked, 0, 2).role, "code")

    def test_fail_must_still_return_to_code_and_factual_blocking_issue_is_accepted_for_failures(self):
        self.assertTrue(handoff.semantic_errors(self.reviewer_fail(next_agent="QA")))
        self.assertEqual(handoff.semantic_errors(self.reviewer_fail(blocking_issue=True)), [])
        self.assertTrue(handoff.semantic_errors(self.reviewer_fail(blocking_issue=True, verdict="pass", status="reviewed", next_agent="QA")))


class HardeningR7AuthorizationTests(Base):
    def make(self, **kw):
        import argparse

        sys.path.insert(0, str(SCRIPTS))
        import agent_supervisor as cli

        return cli, cli.make_authorizer(argparse.Namespace(authorize=kw.get("authorize"), confirm_each=kw.get("confirm_each", False)))

    def request(self, role):
        from supervisor.engine import AuthRequest

        return AuthRequest("T", "R", role, "m", "x", 0, [])

    def test_preauthorized_roles_never_prompt_and_other_roles_prompt_once(self):
        from unittest import mock

        _, authorize = self.make(authorize="reviewer", confirm_each=True)
        with mock.patch("builtins.input", return_value="n") as ask:
            self.assertTrue(authorize(self.request("reviewer")))
            self.assertEqual(ask.call_count, 0)
            self.assertFalse(authorize(self.request("qa")))
            self.assertEqual(ask.call_count, 1)
        with mock.patch("builtins.input", return_value="s"):
            self.assertEqual(authorize(self.request("qa")), "interactive")  # promotion is per call, never remembered
        with mock.patch("builtins.input", return_value="n") as ask:
            self.assertFalse(authorize(self.request("qa")))
            self.assertEqual(ask.call_count, 1)

    def test_eof_on_the_confirmation_is_a_refusal_not_a_traceback(self):
        from unittest import mock

        _, authorize = self.make(confirm_each=True)
        with mock.patch("builtins.input", side_effect=EOFError):
            self.assertFalse(authorize(self.request("qa")))

    def test_cli_rejects_unsafe_authorization_combinations_with_exit_2(self):
        raw = raw_config()
        conf = Path(self._tmp.name) / "c.toml"
        lines = ["[run]", "max_iterations = 2"]
        for role, item in raw["agents"].items():
            lines += [f"[agents.{role}]", *(f"{k} = {json.dumps(v)}" for k, v in item.items())]
        conf.write_text("\n".join(lines) + "\n", encoding="utf-8")
        base = [sys.executable, str(CLI), "--root", str(self.root), "run", "--config", str(conf), "--test-mode", "--task-id", "T"]
        for extra in (["--execute", "--confirm-each"], ["--dry-run", "--authorize", "coordenador"], ["--dry-run", "--confirm-each"], ["--execute", "--authorize", "intruso"]):
            with self.subTest(extra=extra):
                done = subprocess.run(base + extra, capture_output=True, text=True, stdin=subprocess.DEVNULL)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertNotIn("Traceback", done.stderr)
        self.assertFalse((self.root / ".chat-decisions").exists())

    def test_authorized_event_records_origin_role_iteration_and_config_digest(self):
        run = self.sup(authorizer=lambda r: "flag").start("T-1", "x")
        store = RunStore(self.root, "T-1", run["run_id"])
        events = [e for e in store.read_events() if e["type"] == "authorized"]
        self.assertEqual(len(events), 6)
        for event in events:
            self.assertEqual(event["data"]["origin"], "flag")
            self.assertEqual(event["data"]["config_digest"], run["config_digest"])
            self.assertIn("iteration", event["data"])
            self.assertIn("role", event["data"])
        self.assertTrue(store.verify_events())

    def test_test_mode_refuses_a_real_provider(self):
        real = {"agents": {"code": {"provider": "claude", "executable": "claude", "model": "claude-sonnet-5-5", "args": ["-p", "--model", "{model}"], "ownership": ["out/*"]}}}
        with self.assertRaises(cfg.ConfigError) as caught:
            cfg.parse_config(real, test_mode=True)
        self.assertIn("provider fake", str(caught.exception))


class HardeningR4PermissionTests(unittest.TestCase):
    def errors(self, raw, **kw):
        with self.assertRaises(cfg.ConfigError) as caught:
            cfg.parse_config(raw, **kw)
        return " | ".join(caught.exception.errors)

    def claude(self, role, *args, **extra):
        item = {"provider": "claude", "executable": "claude", "model": "claude-opus-5-5" if role == "coordenador" else "claude-sonnet-5-5", "args": ["-p", "--model", "{model}", *args], **extra}
        if role == "code":
            item["ownership"] = ["out/*"]
        return {"agents": {role: item}}

    def test_claude_permission_modes_and_tools_are_restricted_per_role(self):
        self.assertIn("permission-mode", self.errors(self.claude("coordenador", "--permission-mode", "acceptEdits")))
        for tools in (("--tools", "Bash,Write,Edit"), ("--allowedTools", "Bash"), ("--allowed-tools", "Write")):
            with self.subTest(tools=tools):
                self.assertTrue(self.errors(self.claude("coordenador", *tools)))
        self.assertTrue(cfg.parse_config(self.claude("coordenador", "--permission-mode", "plan")))
        self.assertTrue(cfg.parse_config(self.claude("code", "--permission-mode", "acceptEdits")))
        self.assertTrue(cfg.parse_config(self.claude("code", "--allowedTools", "Read,Edit")))

    def test_unknown_permission_flags_are_refused_for_claude_and_codex(self):
        self.assertIn("desconhecida", self.errors(self.claude("coordenador", "--unknown-permission", "write")))
        self.assertIn("desconhecida", self.errors(self.claude("code", "--mcp-config", "x.json")))
        codex = {"agents": {"reviewer": {"provider": "codex", "executable": "codex", "model": "gpt-6.1-sol", "args": ["exec", "-m", "{model}", "-s", "read-only", "--unknown-permission", "write"]}}}
        self.assertIn("desconhecida", self.errors(codex))

    def test_antigravity_configs_load_but_execute_is_refused_without_verified_flags(self):
        qa = {"agents": {"qa": {"provider": "antigravity", "executable": "agy", "model": "gemini-3.8-flash", "args": ["--model", "{model}", "--unknown-permission", "write"]}}}
        config = cfg.parse_config(qa)
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            sup = Supervisor(root, config, which=lambda name: "agy")
            self.assertTrue(sup.plan("T", "qa")["steps"][0]["problems"])  # plan reports the limitation, starts nothing
            with self.assertRaises(StoreError) as caught:
                sup.start("T", "x", "qa")
            self.assertIn("agy", str(caught.exception))


class HardeningR8GuardTests(unittest.TestCase):
    def test_orphan_takeover_guard_is_recovered_with_a_single_owner(self):
        import tempfile

        sys.path.insert(0, str(SCRIPTS))
        dead = 2**22 + 991
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / ".locks" / "T.lock"
            lock.parent.mkdir()
            for repetition in range(25):
                lock.write_text(f"pid={dead} nonce=a\n", encoding="utf-8")
                lock.with_name(lock.name + ".takeover").write_text(f"pid={dead} takeover\n", encoding="utf-8")
                barrier, guard, holders, peak, owners = threading.Barrier(8), threading.Lock(), [], [0], []

                def contend():
                    barrier.wait()
                    for _ in range(600):
                        if handoff.take_lock(lock):
                            with guard:
                                holders.append(1)
                                peak[0] = max(peak[0], len(holders))
                                owners.append(1)
                            time.sleep(0.02)
                            with guard:
                                holders.pop()
                            handoff.release_lock(lock)
                            return
                        time.sleep(0.002)

                threads = [threading.Thread(target=contend) for _ in range(8)]
                [t.start() for t in threads]
                [t.join(60) for t in threads]
                self.assertEqual(peak[0], 1, f"repetição {repetition}: dois donos")
                self.assertEqual(len(owners), 8)
                lock.with_name(lock.name + ".takeover").unlink(missing_ok=True)

    def test_a_lock_not_owned_by_this_process_is_never_released(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "x.lock"
            lock.write_text("pid=%d nonce=zz\n" % (os.getpid() + 1), encoding="utf-8")
            handoff.release_lock(lock)
            self.assertTrue(lock.exists())


class HardeningR9AuditTests(Base):
    def test_status_verify_passes_on_a_clean_run_and_detects_every_tampering(self):
        run = self.run_all()
        self.assertEqual(run["state"], "AWAITING_HUMAN")
        from supervisor import monitor

        report = monitor.verify(self.root, "T-1", run["run_id"])
        self.assertTrue(report["ok"], report)
        self.assertFalse(report["problems"])
        gate = self.journal_results("gate")[0]
        resume = next((self.root / ".chat-decisions" / "gate").glob("prompt-resume_*.md"))
        original = resume.read_bytes()
        resume.write_bytes(original + b"x")
        self.assertFalse(monitor.verify(self.root, "T-1", run["run_id"])["ok"])
        resume.write_bytes(original)
        self.assertTrue(monitor.verify(self.root, "T-1", run["run_id"])["ok"])
        data = handoff.load_json(gate)
        data["verdict"] = "pass"
        data["status"] = "tested"
        gate.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(monitor.verify(self.root, "T-1", run["run_id"])["ok"])

    def test_status_verify_is_read_only_and_exposed_on_the_cli(self):
        run = self.run_all()
        before = sorted((p.relative_to(self.root).as_posix(), p.stat().st_mtime_ns) for p in (self.root / ".chat-decisions").rglob("*") if p.is_file())
        done = subprocess.run([sys.executable, str(CLI), "--root", str(self.root), "status", "--task-id", "T-1", "--run-id", run["run_id"], "--verify"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(json.loads(done.stdout)["verify"]["ok"])
        after = sorted((p.relative_to(self.root).as_posix(), p.stat().st_mtime_ns) for p in (self.root / ".chat-decisions").rglob("*") if p.is_file())
        self.assertEqual(before, after)

    def test_legacy_record_without_body_hash_is_a_warning_not_a_failure(self):
        run = self.run_all()
        from supervisor import monitor

        gate = self.journal_results("gate")[0]
        data = handoff.load_json(gate)
        data["metadata"].pop("prompt_log_body_sha256", None)
        gate.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report = monitor.verify(self.root, "T-1", run["run_id"])
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["warnings"])

    def test_prompt_log_body_hash_covers_the_persisted_text_even_with_crlf_input(self):
        journal = handoff.Journal(self.root)
        files = journal.record("coordenador", "T-C", "s", {"protocol": "AGENT_RESULT", "role": "coordenador", "task_id": "T-C", "status": "planned", "verdict": None, "next_agent": "Orquestrador", "scope_changed": False,
                                                         "blocking_issue": False, "changed_files": [], "evidence": [], "limitations": [], "commit_performed": False, "push_performed": False, "human_approval": "pending"}, "linha1\r\nlinha2\r\n\r\n", "r")
        meta = handoff.load_json(self.root / files["result"])["metadata"]
        body = handoff.decode_text((self.root / files["prompt_log"]).read_bytes()).split("\n\n", 1)[1]
        import hashlib

        self.assertEqual(hashlib.sha256(body.rstrip("\n").encode()).hexdigest(), meta["prompt_log_body_sha256"])

    def test_cli_survives_a_cp1252_stdout_with_non_latin_text(self):
        journal = handoff.Journal(self.root)
        result = {"protocol": "AGENT_RESULT", "role": "coordenador", "task_id": "T-U", "status": "planned", "verdict": None, "next_agent": "Orquestrador", "scope_changed": False, "blocking_issue": False,
                  "changed_files": [], "evidence": [{"criterion": "A → B"}], "limitations": ["≥"], "commit_performed": False, "push_performed": False, "human_approval": "pending"}
        journal.record("coordenador", "T-U", "s", result, "l", "resumo → seta")
        env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
        out = Path(self._tmp.name) / "out.txt"
        with out.open("wb") as handle:
            done = subprocess.run([sys.executable, str(SCRIPTS / "agent_handoff.py"), "--root", str(self.root), "handoff", "--task-id", "T-U", "--to", "Orquestrador"], stdout=handle, stderr=subprocess.PIPE, env=env)
        self.assertEqual(done.returncode, 0, done.stderr.decode("cp1252", "replace"))
        self.assertNotIn(b"Traceback", done.stderr)


class HardeningR1JournalTamperTests(Base):
    def blocked(self, run):
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "journal_tampered"), run.get("reason"))

    def first(self, role):
        return next((self.root / ".chat-decisions" / role).glob("AGENT_RESULT_*.json"))

    def test_editing_a_previous_record_is_detected(self):
        run = self.run_all(runner=Acting("code", lambda: self.first("orquestrador").write_text("{}", encoding="utf-8")))
        self.blocked(run)
        self.assertIn("orquestrador", run["reason"]["detail"])

    def test_deleting_a_previous_record_or_touching_another_run_is_detected(self):
        run = self.run_all(runner=Acting("code", lambda: self.first("coordenador").unlink()))
        self.blocked(run)

    def test_writing_as_another_role_for_the_same_task_is_detected(self):
        def forge():
            target = self.root / ".chat-decisions" / "gate" / "AGENT_RESULT_2099-01-01T00-00-00.000000Z_T-1_forged.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("{}", encoding="utf-8")

        self.blocked(self.run_all(runner=Acting("reviewer", forge)))

    def test_other_runs_state_and_foreign_cancel_flags_are_protected(self):
        first = self.sup(authorizer=lambda r: False).start("T-1", "x")
        flag = RunStore(self.root, "T-1", first["run_id"]).dir / "cancel.flag"
        self.blocked(self.run_all(runner=Acting("code", lambda: flag.write_text("x", encoding="utf-8"))))

    def test_a_valid_new_record_of_another_task_is_allowed(self):
        def concurrent():
            handoff.Journal(self.root).record("coordenador", "T-OTHER", "s", {"protocol": "AGENT_RESULT", "role": "coordenador", "task_id": "T-OTHER", "status": "planned", "verdict": None, "next_agent": "Orquestrador",
                                                                          "scope_changed": False, "blocking_issue": False, "changed_files": [], "evidence": [], "limitations": [], "commit_performed": False, "push_performed": False,
                                                                          "human_approval": "pending"}, "l", "r")

        self.assertEqual(self.run_all(runner=Acting("code", concurrent))["state"], "AWAITING_HUMAN")

    def test_manifest_stores_hashes_only_never_journal_content(self):
        run = self.run_all()
        state = RunStore(self.root, "T-1", run["run_id"]).load_state()
        manifest = state["steps"][2]["journal_manifest"]
        self.assertTrue(manifest)
        self.assertTrue(all(isinstance(v, str) and len(v) == 64 for v in manifest.values()))


def select_run_dir(task_runs: Path) -> Path:
    """O único diretório real do run em ``runs/<task>/``; ``active.lock`` e demais arquivos nunca contam.

    Não depende da ordem de ``glob``: lista só diretórios (symlinks/junctions não são diretórios do run), exige
    existência da pasta e exatamente um candidato, e falha com a lista encontrada em vez de escolher um qualquer.
    """
    assert task_runs.is_dir(), f"o diretório de runs {task_runs} ainda não existe"
    found = sorted(entry for entry in task_runs.iterdir() if entry.is_dir() and not entry.is_symlink())
    assert found, f"nenhum diretório de run em {task_runs} (entradas: {sorted(p.name for p in task_runs.iterdir())})"
    assert len(found) == 1, f"run ambíguo em {task_runs}: {[p.name for p in found]}"
    return found[0]


class HardeningF1OwnRunTests(Base):
    """Segunda rodada, F1: o diretório do próprio run e os registros forjados."""

    def blocked(self, run):
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "journal_tampered"), run.get("reason"))

    def run_dir(self) -> Path:
        return select_run_dir(self.root / ".chat-decisions" / "runs" / "T-1")

    def test_state_json_rewritten_by_the_child_is_tampering_not_a_silent_abort(self):
        def forge():
            state = self.run_dir() / "state.json"
            data = json.loads(state.read_text(encoding="utf-8"))
            data["state"] = "ABORTED"
            state.write_text(json.dumps(data), encoding="utf-8")

        self.blocked(self.run_all(runner=Acting("code", forge)))

    def test_events_appended_by_the_child_break_the_chain_check(self):
        def forge():
            with (self.run_dir() / "events.jsonl").open("a", encoding="utf-8") as handle:
                handle.write("not json\n")

        self.blocked(self.run_all(runner=Acting("code", forge)))

    def test_a_previous_prompt_or_new_file_in_the_own_run_is_detected(self):
        def edit():
            prompt = next(self.run_dir().glob("steps/*-coordenador/attempt-1/prompt.md"))
            prompt.write_text("outro prompt", encoding="utf-8")

        self.blocked(self.run_all(runner=Acting("code", edit)))

    def test_new_file_in_the_own_run_is_detected(self):
        self.blocked(self.run_all(runner=Acting("reviewer", lambda: (self.run_dir() / "extra.txt").write_text("x", encoding="utf-8"))))

    def test_orphan_prompt_log_of_another_role_is_refused(self):
        def forge():
            target = self.root / ".chat-decisions" / "gate" / "prompt-log_2099-01-01T00-00-00.000000Z_T-1_x.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# Registro não confiável\n\nx\n", encoding="utf-8")

        self.blocked(self.run_all(runner=Acting("code", forge)))

    def test_forged_gate_record_with_bad_hashes_under_another_task_filename_is_refused(self):
        def forge():
            body = {"protocol": "AGENT_RESULT", "role": "gate", "task_id": "T-1", "status": "evaluated", "verdict": "pass", "next_agent": "HUMAN", "scope_changed": False, "blocking_issue": False, "changed_files": [],
                    "evidence": [{"criterion": "C1", "semantic_verdict": "pass"}], "limitations": [], "commit_performed": False, "push_performed": False, "human_approval": "pending"}
            directory = self.root / ".chat-decisions" / "gate"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "prompt-log_2099_OTHER_s.md").write_text("x", encoding="utf-8")
            (directory / "prompt-resume_OTHER_s.md").write_text("r", encoding="utf-8")
            forged = {**body, "metadata": {"content_sha256": handoff.sha256_text(json.dumps(body, sort_keys=True, ensure_ascii=False)), "resume_sha256": "bad", "prompt_log_sha256": "bad",
                                           "prompt_log_body_sha256": "bad", "artifacts": {"resume": ".chat-decisions/gate/prompt-resume_OTHER_s.md", "prompt_log": ".chat-decisions/gate/prompt-log_2099_OTHER_s.md"}}}
            (directory / "AGENT_RESULT_2099_OTHER_s.json").write_text(json.dumps(forged), encoding="utf-8")

        self.blocked(self.run_all(runner=Acting("code", forge)))

    def test_cancel_flag_written_or_removed_in_the_own_run_is_tampering_and_the_real_channel_is_outside_the_worktree(self):
        run = self.run_all(runner=Acting("code", lambda: (self.run_dir() / "cancel.flag").write_text("x", encoding="utf-8")))
        self.blocked(run)
        store = RunStore(self.root, "T-1", run["run_id"])
        self.assertNotIn(self.root.resolve() / ".chat-decisions", store.cancel_flag.resolve().parents)
        self.assertIn("supervisor-cancel", store.cancel_flag.parts)

    def test_run_dir_picks_the_run_directory_even_with_active_lock_present_and_sorting_first(self):
        # Determinístico: nomes de arquivo que ordenam antes e depois do run; só o diretório conta.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "T-1"
            (base / "20261122T000000Z-abcd").mkdir(parents=True)
            for name in ("active.lock", "0-first.lock", "zzz.lock"):
                (base / name).write_text("x", encoding="utf-8")
            self.assertEqual(select_run_dir(base), base / "20261122T000000Z-abcd")

    def test_run_dir_selector_rejects_missing_empty_file_only_and_ambiguous_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "T-1"
            with self.assertRaises(AssertionError):
                select_run_dir(base)
            base.mkdir()
            (base / "active.lock").write_text("x", encoding="utf-8")
            with self.assertRaises(AssertionError):  # só o lock: nenhum diretório válido
                select_run_dir(base)
            (base / "run-a").mkdir()
            (base / "run-b").mkdir()
            with self.assertRaises(AssertionError):  # dois diretórios: ambíguo, nunca escolhe um
                select_run_dir(base)

    def test_run_dir_of_a_real_run_is_the_directory_of_the_run_while_the_lock_is_held(self):
        seen = {}

        def observe():
            base = self.root / ".chat-decisions" / "runs" / "T-1"
            seen["lock_is_file"] = (base / "active.lock").is_file()
            seen["picked"] = self.run_dir()

        run = self.run_all(runner=Acting("code", observe))
        self.assertTrue(seen["lock_is_file"], "o teste só prova algo se active.lock existir durante o passo")
        self.assertTrue(seen["picked"].is_dir())
        self.assertEqual(seen["picked"].name, run["run_id"])


class HardeningF2GitMetaTests(unittest.TestCase):
    def test_git_meta_namespace_is_reserved_whatever_the_globs_say(self):
        from supervisor import workspace as w

        for patterns in ((".git-meta/*",), ("**",), (".git-meta/**",)):
            problems = w.guard("code", w.Snapshot("h", {".git-meta/refs": "a"}), w.Snapshot("h", {".git-meta/refs": "b"}), patterns)
            self.assertTrue(problems, patterns)

    def test_a_symlink_in_hooks_changes_the_tree_digest(self):
        from supervisor import workspace as w

        with tempfile.TemporaryDirectory() as tmp:
            if not _symlink_supported(Path(tmp)):
                self.skipTest("symlinks indisponíveis neste ambiente")
            hooks = Path(tmp) / "hooks"
            hooks.mkdir()
            empty = w._tree_digest(hooks)
            (Path(tmp) / "target.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            os.symlink(Path(tmp) / "target.sh", hooks / "pre-commit")
            with_link = w._tree_digest(hooks)
            self.assertNotEqual(empty, with_link)
            (Path(tmp) / "other.sh").write_text("x", encoding="utf-8")
            (hooks / "pre-commit").unlink()
            os.symlink(Path(tmp) / "other.sh", hooks / "pre-commit")
            self.assertNotEqual(with_link, w._tree_digest(hooks))


class HardeningF3ScopeConfigTests(unittest.TestCase):
    def parse(self, role, **raw):
        return cfg.parse_config({"agents": {role: raw}})

    def claude(self, role, agent_name, model="claude-opus-5-5"):
        return dict(provider="claude", executable="claude", model=model, args=["-p", "--model", "{model}", "--agent", agent_name, "--permission-mode", "plan"])

    def codex(self, *extra):
        return dict(provider="codex", executable="codex", model="gpt-6.1-sol", args=["exec", "-m", "{model}", "-s", "read-only", *extra])

    def test_claude_agent_must_be_the_roles_own(self):
        with self.assertRaises(cfg.ConfigError):
            self.parse("coordenador", **self.claude("coordenador", "code"))
        self.assertIn("coordenador", self.parse("coordenador", **self.claude("coordenador", "coordenador")).agents)
        raw = self.claude("coordenador", "coordenador")
        raw["args"] = [*raw["args"], "--agent=code"]
        with self.assertRaises(cfg.ConfigError):
            self.parse("coordenador", **raw)

    def test_codex_directory_and_output_cannot_escape_the_worktree(self):
        for extra in (("-C", "C:/outside"), ("--cd", "/tmp"), ("--cd=../x",), ("-o", "C:/outside/result.txt"), ("--output-last-message=../r.txt",), ("-C", "{cwd}", "-C", "."), ("-o", "a:b")):
            with self.assertRaises(cfg.ConfigError, msg=extra):
                self.parse("reviewer", **self.codex(*extra))
        for extra in (("-C", "{cwd}", "-"), ("-C", "."), ("-o", "out/result.txt")):
            self.assertIn("reviewer", self.parse("reviewer", **self.codex(*extra)).agents, extra)


class HardeningF4F5AuditTests(Base):
    def attempt_dir(self, run, role):
        state = RunStore(self.root, "T-1", run["run_id"]).load_state()
        step = next(x for x in state["steps"] if x["role"] == role)
        return self.root / step["attempts"][0]["dir"]

    def test_corrupted_attempt_files_fail_the_audit(self):
        run = self.run_all()
        self.assertTrue(monitor.verify(self.root, "T-1", run["run_id"])["ok"])
        for name in ("stdout.log", "stderr.log", "prompt.md"):
            target = self.attempt_dir(run, "code") / name
            original = target.read_bytes()
            target.write_bytes(original + b"CORRUPTED")
            report = monitor.verify(self.root, "T-1", run["run_id"])
            self.assertFalse(report["ok"], name)
            self.assertTrue(any(name in item for item in report["problems"]), (name, report))
            target.write_bytes(original)
        self.assertTrue(monitor.verify(self.root, "T-1", run["run_id"])["ok"])

    def test_forged_index_semantics_fail_the_audit(self):
        run = self.run_all()
        index_path = self.root / ".chat-decisions" / "index.json"
        original = index_path.read_bytes()
        for field, value in (("role", "code"), ("verdict", "pass"), ("status", "implemented"), ("next_agent", "Code")):
            index = json.loads(original)
            index["tasks"]["T-1"][field] = value if index["tasks"]["T-1"].get(field) != value else "x"
            index_path.write_text(json.dumps(index), encoding="utf-8")
            report = monitor.verify(self.root, "T-1", run["run_id"])
            self.assertFalse(report["ok"], field)
            self.assertTrue(any(field in item for item in report["problems"]), (field, report))
        index_path.write_bytes(original)
        self.assertTrue(monitor.verify(self.root, "T-1", run["run_id"])["ok"])

    def test_malformed_events_become_a_problem_not_a_traceback(self):
        run = self.run_all()
        events = RunStore(self.root, "T-1", run["run_id"]).events_path
        events.write_text("{broken\n", encoding="utf-8")
        report = monitor.verify(self.root, "T-1", run["run_id"])
        self.assertFalse(report["ok"])
        self.assertTrue(any("eventos" in item for item in report["problems"]))
        self.assertFalse(RunStore(self.root, "T-1", run["run_id"]).verify_events())
        events.write_bytes(b"\xff\xfe\x00")
        self.assertFalse(monitor.verify(self.root, "T-1", run["run_id"])["ok"])

    def test_legacy_record_with_stripped_input_hash_warns_instead_of_failing(self):
        run = self.run_all()
        gate = self.journal_results("gate")[0]
        data = handoff.load_json(gate)
        data["metadata"].pop("prompt_log_body_sha256", None)
        data["metadata"]["prompt_log_sha256"] = "0" * 64  # the old hash of an input with trailing blanks cannot be rebuilt
        gate.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report = monitor.verify(self.root, "T-1", run["run_id"])
        self.assertTrue(report["ok"], report)
        self.assertTrue(any("legado" in item for item in report["warnings"]), report)

    def test_latest_reads_the_index_under_the_global_lock(self):
        run = self.run_all()
        self.assertEqual(handoff.Journal(self.root).latest("T-1")["role"], "gate")
        self.assertEqual(handoff.Journal(self.root).latest("T-1", locked=False)["role"], "gate")
        self.assertTrue(run)


class HardeningG1G2G3Tests(Base):
    def test_cwd_prefix_without_separator_is_refused_and_expanded_paths_are_checked(self):
        codex = dict(provider="codex", executable="codex", model="gpt-6.1-sol")
        for extra in (("-C", "{cwd}-sibling"), ("-o", "{cwd}-sibling/r.txt"), ("-C", "x/{cwd}"), ("--cd={cwd}x",)):
            with self.assertRaises(cfg.ConfigError, msg=extra):
                cfg.parse_config({"agents": {"reviewer": {**codex, "args": ["exec", "-m", "{model}", "-s", "read-only", *extra]}}})
        self.assertTrue(cfg.argv_path_problems(["codex", "-C", str(self.root) + "-sibling", "-o", str(self.root.parent / "r.txt")], self.root))
        self.assertFalse(cfg.argv_path_problems(["codex", "-C", str(self.root), "-o", "out/r.txt", "-"], self.root))

    def test_new_file_in_the_current_attempt_folder_is_detected(self):
        def forge():
            folder = next((self.root / ".chat-decisions" / "runs" / "T-1").rglob("attempt-1"))
            (folder / "payload.txt").write_text("x", encoding="utf-8")

        run = self.run_all(runner=Acting("code", forge))
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "journal_tampered"), run.get("reason"))

    def test_status_verify_cli_reports_malformed_events_without_traceback(self):
        run = self.run_all()
        RunStore(self.root, "T-1", run["run_id"]).events_path.write_text("{broken\n", encoding="utf-8")
        for extra in (["--verify"], []):
            done = subprocess.run([sys.executable, str(CLI), "--root", str(self.root), "status", "--task-id", "T-1", "--run-id", run["run_id"], *extra], capture_output=True, text=True)
            self.assertNotIn("Traceback", done.stderr, done.stderr)
            self.assertEqual(done.returncode, 1 if extra else 0, done.stderr)


class HardeningF6AdoptionTests(Base):
    def self_recording(self, mode, role="reviewer"):
        return raw_config(per_role={role: agent(role, extra=["--self-record", mode])})

    def test_the_agents_own_valid_record_is_adopted_without_a_duplicate(self):
        run = self.run_all(self.self_recording("same"))
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        records = self.journal_results("reviewer")
        self.assertEqual(len(records), 1)
        self.assertEqual(handoff.load_json(records[0])["metadata"]["session_id"], "agent-reviewer-0")
        self.assertEqual(run["steps"][3]["result_path"], records[0].relative_to(self.root).as_posix())
        events = RunStore(self.root, "T-1", run["run_id"]).read_events()
        self.assertTrue(any(e["type"] == "record_adopted" and e["data"]["origin"] == "agent" for e in events))
        self.assertTrue(monitor.verify(self.root, "T-1", run["run_id"])["ok"])

    def test_criteria_survive_adoption_of_an_agent_record(self):
        extra = ["--criteria", "A1,A2"]
        raw = raw_config(per_role={r: agent(r, extra=["--self-record", "same", *extra] if r == "reviewer" else extra) for r in ("reviewer", "qa", "gate")})
        raw["agents"]["code"] = agent("code", extra=["--write", "out/a.txt", *extra], ownership=["out/*"])
        run = self.sup(raw).start("T-1", "x", criteria=["A1", "A2"])
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        self.assertEqual(run["steps"][4]["previous"]["criteria"][:2], ["A1", "A2"])

    def test_agent_record_that_differs_from_its_stdout_result_is_refused(self):
        run = self.run_all(self.self_recording("diff"))
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "persistence_uncertain"), run.get("reason"))

    def test_two_agent_records_in_one_step_are_refused(self):
        run = self.run_all(self.self_recording("twice"))
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "persistence_uncertain"), run.get("reason"))


class HardeningF6AuthorizerTests(unittest.TestCase):
    def make(self, answers, authorize=None):
        import argparse
        import builtins
        from unittest.mock import patch

        import agent_supervisor as cli

        iterator = iter(answers)
        self.asked = []

        def fake_input(prompt=""):
            self.asked.append(prompt)
            return next(iterator)

        patcher = patch.object(builtins, "input", fake_input)
        patcher.start()
        self.addCleanup(patcher.stop)
        return cli.make_authorizer(argparse.Namespace(authorize=authorize, confirm_each=True))

    def request(self, role):
        from supervisor.engine import AuthRequest

        return AuthRequest(task_id="T", run_id="r", role=role, model="m", executable="x", iteration=0, argv_preview=[])

    def test_promotion_covers_only_that_role_in_this_run(self):
        authorize = self.make(["a", "s", "n"])
        self.assertEqual(authorize(self.request("code")), "interactive_upgrade")
        self.assertEqual(authorize(self.request("code")), "interactive_upgrade")  # promoted: no new question
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(authorize(self.request("reviewer")), "interactive")  # another role still asks, single step
        self.assertEqual(authorize(self.request("reviewer")), False)  # a plain yes is never remembered
        self.assertEqual(len(self.asked), 3)

    def test_promotion_is_bound_to_task_run_and_role(self):
        from supervisor.engine import AuthRequest

        authorize = self.make(["a", "n"])
        first = AuthRequest(task_id="T", run_id="RUN1", role="code", model="m", executable="x", iteration=0, argv_preview=[])
        second = AuthRequest(task_id="T", run_id="RUN2", role="code", model="m", executable="x", iteration=0, argv_preview=[])
        self.assertEqual(authorize(first), "interactive_upgrade")
        self.assertEqual(authorize(first), "interactive_upgrade")
        self.assertEqual(authorize(second), False)  # the same closure reused for another run asks again
        self.assertEqual(len(self.asked), 2)


    def test_each_new_authorizer_starts_without_promotions_and_flags_still_win(self):
        authorize = self.make(["a"])
        authorize(self.request("code"))
        fresh = self.make(["n"], authorize="qa")
        self.assertEqual(fresh(self.request("qa")), "flag")
        self.assertEqual(fresh(self.request("code")), False)


class HardeningF6CancelChannelTests(Base):
    def test_abort_of_a_live_run_goes_through_the_channel_outside_the_worktree(self):
        flag = RunStore(self.root, "T-1", "r-cancel").cancel_flag
        self.assertNotIn(".chat-decisions", flag.parts)
        raw = raw_config(per_role={"coordenador": agent("coordenador", "hang", extra=["--pid-file", str(self.aux / "p.txt")], timeout_seconds=60)})
        sup = self.sup(raw, run_id="r-cancel")
        result = {}
        thread = threading.Thread(target=lambda: result.update(run=sup.start("T-1", "x")))
        thread.start()
        deadline = time.monotonic() + 40
        while not (self.aux / "p.txt").exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue((self.aux / "p.txt").exists())
        RunStore(self.root, "T-1", "r-cancel").request_cancel()
        thread.join(60)
        self.assertEqual(result["run"]["state"], "ABORTED", result["run"].get("reason"))


class HardeningF6FlagVersionTests(unittest.TestCase):
    def test_flags_are_listed_per_cli_version_and_unknown_versions_fail_closed(self):
        codex = dict(provider="codex", executable="codex", model="gpt-6.1-sol", args=["exec", "-m", "{model}", "-s", "read-only"])
        self.assertIn("reviewer", cfg.parse_config({"agents": {"reviewer": {**codex, "cli_version": "0.169.0"}}}).agents)
        with self.assertRaises(cfg.ConfigError):
            cfg.parse_config({"agents": {"reviewer": {**codex, "cli_version": "9.9.9"}}})
        claude = dict(provider="claude", executable="claude", model="claude-opus-5-5", args=["-p", "--model", "{model}", "--agent", "coordenador", "--permission-mode", "plan"])
        with self.assertRaises(cfg.ConfigError):
            cfg.parse_config({"agents": {"coordenador": {**claude, "cli_version": "0.0.1"}}})
        self.assertIn("coordenador", cfg.parse_config({"agents": {"coordenador": {**claude, "cli_version": "2.1.326"}}}).agents)
        self.assertEqual(set(cfg.RECORDED_CLI_VERSION), {"claude", "codex", "agy"})


class HardeningK3HandoffCriteriaTests(Base):
    def test_handoff_after_an_adopted_gate_record_lists_every_carried_criterion(self):
        raw = raw_config(per_role={"gate": agent("gate", extra=["--self-record", "same"])})
        run = self.sup(raw).start("T-1", "x")
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        gate = self.journal_results("gate")
        self.assertIsNone(handoff.load_json(gate[0])["metadata"].get("criteria"))  # the agent's own record stays as the agent wrote it
        done = subprocess.run([sys.executable, str(SCRIPTS / "agent_handoff.py"), "--root", str(self.root), "handoff", "--task-id", "T-1", "--to", "HUMAN"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        criteria = json.loads(done.stdout)["criteria"]
        for expected in ("coordenador-criterio", "code-criterio", "reviewer-criterio", "qa-criterio", "gate-criterio"):
            self.assertIn(expected, criteria)


class HardeningK4CancelAuthorshipTests(Base):
    def blocked(self, run):
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "journal_tampered"), run.get("reason"))

    def test_a_forged_cancel_request_is_not_obeyed_and_is_tampering(self):
        def forge():
            store = RunStore(self.root, "T-1", self.current)
            store.cancel_flag.parent.mkdir(parents=True, exist_ok=True)
            store.cancel_flag.write_text(json.dumps({"task": "T-1", "run": self.current, "ts": "x", "nonce": "y", "mac": "0" * 64}), encoding="utf-8")

        self.current = "r-forge"
        self.blocked(self.run_all(runner=Acting("code", forge), run_id="r-forge"))

    def test_garbage_in_the_channel_is_forged_and_a_request_for_another_run_is_not_valid(self):
        store = RunStore(self.root, "T-1", "r-a")
        store.cancel_flag.parent.mkdir(parents=True, exist_ok=True)
        store.cancel_flag.write_text("x", encoding="utf-8")
        self.assertEqual(store.cancel_status(), "forged")
        store.cancel_flag.unlink()
        self.assertEqual(store.cancel_status(), "none")
        store.request_cancel()
        self.assertEqual(store.cancel_status(), "valid")
        other = RunStore(self.root, "T-1", "r-b")
        other.cancel_flag.parent.mkdir(parents=True, exist_ok=True)
        other.cancel_flag.write_text(store.cancel_flag.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(other.cancel_status(), "forged")  # the MAC covers the run id

    def test_abort_against_a_silent_live_supervisor_is_reported_not_swallowed(self):
        first = self.sup(authorizer=lambda r: False).start("T-1", "x")
        store = RunStore(self.root, "T-1", first["run_id"])
        lock = store.acquire()  # a "live" supervisor that never reacts to the request
        try:
            with self.assertRaises(StoreError) as caught:
                self.sup().abort("T-1", first["run_id"], ack_timeout=1.0)
            self.assertIn("não confirmado", str(caught.exception))
            self.assertEqual(store.cancel_status(), "valid")
        finally:
            store.release(lock)

    def test_a_key_outside_the_worktree_is_used(self):
        RunStore(self.root, "T-1", "r-k").request_cancel()
        key = Path(os.environ["GODOT_AI_HARNESS_STATE"]) / "cancel.key"
        self.assertTrue(key.is_file())
        self.assertNotIn(self.root.resolve(), key.resolve().parents)


class HardeningL2KeyLocationTests(Base):
    def with_state(self, value):
        os.environ["GODOT_AI_HARNESS_STATE"] = str(value)

    def test_a_key_location_inside_the_worktree_or_git_dir_is_refused(self):
        for inside in (self.root / ".cache" / "harness-state", self.root / ".git" / "harness", self.root):
            self.with_state(inside)
            with self.assertRaises(StoreError, msg=str(inside)):
                RunStore(self.root, "T-1", "r-k").request_cancel()
            self.assertFalse((inside / "cancel.key").exists())
            with self.assertRaises(StoreError):
                self.sup().start("T-1", "x")  # refused before anything runs

    def test_relative_paths_and_links_are_judged_by_where_they_resolve(self):
        self.with_state(os.path.relpath(self.root / "rel-state", Path.cwd()) if os.path.splitdrive(str(self.root))[0] == os.path.splitdrive(str(Path.cwd()))[0] else self.root / "rel-state")
        with self.assertRaises(StoreError):
            RunStore(self.root, "T-1", "r-k").request_cancel()
        link = Path(self._tmp.name) / "link"
        if not _symlink_supported(Path(self._tmp.name)):
            return
        (self.root / "target").mkdir()
        os.symlink(self.root / "target", link, target_is_directory=True)
        self.with_state(link)
        with self.assertRaises(StoreError):
            RunStore(self.root, "T-1", "r-k").request_cancel()

    def test_a_key_outside_is_accepted(self):
        RunStore(self.root, "T-1", "r-k").request_cancel()
        self.assertEqual(RunStore(self.root, "T-1", "r-k").cancel_status(), "valid")


class HardeningL1MalformedStateHandoffTests(Base):
    def test_a_malformed_unrelated_state_does_not_break_the_handoff_and_the_valid_one_still_counts(self):
        raw = raw_config(per_role={"gate": agent("gate", extra=["--self-record", "same"])})
        run = self.sup(raw).start("T-1", "x")
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        for index, content in enumerate(('{"steps": null}', '{"steps": [null, 3, {"result_path": 5}]}', "[1]", "{broken")):
            other = self.root / ".chat-decisions" / "runs" / "T-1" / f"zz-bad-{index}"
            other.mkdir(parents=True)
            (other / "state.json").write_text(content, encoding="utf-8")
        done = subprocess.run([sys.executable, str(SCRIPTS / "agent_handoff.py"), "--root", str(self.root), "handoff", "--task-id", "T-1", "--to", "HUMAN"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        criteria = json.loads(done.stdout)["criteria"]
        self.assertIn("coordenador-criterio", criteria)
        self.assertIn("gate-criterio", criteria)


class HardeningM1CanonicalCriteriaFallbackTests(Base):
    def handoff_after_corrupting(self, mutate):
        extra = ["--criteria", "C1,C2"]
        raw = raw_config(per_role={r: agent(r, extra=["--self-record", "same", *extra] if r == "gate" else extra) for r in ("reviewer", "qa", "gate")})
        raw["agents"]["code"] = agent("code", extra=["--write", "out/a.txt", *extra], ownership=["out/*"])
        run = self.sup(raw).start("T-1", "x", criteria=["C1", "C2"])
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        state_file = RunStore(self.root, "T-1", run["run_id"]).dir / "state.json"
        data = json.loads(state_file.read_text(encoding="utf-8"))
        gate = [step for step in data["steps"] if step["role"] == "gate"][-1]
        mutate(data, gate)
        state_file.write_text(json.dumps(data), encoding="utf-8")
        done = subprocess.run([sys.executable, str(SCRIPTS / "agent_handoff.py"), "--root", str(self.root), "handoff", "--task-id", "T-1", "--to", "HUMAN"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_invalid_accumulated_list_falls_back_to_the_canonical_run_criteria(self):
        package = self.handoff_after_corrupting(lambda data, gate: gate.update(criteria_carried=None))
        self.assertEqual(package["criteria"][:2], ["C1", "C2"])  # canonical order kept
        self.assertEqual(len(package["criteria"]), len(set(package["criteria"])))
        self.assertIn("gate-criterio", package["criteria"])
        self.assertNotIn("warnings", package)

    def test_nothing_recoverable_is_reported_not_silent(self):
        def both(data, gate):
            gate["criteria_carried"] = "x"
            data["criteria"] = None

        package = self.handoff_after_corrupting(both)
        self.assertIn("gate-criterio", package["criteria"])  # what the record itself evidences survives
        self.assertTrue(package["warnings"])
        self.assertIn("incompleta", package["warnings"][0])


class HardeningM2CanonicalUnionTests(unittest.TestCase):
    """Invariant: no valid canonical run criterion disappears, whatever the accumulated list holds."""

    def package(self, accumulated, canonical):
        import argparse
        import io
        from unittest.mock import patch

        rel = ".chat-decisions/gate/AGENT_RESULT_T.json"
        record = {"protocol": "AGENT_RESULT", "role": "gate", "task_id": "T", "status": "evaluated", "verdict": "fail", "next_agent": "Code", "scope_changed": False, "blocking_issue": False, "changed_files": [], "evidence": [{"criterion": "C1", "semantic_verdict": "fail"}], "limitations": [], "commit_performed": False, "push_performed": False, "human_approval": "pending", "metadata": {}}
        state = {"task_id": "T", "run_id": "RUN", "criteria": canonical, "steps": [{"index": 5, "role": "gate", "result_path": rel, "criteria_carried": accumulated}]}
        out = io.StringIO()
        with patch.object(handoff.Journal, "latest", return_value={"result": rel}),                 patch.object(handoff, "load_json", lambda path: state if path.name == "state.json" else record),                 patch.object(Path, "is_dir", return_value=True), patch.object(Path, "glob", return_value=[Path("mock-related/state.json")]),                 patch.object(handoff, "git_baseline", return_value={"available": True}), patch("sys.stdout", out):
            code = handoff.cmd_handoff(argparse.Namespace(root=".", task_id="T", to="Code"))
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_no_canonical_criterion_vanishes_for_any_accumulated_value(self):
        canonical = ["C1", "C2"]
        for accumulated in (None, [None], [], [3, {"x": 1}], ["", "  "], "C1", {"a": 1}, ["C9", None], ["C2", "C2", "C1"], ["C1", 7, "C2"]):
            with self.subTest(accumulated=accumulated):
                criteria = self.package(accumulated, canonical)["criteria"]
                self.assertEqual(criteria[:2], canonical)
                self.assertEqual(len(criteria), len(set(criteria)))
                if accumulated == ["C9", None]:
                    self.assertIn("C9", criteria)  # valid members of the accumulated list still add information

    def test_invalid_canonical_and_unintact_accumulated_is_reported(self):
        for canonical in (None, [None], "C1"):
            with self.subTest(canonical=canonical):
                package = self.package([None], canonical)
                self.assertEqual(package["criteria"], ["C1"])  # the record's own evidence survives
                self.assertTrue(package.get("warnings"))

    def test_intact_accumulated_without_canonical_is_not_a_warning(self):
        package = self.package(["C1", "C2"], None)
        self.assertEqual(package["criteria"], ["C1", "C2"])
        self.assertNotIn("warnings", package)


class HardeningF1LockReleaseSupervisorTests(Base):
    def test_the_lock_guard_created_by_release_is_not_journal_tampering(self):
        from supervisor import workspace

        store = RunStore(self.root, "T-1", "r-guard")
        prefix = store.dir.relative_to(self.root).as_posix() + "/"
        lock = store.acquire()
        before = workspace.journal_manifest(self.root, prefix)
        store.release(lock)  # release works under the permanent .takeover guard, which therefore exists now
        self.assertTrue(lock.with_name(lock.name + ".takeover").exists())
        after = workspace.journal_manifest(self.root, prefix)
        self.assertEqual(after, before)
        self.assertEqual(workspace.journal_problems(self.root, before, after, "coordenador", "T-1"), [])

    def test_a_lock_that_cannot_be_released_blocks_the_run_and_exits_2(self):
        from unittest.mock import patch

        import agent_supervisor as cli

        def broken(lock, timeout=None):
            raise handoff.LockReleaseError("lock_release_failed: simulado")

        with patch.object(handoff, "release_lock", broken):
            run = self.run_all(raw_config())
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "lock_release_failed"), run.get("reason"))
        self.assertEqual(cli.exit_for(run), 2)
        stored = RunStore(self.root, "T-1", run["run_id"]).load_state()
        self.assertEqual(stored["state"], "BLOCKED")  # persisted, not only in memory
        self.assertEqual(stored["reason"]["code"], "lock_release_failed")


class HardeningN1InstalledVersionTests(Base):
    """Review N1 / E3: the flag list is validated for a CLI version; the installed executable must report exactly that version."""

    def versioned(self, role="coordenador", version="2.1.326"):
        import dataclasses

        config = cfg.parse_config(raw_config(), test_mode=True)
        agents = dict(config.agents)
        agents[role] = dataclasses.replace(agents[role], cli_version=version)  # the fake agent stands in for a claude/codex step
        return dataclasses.replace(config, agents=agents)

    def spy_runner(self, sent):
        class Spy(ProcessRunner):
            def run(_inner, spec, cancel, on_start):
                sent.append(spec.argv)
                return super().run(spec, cancel, on_start)

        return Spy()

    def events(self, run):
        return RunStore(self.root, "T-1", run["run_id"]).read_events()

    def test_an_installed_version_different_from_the_configured_one_blocks_before_any_process(self):
        sent, probed = [], []
        probe = lambda executable, env, cwd, cancel: probed.append(executable) or "2.1.400"  # noqa: E731
        run = Supervisor(self.root, self.versioned(), authorizer=ALLOW_ALL, runner=self.spy_runner(sent), version_probe=probe).start("T-1", "x")
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "cli_version_mismatch"))
        self.assertEqual(sent, [])  # the prompt was never given to the CLI
        self.assertEqual(len(probed), 1)
        detail = run["reason"]["detail"]
        self.assertIn("2.1.400", detail)
        self.assertIn("2.1.326", detail)
        self.assertIn("cli_help.py capture", detail)
        self.assertEqual(run["steps"][0]["attempts"], [])  # no attempt was consumed
        from agent_supervisor import exit_for

        self.assertEqual(exit_for(run), 1)

    def test_a_version_that_cannot_be_verified_blocks_before_any_process(self):
        from supervisor.cliversion import VersionProbeError

        sent = []

        def probe(executable, env, cwd, cancel):
            raise VersionProbeError("`--version` excedeu 20s")

        run = Supervisor(self.root, self.versioned(), authorizer=ALLOW_ALL, runner=self.spy_runner(sent), version_probe=probe).start("T-1", "x")
        self.assertEqual((run["state"], self.reason(run)), ("BLOCKED", "cli_version_unverified"))
        self.assertEqual(sent, [])

    def test_the_matching_version_proceeds_and_is_recorded_in_the_event_chain(self):
        sent, probed = [], []
        probe = lambda executable, env, cwd, cancel: probed.append(executable) or "2.1.326"  # noqa: E731
        run = Supervisor(self.root, self.versioned(), authorizer=ALLOW_ALL, runner=self.spy_runner(sent), version_probe=probe).start("T-1", "x")
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))
        self.assertEqual(len(probed), 1)  # only the step whose provider has an annotated list is probed
        checked = [e for e in self.events(run) if e.get("type") == "cli_version_checked"]
        self.assertEqual([(e["data"]["role"], e["data"]["version"]) for e in checked], [("coordenador", "2.1.326")])

    def test_plan_and_dry_run_never_probe_the_installed_version(self):
        probed = []
        sup = Supervisor(self.root, self.versioned(), authorizer=ALLOW_ALL, version_probe=lambda executable, env, cwd, cancel: probed.append(executable) or "0.0.0")
        report = sup.plan("T-1")
        self.assertEqual(probed, [])
        self.assertEqual(report["steps"][0]["cli_version"], "2.1.326")
        self.assertFalse(report["process_started"])

    def test_the_expected_version_comes_from_cli_version_or_the_recorded_one(self):
        claude = {"provider": "claude", "executable": "claude", "model": "claude-sonnet-5-5", "args": ["-p", "--model", "{model}"], "ownership": ["out/*"]}
        self.assertEqual(cfg.parse_config({"agents": {"code": claude}}).agents["code"].cli_version, "2.1.326")
        self.assertEqual(cfg.parse_config({"agents": {"code": {**claude, "cli_version": "2.1.326"}}}).agents["code"].cli_version, "2.1.326")
        codex = {"provider": "codex", "executable": "codex", "model": "gpt-6.1-sol", "args": ["exec", "-m", "{model}", "-s", "read-only", "-C", "{cwd}", "-"]}
        self.assertEqual(cfg.parse_config({"agents": {"reviewer": codex}}).agents["reviewer"].cli_version, "0.169.0")
        self.assertEqual(cfg.parse_config(raw_config(), test_mode=True).agents["code"].cli_version, "")

    def test_cancellation_signalled_during_the_probe_aborts_before_any_attempt_even_if_the_version_matches(self):
        """R12-1: the probe returns the right version, but the operator cancelled while it ran: no attempt, no prompt, no process."""
        cancel, sent = threading.Event(), []

        def probe(executable, env, cwd, should_cancel):
            cancel.set()  # lands while the probe runs; the probe itself still reports the expected version
            return "2.1.326"

        run = Supervisor(self.root, self.versioned(), authorizer=ALLOW_ALL, runner=self.spy_runner(sent), version_probe=probe, cancel_event=cancel).start("T-1", "x")
        self.assertEqual((run["state"], self.reason(run)), ("ABORTED", "cancelled"))
        self.assertEqual(sent, [])
        self.assertEqual(sum(len(step["attempts"]) for step in run["steps"]), 0)
        types = [e["type"] for e in self.events(run)]
        self.assertNotIn("process_started", types)
        self.assertNotIn("cli_version_checked", types)

    def test_a_cancelled_probe_aborts_without_attempt_or_exception(self):
        from supervisor.cliversion import VersionProbeCancelled

        sent = []

        def probe(executable, env, cwd, should_cancel):
            raise VersionProbeCancelled("cancelamento durante `--version`")

        run = Supervisor(self.root, self.versioned(), authorizer=ALLOW_ALL, runner=self.spy_runner(sent), version_probe=probe).start("T-1", "x")
        self.assertEqual((run["state"], self.reason(run)), ("ABORTED", "cancelled"))
        self.assertEqual(sent, [])
        self.assertEqual(sum(len(step["attempts"]) for step in run["steps"]), 0)

    def test_the_real_probe_runs_through_the_supervisor_with_the_installed_version(self):
        import platform

        sent = []
        run = Supervisor(self.root, self.versioned(version=platform.python_version()), authorizer=ALLOW_ALL, runner=self.spy_runner(sent)).start("T-1", "x")
        self.assertEqual(run["state"], "AWAITING_HUMAN", run.get("reason"))  # default probe: `<python> --version` through the ProcessRunner
        checked = [e for e in self.events(run) if e.get("type") == "cli_version_checked"]
        self.assertEqual([e["data"]["version"] for e in checked], [platform.python_version()])
        mismatch = Supervisor(self.root, self.versioned(version="0.0.1"), authorizer=ALLOW_ALL, runner=self.spy_runner([]))
        blocked = mismatch.start("T-2", "x")
        self.assertEqual((blocked["state"], self.reason(blocked)), ("BLOCKED", "cli_version_mismatch"))

    def probe_script(self, code):
        from unittest.mock import patch

        from supervisor import cliversion

        return cliversion, patch.object(cliversion, "VERSION_ARGS", ("-c", code))

    def test_the_real_probe_reads_the_version_of_the_executable_and_fails_closed(self):
        from supervisor import cliversion

        self.assertRegex(cliversion.probe_cli_version(sys.executable, os.environ, str(self.root)), r"^\d+\.\d+\.\d+")  # `python --version`: no shell, no prompt
        with self.assertRaises(cliversion.VersionProbeError):
            cliversion.probe_cli_version(str(Path(self._tmp.name) / "does-not-exist.exe"), os.environ, str(self.root))
        for code, expected in (("import sys; print('2.1.326'); sys.exit(3)", "exit 3"), ("print('sem versao')", "versão")):
            module, patched = self.probe_script(code)
            with patched, self.assertRaises(module.VersionProbeError) as caught:
                module.probe_cli_version(sys.executable, os.environ, str(self.root))
            self.assertIn(expected, str(caught.exception))

    def test_the_probe_collects_a_bounded_amount_of_output_while_it_is_produced(self):
        """R12-2: a CLI that writes megabytes to `--version` is capped during the collection (not truncated after) and refused."""
        from unittest.mock import patch

        module, patched = self.probe_script("import sys; sys.stdout.write('9' * 5_000_000); sys.stderr.write('e' * 5_000_000)")
        kept = []
        real_run = module.ProcessRunner.run

        def spying_run(self_runner, spec, cancel=lambda: False, on_start=lambda pid: None):
            outcome = real_run(self_runner, spec, cancel, on_start)
            kept.append((len(outcome.stdout), len(outcome.stderr)))
            return outcome

        with patched, patch.object(module.ProcessRunner, "run", spying_run), self.assertRaises(module.VersionProbeError) as caught:
            module.probe_cli_version(sys.executable, os.environ, str(self.root))
        self.assertIn("mais de", str(caught.exception))
        self.assertEqual(len(kept), 1)
        self.assertLessEqual(max(kept[0]), module.MAX_OUTPUT)  # what was ever held in memory, not just what was parsed

    def test_the_probe_that_never_stops_writing_is_killed_at_the_timeout(self):
        from unittest.mock import patch

        module, patched = self.probe_script("import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()")
        started = time.monotonic()
        with patched, patch.object(module, "PROBE_TIMEOUT", 1.0), self.assertRaises(module.VersionProbeError) as caught:
            module.probe_cli_version(sys.executable, os.environ, str(self.root))
        self.assertIn("excedeu", str(caught.exception))
        self.assertLess(time.monotonic() - started, 30)

    def test_cancelling_while_the_probe_is_running_terminates_it(self):
        module, patched = self.probe_script("import time; time.sleep(120)")
        started = time.monotonic()
        with patched, self.assertRaises(module.VersionProbeCancelled):
            module.probe_cli_version(sys.executable, os.environ, str(self.root), lambda: True)
        self.assertLess(time.monotonic() - started, 30)  # the tree was killed, not waited for


class HardeningN2PermissionModeTests(unittest.TestCase):
    """Review N2: the accepted `--permission-mode` values come from the recorded help of the version, not from an assumption."""

    def claude(self, role, mode, **extra):
        item = {"provider": "claude", "executable": "claude", "model": "claude-opus-5-5" if role == "coordenador" else "claude-sonnet-5-5", "args": ["-p", "--model", "{model}", "--permission-mode", mode], **extra}
        if role == "code":
            item["ownership"] = ["out/*"]
        return {"agents": {role: item}}

    def test_default_is_refused_because_the_recorded_2_1_326_help_does_not_list_it(self):
        for role in ("coordenador", "code"):
            with self.subTest(role=role), self.assertRaises(cfg.ConfigError) as caught:
                cfg.parse_config(self.claude(role, "default"))
            self.assertIn("permission-mode", " ".join(caught.exception.errors))

    def test_manual_is_not_assumed_equal_to_default_and_stays_refused(self):
        with self.assertRaises(cfg.ConfigError):
            cfg.parse_config(self.claude("coordenador", "manual"))

    def test_modes_per_role_and_the_example_follow_the_policy(self):
        self.assertTrue(cfg.parse_config(self.claude("coordenador", "plan")))
        self.assertTrue(cfg.parse_config(self.claude("code", "plan")))
        self.assertTrue(cfg.parse_config(self.claude("code", "acceptEdits")))
        for mode in ("acceptEdits", "auto", "bypassPermissions", "dontAsk"):
            with self.subTest(mode=mode), self.assertRaises(cfg.ConfigError):
                cfg.parse_config(self.claude("coordenador", mode))
        loaded = cfg.load_config(ROOT / "docs" / "harness" / "supervisor.example.toml")
        self.assertIn("plan", loaded.agents["coordenador"].args)
        self.assertIn("acceptEdits", loaded.agents["code"].args)


if __name__ == "__main__":
    unittest.main()
