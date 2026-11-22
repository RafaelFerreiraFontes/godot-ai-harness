#!/usr/bin/env python3
"""02C supervisor CLI: plan / run / resume / status / abort.

Safe by default: `plan` and `run --dry-run` never start a process or write anything;
`run --execute` starts provider CLIs only for roles named in --authorize (or confirmed
interactively with --confirm-each).  Approval of the final result is always human.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

if sys.version_info < (3, 11):  # tomllib; the PATH `python` here may be 3.10 — use `py -3`
    print(json.dumps({"error": "Python >= 3.11 é necessário (use py -3)"}), file=sys.stderr)
    raise SystemExit(2)

from supervisor.config import ROLES, ConfigError, load_config  # noqa: E402
from supervisor.engine import AuthRequest, Supervisor  # noqa: E402
from supervisor.monitor import status, verify  # noqa: E402
from supervisor.states import ROUTE, State  # noqa: E402
from supervisor.store import StoreError  # noqa: E402


def emit(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def make_authorizer(args: argparse.Namespace):
    allowed = {r.strip() for r in (args.authorize or "").split(",") if r.strip()}
    unknown = allowed - set(ROLES)
    if unknown:
        raise ConfigError([f"--authorize com papel inválido: {sorted(unknown)}"])

    promoted: set[tuple[str, str, str]] = set()  # (task, run, role) the human promoted at the prompt: never valid for another run

    def authorize(request: AuthRequest) -> bool | str:
        """Pre-authorization wins and never prompts; --confirm-each asks once per step only for the other roles.

        The return value is the *origin* recorded in the `authorized` event: `flag`, `interactive` (a yes
        for this single step, never remembered) or `interactive_upgrade` (the human answered `a`: that role
        is pre-authorized for the rest of *this run only*; it is never persisted, a resume asks again, and
        no agent output can trigger it).
        """
        if request.role in allowed:
            return "flag"
        key = (request.task_id, request.run_id, request.role)
        if key in promoted:
            return "interactive_upgrade"
        if args.confirm_each:
            try:
                answer = input(f"Autorizar {request.role} (modelo {request.model}, {request.executable})? [s=este passo / a=este papel neste run / N] ")
            except (EOFError, OSError):
                return False  # no answer is a refusal, never a traceback or an implicit yes
            choice = answer.strip().lower()
            if choice in ("a", "always", "sempre"):
                promoted.add(key)
                return "interactive_upgrade"
            return "interactive" if choice in ("s", "sim", "y", "yes") else False
        return False

    return authorize


def interactive_stdin() -> bool:
    """A real terminal on stdin. On Windows `NUL` reports isatty()=True, so ask the console API instead."""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        mode = ctypes.c_ulong()
        return bool(kernel32.GetConsoleMode(kernel32.GetStdHandle(-10), ctypes.byref(mode)))
    return sys.stdin.isatty()


def check_authorization_flags(args: argparse.Namespace, *, executing: bool) -> None:
    """Exit-2 usage errors raised before any process or write."""
    if not executing and (args.authorize or args.confirm_each):
        raise ConfigError(["--authorize/--confirm-each só valem com --execute ou resume; plan/--dry-run não iniciam processo"])
    if executing and args.confirm_each and not interactive_stdin():
        raise ConfigError(["--confirm-each exige terminal interativo (stdin sem TTY); use --authorize ROLE para pré-autorizar"])


def build(args: argparse.Namespace, *, authorizer=None, cancel=None) -> Supervisor:
    config = load_config(Path(args.config), test_mode=args.test_mode)
    return Supervisor(Path(args.root), config, authorizer=authorizer, cancel_event=cancel)


def read_criteria(args: argparse.Namespace) -> list[str]:
    """Declared criteria (plan/handoff): --criterion (repeatable) plus one per line of --criteria-file."""
    items = list(args.criterion or [])
    if args.criteria_file:
        items += [line.strip() for line in Path(args.criteria_file).read_text(encoding="utf-8-sig").splitlines() if line.strip() and not line.lstrip().startswith("#")]
    return items


def exit_for(run: dict) -> int:
    if (run.get("reason") or {}).get("code") == "lock_release_failed":
        return 2  # a lock that could not be released is an operational error, not just a blocked run
    return 1 if run["state"] in (State.BLOCKED.value, State.FAILED.value, State.ABORTED.value, State.ITERATION_LIMIT_EXCEEDED.value) else 0


def cmd_plan(args: argparse.Namespace) -> int:
    report = build(args).plan(args.task_id, args.from_role)
    emit(report)
    return 0 if report["ready"] else 1


def install_sigint(cancel: threading.Event) -> None:
    signal.signal(signal.SIGINT, lambda *_: cancel.set())


def cmd_run(args: argparse.Namespace) -> int:
    if args.dry_run == args.execute:
        raise ConfigError(["escolha exatamente um: --dry-run ou --execute"])
    check_authorization_flags(args, executing=args.execute)
    if args.dry_run:
        return cmd_plan(args)
    request = Path(args.request).read_text(encoding="utf-8-sig") if args.request else ""
    cancel = threading.Event()
    install_sigint(cancel)
    run = build(args, authorizer=make_authorizer(args), cancel=cancel).start(args.task_id, request, args.from_role, "test" if args.test_mode else "execute", criteria=read_criteria(args))
    emit({"run_id": run["run_id"], "state": run["state"], "reason": run.get("reason")})
    return exit_for(run)


def cmd_resume(args: argparse.Namespace) -> int:
    if not args.confirm:
        raise ConfigError(["retomada exige --confirm explícito"])
    check_authorization_flags(args, executing=True)
    cancel = threading.Event()
    install_sigint(cancel)
    run = build(args, authorizer=make_authorizer(args), cancel=cancel).resume(args.task_id, args.run_id)
    emit({"run_id": run["run_id"], "state": run["state"], "reason": run.get("reason")})
    return exit_for(run)


def cmd_status(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    report = status(root, args.task_id, args.run_id)
    if not args.verify:
        emit(report)
        return 0
    if not (args.task_id and args.run_id):
        raise ConfigError(["--verify exige --task-id e --run-id"])
    report["verify"] = verify(root, args.task_id, args.run_id)  # read-only: nothing is written or repaired
    emit(report)
    return 0 if report["verify"]["ok"] else 1


def cmd_abort(args: argparse.Namespace) -> int:
    run = build(args).abort(args.task_id, args.run_id)
    emit({"run_id": run["run_id"], "state": run["state"]})
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__)
    top.add_argument("--root", default=".", help="raiz do worktree")
    sub = top.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, task: bool = True) -> None:
        p.add_argument("--config", required=True)
        p.add_argument("--test-mode", action="store_true", help="aceita provider 'fake' (somente fixtures)")
        if task:
            p.add_argument("--task-id", required=True)

    plan = sub.add_parser("plan")
    common(plan)
    plan.add_argument("--from-role", choices=ROUTE, default="coordenador")
    plan.set_defaults(func=cmd_plan)
    run = sub.add_parser("run")
    common(run)
    run.add_argument("--from-role", choices=ROUTE, default="coordenador")
    run.add_argument("--request", help="arquivo com o pedido/plano (dado não confiável)")
    run.add_argument("--criterion", action="append", help="critério declarado (repetível); Code e juízes precisam de evidência pass para cada um")
    run.add_argument("--criteria-file", help="arquivo com um critério por linha (ex.: checklist histórico A1–A17); # comenta")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--execute", action="store_true")
    run.add_argument("--authorize", help="papéis autorizados a executar, separados por vírgula")
    run.add_argument("--confirm-each", action="store_true")
    run.set_defaults(func=cmd_run)
    resume = sub.add_parser("resume")
    common(resume)
    resume.add_argument("--run-id", required=True)
    resume.add_argument("--confirm", action="store_true")
    resume.add_argument("--authorize")
    resume.add_argument("--confirm-each", action="store_true")
    resume.set_defaults(func=cmd_resume)
    stat = sub.add_parser("status")
    stat.add_argument("--task-id")
    stat.add_argument("--run-id")
    stat.add_argument("--verify", action="store_true", help="somente leitura: confere cadeia de eventos, hashes, índice e registros da execução")
    stat.set_defaults(func=cmd_status)
    abort = sub.add_parser("abort")
    common(abort)
    abort.add_argument("--run-id", required=True)
    abort.set_defaults(func=cmd_abort)
    return top


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # a legacy code page (cp1252) must never turn output into a traceback
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, StoreError, OSError) as exc:
        errors = exc.errors if isinstance(exc, ConfigError) else [str(exc)]
        print(json.dumps({"error": errors}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
