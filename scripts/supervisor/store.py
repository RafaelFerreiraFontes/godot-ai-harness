"""RunStore: atomic state.json, hash-chained events.jsonl, per-task and per-run locks.

Lives under .chat-decisions/runs/<task_id>/<run_id>/ (private, git-ignored).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import agent_handoff as handoff

SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class StoreError(RuntimeError):
    pass


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class RunStore:
    def __init__(self, root: Path, task_id: str, run_id: str) -> None:
        for label, value in (("task_id", task_id), ("run_id", run_id)):
            if not SAFE.fullmatch(value):
                raise StoreError(f"{label} inválido")
        self.root = root
        self.task_id, self.run_id = task_id, run_id
        self.dir = root / ".chat-decisions" / "runs" / task_id / run_id
        self.state_path = self.dir / "state.json"
        self.events_path = self.dir / "events.jsonl"
        self._cancel_path: Path | None = None

    # --- locks -------------------------------------------------------------------
    def acquire(self) -> Path:
        """One live supervisor per task: refuse while another process owns the lock; a stale lock is taken over atomically."""
        lock = self.dir.parent / "active.lock"
        if not handoff.take_lock(lock, f"run={self.run_id}"):
            raise StoreError(f"já existe uma execução ativa para {self.task_id}: {lock}")
        return lock

    @staticmethod
    def release(lock: Path) -> None:
        handoff.release_lock(lock)

    # --- state ---------------------------------------------------------------------
    def save_state(self, state: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        state["updated_at"] = now_iso()
        handoff.atomic_write(self.state_path, json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    def load_state(self) -> dict[str, Any]:
        try:
            return handoff.load_json(self.state_path)
        except (OSError, ValueError) as exc:
            raise StoreError(f"state.json ilegível: {exc}") from exc

    # --- events (append-only, hash chained) ----------------------------------------
    def _last_hash(self) -> tuple[int, str]:
        if not self.events_path.exists():
            return 0, "0" * 64
        last = None
        for line in self.events_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                last = json.loads(line)
        return (last["seq"], last["hash"]) if last else (0, "0" * 64)

    def append_event(self, kind: str, data: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        seq, prev = self._last_hash()
        body = {"seq": seq + 1, "ts": now_iso(), "type": kind, "data": data, "prev": prev}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        with self.events_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({**body, "hash": digest}, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def read_events(self) -> list[dict[str, Any]]:
        if not self.events_path.exists():
            return []
        return [json.loads(line) for line in self.events_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def verify_events(self) -> bool:
        """False for a broken chain *and* for anything unreadable/malformed (never raises)."""
        prev = "0" * 64
        try:
            for event in self.read_events():
                body = {k: event[k] for k in ("seq", "ts", "type", "data", "prev")}
                if event["prev"] != prev or event["hash"] != hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest():
                    return False
                prev = event["hash"]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        return True

    # --- cancellation channel (cross-process abort) --------------------------------
    @property
    def cancel_flag(self) -> Path:
        """Outside the work tree, inside the worktree's own git dir (`<git-dir>/supervisor-cancel/<task>/<run>.flag`).

        The child's writable area is the work tree, so a request cannot be forged or silently removed by editing
        files there; anything that appears at `<run dir>/cancel.flag` is just a stray file and is flagged as tampering.
        """
        if self._cancel_path is None:
            try:
                done = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=self.root, capture_output=True, check=True, timeout=30)
                base = Path(done.stdout.decode("utf-8", "replace").strip()) / "supervisor-cancel" / self.task_id
            except (OSError, subprocess.SubprocessError):
                raise StoreError("diretório git indisponível: o canal de cancelamento exige um repositório")
            self._cancel_path = base / f"{self.run_id}.flag"
        return self._cancel_path

    def request_cancel(self) -> None:
        """Operator-side abort request: a MAC over (task, run, time, nonce) with the per-user key (see `_cancel_key`)."""
        ts, nonce = now_iso(), os.urandom(8).hex()
        mac = hmac.new(_cancel_key(self.root), f"{self.task_id}|{self.run_id}|{ts}|{nonce}".encode(), hashlib.sha256).hexdigest()
        self.cancel_flag.parent.mkdir(parents=True, exist_ok=True)
        self.cancel_flag.write_text(json.dumps({"task": self.task_id, "run": self.run_id, "ts": ts, "nonce": nonce, "mac": mac}), encoding="utf-8")

    def cancel_status(self) -> str:
        """`none`, `valid` (a request authenticated by the per-user key) or `forged` (present but not authentic).

        A forged request is never obeyed: it is evidence that something other than the operator wrote the channel.
        """
        try:
            raw = self.cancel_flag.read_text(encoding="utf-8")
        except FileNotFoundError:
            return "none"
        except (OSError, UnicodeDecodeError, StoreError):
            return "forged"
        try:
            data = json.loads(raw)
            expected = hmac.new(_cancel_key(self.root, create=False), f"{data['task']}|{data['run']}|{data['ts']}|{data['nonce']}".encode(), hashlib.sha256).hexdigest()
            ok = data["task"] == self.task_id and data["run"] == self.run_id and hmac.compare_digest(expected, str(data["mac"]))
        except (ValueError, KeyError, TypeError, OSError, StoreError):
            ok = False
        return "valid" if ok else "forged"


def _git_dirs(root: Path) -> list[Path]:
    dirs = []
    for flag in ("--absolute-git-dir", "--path-format=absolute"):
        argv = ["git", "rev-parse", flag] + (["--git-common-dir"] if flag != "--absolute-git-dir" else [])
        try:
            done = subprocess.run(argv, cwd=root, capture_output=True, check=True, timeout=30)
            dirs.append(Path(done.stdout.decode("utf-8", "replace").strip()).resolve())
        except (OSError, subprocess.SubprocessError):
            continue
    return dirs


def cancel_state_dir(root: Path) -> Path:
    """Where the per-user key lives; refused when it resolves (links and relative paths included) inside the worktree or the git dir.

    Per-user secret kept outside the work tree *and* outside the git dir (`$GODOT_AI_HARNESS_STATE`, else the user's
    state directory). A request is only authentic if its MAC was made with this key, so a child that can merely write
    inside the repository cannot forge one. It protects against a child that cannot read the user's state directory;
    the CLI sandbox that must guarantee that was not exercised."""
    base = os.environ.get("GODOT_AI_HARNESS_STATE")
    if base:
        folder = Path(base)
    elif os.name == "nt":
        folder = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "godot-ai-harness"
    else:
        folder = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "godot-ai-harness"
    resolved = folder.resolve()  # relative paths and links are judged by where they really point
    for forbidden in [root.resolve(), *_git_dirs(root)]:
        if resolved == forbidden or forbidden in resolved.parents:
            raise StoreError(f"diretório de estado do cancelamento ({resolved}) está dentro do worktree/git dir ({forbidden}); a chave precisa ficar fora do alcance do filho")
    return folder


def _cancel_key(root: Path, create: bool = True) -> bytes:
    folder = cancel_state_dir(root)
    path = folder / "cancel.key"
    if path.is_symlink():
        raise StoreError("cancel.key não pode ser um link")
    if path.is_file():
        return path.read_bytes()
    if not create:
        raise OSError("chave de cancelamento ausente")
    folder.mkdir(parents=True, exist_ok=True)
    key = os.urandom(32)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return path.read_bytes()
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
    return key


def list_runs(root: Path, task_id: str | None = None) -> list[tuple[str, str]]:
    base = root / ".chat-decisions" / "runs"
    if not base.is_dir():
        return []
    out = []
    for task_dir in sorted(p for p in base.iterdir() if p.is_dir() and (task_id is None or p.name == task_id)):
        out.extend((task_dir.name, run.name) for run in sorted(task_dir.iterdir()) if (run / "state.json").is_file())
    return out
