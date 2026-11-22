"""Git workspace snapshots and the ownership guard (read-only Git commands only).

Fail-closed model (T02C-HARDENING-001):

* `git status` never reports files matched by .gitignore, so a second read-only Git query
  (`ls-files --others --ignored --exclude-standard`) lists them.  Ignored files are fingerprinted
  by size and modification time only: their *content* is never read, hashed or persisted, because
  it may be private.
* Symlinks and junctions are fingerprinted as the link itself (never followed) and an agent may not
  create or change one, even inside its ownership.
* Changed paths must be normalized relative POSIX paths; glob matching is case-sensitive and
  segment-aware (`*` does not cross `/`; `**` does).
* Documented exceptions: the private journal (`.chat-decisions/`, which the supervisor itself
  writes between steps) and *ignored* cache directories (`__pycache__`, `.pytest_cache`, ...).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable

PRIVATE_PREFIX = ".chat-decisions/"
CACHE_TOKENS = ("__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".cache")
MAX_ENTRIES = 200_000  # more tracked-dirty/untracked/ignored entries than this: refuse instead of silently truncating
SYMLINK_PREFIXES = ("symlink:", "junction")
_JUNCTION_TAG = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT
_SHORT_NAME = re.compile(r"^[^.]{1,6}~\d+(\.[^.]*)?$")  # Windows 8.3 alias such as PROGRA~1


class SnapshotError(RuntimeError):
    pass


@dataclass(frozen=True)
class Snapshot:
    head: str
    files: dict[str, str]  # path -> fingerprint of every dirty/untracked/ignored file

    def to_json(self) -> dict:
        return {"head": self.head, "files": self.files, "digest": self.digest()}

    def digest(self) -> str:
        body = "\n".join(f"{p}\0{d}" for p, d in sorted(self.files.items()))
        return hashlib.sha256(f"{self.head}\n{body}".encode("utf-8")).hexdigest()

    @staticmethod
    def from_json(data: dict) -> "Snapshot":
        return Snapshot(data["head"], dict(data["files"]))


def _git(root: Path, *argv: str) -> bytes:
    try:
        done = subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false", *argv], stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=120,
                              env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise SnapshotError(f"git indisponível: {exc}") from exc
    if done.returncode != 0:
        raise SnapshotError(done.stderr.decode("utf-8", "replace").strip() or f"git {argv[0]} falhou")
    return done.stdout


def _is_cache(path: str) -> bool:
    return any(segment in CACHE_TOKENS for segment in path.split("/"))


def _fingerprint(root: Path, path: str, *, ignored: bool) -> str:
    """Describe one path without following links; ignored files are never read."""
    target = root / path
    try:
        info = os.lstat(target)
    except OSError:
        return "<absent>"
    if stat.S_ISLNK(info.st_mode):
        return "symlink:" + os.readlink(target)
    if getattr(info, "st_reparse_tag", 0) == _JUNCTION_TAG:
        return "junction"
    if ignored:
        return f"ignored:{info.st_size}:{info.st_mtime_ns}"
    if stat.S_ISREG(info.st_mode):
        return hashlib.sha256(target.read_bytes()).hexdigest()
    return "<absent>"


def take_snapshot(root: Path) -> Snapshot:
    head = _git(root, "rev-parse", "HEAD").decode().strip()
    raw = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all").split(b"\0")
    files: dict[str, str] = {}
    index = 0
    while index < len(raw):
        entry = raw[index]
        index += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2].decode(), entry[3:].decode("utf-8", "replace")
        if "R" in code or "C" in code:
            origin = raw[index].decode("utf-8", "replace") if index < len(raw) else ""  # the original path is a separate NUL field
            index += 1
            if origin and not origin.startswith(PRIVATE_PREFIX):
                files[origin] = f"{code}:{_fingerprint(root, origin, ignored=False)}"  # a rename also removes its source
        if path.startswith(PRIVATE_PREFIX):
            continue
        files[path] = f"{code}:{_fingerprint(root, path, ignored=False)}"  # XY keeps staging visible even when content is unchanged
    # Files hidden from `git status`: ignored ones, and tracked files flagged assume-unchanged / skip-worktree.
    for item in _git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z").split(b"\0"):
        path = item.decode("utf-8", "replace")
        if path and not path.startswith(PRIVATE_PREFIX) and not _is_cache(path):
            files.setdefault(path, _fingerprint(root, path, ignored=True))
        if len(files) > MAX_ENTRIES:
            raise SnapshotError(f"snapshot excede {MAX_ENTRIES} entradas; reduza os arquivos ignorados ou o escopo")
    for item in _git(root, "ls-files", "-v", "-z").split(b"\0"):
        if len(item) > 2 and (item[:1].islower() or item[:1] == b"S"):
            path = item[2:].decode("utf-8", "replace")
            files.setdefault(path, _fingerprint(root, path, ignored=False))
    files.update(_git_metadata(root))
    return Snapshot(head, files)


GIT_META = ".git-meta/"


def _file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "<absent>"


def _is_junction(path: Path) -> bool:
    checker = getattr(path, "is_junction", None)
    return bool(checker and checker())


def _tree_digest(directory: Path) -> str:
    """Name + content digest of every regular file below `directory` (hooks, info)."""
    parts = []
    if directory.is_dir():
        for item in sorted(directory.rglob("*")):
            name = item.relative_to(directory).as_posix()
            if item.is_symlink() or _is_junction(item):
                target = os.readlink(item) if item.is_symlink() else "<junction>"
                parts.append(f"{name}\0link:{target}")  # a link is part of the identity (its type and target), never skipped
            elif item.is_file():
                parts.append(f"{name}\0{_file_digest(item)}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _git_metadata(root: Path) -> dict[str, str]:
    """Identity of what an agent could change *around* the work tree: refs, index, config, hooks, info/exclude.

    Only digests are kept.  Any change is reported as a pseudo path under `.git-meta/`, which no ownership
    glob can ever cover, so it always ends in an ownership violation.
    """
    git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir").decode().strip())
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
    try:
        head_ref = _git(root, "symbolic-ref", "-q", "HEAD")
    except SnapshotError:
        head_ref = b"detached"
    refs = _git(root, "for-each-ref", "--format=%(refname) %(objectname)") + head_ref
    return {
        GIT_META + "refs": hashlib.sha256(refs).hexdigest(),
        GIT_META + "index": hashlib.sha256(_git(root, "ls-files", "-s", "-z")).hexdigest(),
        GIT_META + "config": hashlib.sha256((_file_digest(common / "config") + _file_digest(git_dir / "config.worktree")).encode()).hexdigest(),
        GIT_META + "hooks": _tree_digest(common / "hooks"),
        GIT_META + "info": _tree_digest(common / "info"),
    }


def changed_paths(before: Snapshot, after: Snapshot) -> list[str]:
    """Files whose fingerprint differs between snapshots (a clean file counts as '<clean>')."""
    names = set(before.files) | set(after.files)
    return sorted(n for n in names if before.files.get(n, "<clean>") != after.files.get(n, "<clean>"))


def normalize_path(path: str) -> str | None:
    """Canonical relative POSIX path, or None when it is unsafe (absolute, `..`, ADS, trailing dot/space, 8.3 alias, backslash)."""
    if not path or "\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return None
    out = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == ".." or ":" in segment or segment.endswith((".", " ")) or _SHORT_NAME.match(segment):
            return None
        out.append(segment)
    return "/".join(out) or None


@lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> "re.Pattern[str]":
    segments, parts = pattern.split("/"), []
    for position, segment in enumerate(segments):
        last = position == len(segments) - 1
        if segment == "**":
            parts.append(".*" if last else "(?:[^/]+/)*")
            continue
        body = "".join("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in segment)
        parts.append(body + ("" if last else "/"))
    return re.compile("".join(parts))


def glob_match(path: str, pattern: str) -> bool:
    """Case-sensitive, segment-aware glob: `*`/`?` stay inside a segment, `**` spans segments."""
    return _glob_regex(pattern).fullmatch(path) is not None


def ownership_violations(role: str, changed: list[str], patterns: tuple[str, ...], head_changed: bool) -> list[str]:
    """Only Code may change project files, and only inside its exclusive globs.

    Other roles may touch only paths their config explicitly allows (e.g. QA caches).
    """
    problems = []
    if head_changed:
        problems.append("HEAD mudou: commit/checkout não é autorizado")
    # Independent of config validation: read-only roles get no patterns at all, QA only cache globs.
    if role == "code":
        allowed = patterns
    elif role == "qa":
        allowed = tuple(p for p in patterns if any(token in p for token in CACHE_TOKENS))
    else:
        allowed = ()
    for path in changed:
        normalized = normalize_path(path)
        if path.startswith(GIT_META):  # reserved namespace: refs/index/config/hooks/info are never ownable
            problems.append(f"{role} alterou metadados do Git (refs, índice, config, hooks ou info): {path}")
        elif normalized is None:
            problems.append(f"{role} alterou fora do ownership: {path} (caminho não normalizado ou inseguro)")
        elif not any(glob_match(normalized, pattern) for pattern in allowed):
            problems.append(f"{role} alterou fora do ownership: {path}")
    return problems


def _is_link(fingerprint: str) -> bool:
    """Status entries carry a 2-letter XY code and a colon before the fingerprint ('?? ' + 'symlink:...')."""
    return fingerprint.startswith(SYMLINK_PREFIXES) or fingerprint[3:].startswith(SYMLINK_PREFIXES)


def guard(role: str, before: Snapshot, after: Snapshot, patterns: tuple[str, ...]) -> list[str]:
    """Every ownership problem between two snapshots, including symlink/junction creation or change."""
    changed = changed_paths(before, after)
    problems = ownership_violations(role, changed, patterns, before.head != after.head)
    for path in changed:
        if any(_is_link(snapshot.files.get(path, "")) for snapshot in (before, after)):
            problems.append(f"{role} criou ou alterou symlink/junction: {path}")
    return problems


JOURNAL = ".chat-decisions"
_ENTRY_NAME = re.compile(r"^(AGENT_RESULT_|prompt-log_|prompt-resume_)")
_REBUILT = (f"{JOURNAL}/index.json", f"{JOURNAL}/INDEX.md")


def journal_manifest(root: Path, run_prefix: str) -> dict[str, str]:
    """sha256 of every journal file except this run's own directory and live locks (hashes only, never content).

    Other tasks' run directories are exempt because their supervisors legitimately write them concurrently;
    other runs of *the same task* are static while this one is live and therefore protected.
    """
    base = root / JOURNAL
    task_runs = run_prefix.rsplit("/", 2)[0] + "/"  # .chat-decisions/runs/<task>/
    out: dict[str, str] = {}
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if path.is_symlink():
            out[path.relative_to(root).as_posix()] = "symlink:" + os.readlink(path)
            continue
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(f"{JOURNAL}/.locks/") or rel.startswith(run_prefix) or path.name in LIVE_LOCK_FILES:
            continue
        if rel.startswith(f"{JOURNAL}/runs/") and not rel.startswith(task_runs):
            continue
        out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


# The run lock and its permanent takeover guard are content-free live artifacts of the supervisor itself (`release_lock`
# and `take_lock` touch the guard); neither carries journal content, so neither counts as journal tampering.
LIVE_LOCK_FILES = ("active.lock", "active.lock.takeover")


LOG_HEADER = "# Registro não confiável\n\n"


def _sha(value: str | bytes) -> str:
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode("utf-8")).hexdigest()


def audit_record(root: Path, rel: str) -> tuple[dict | None, list[str], list[str]]:
    """Independent audit of one AGENT_RESULT and its artifacts: (data, problems, warnings). Reads, never writes.

    Checks schema, content hash, that the artifacts live in the same role directory under `.chat-decisions/`,
    the resume hash and the prompt-log body hash (legacy records only warn: the old hash cannot be reconstructed).
    """
    import agent_handoff as handoff

    problems: list[str] = []
    warnings: list[str] = []
    try:
        data = handoff.load_json(root / rel)
        meta = data["metadata"]
        body = {k: v for k, v in data.items() if k != "metadata"}
        if handoff.validate(body):
            problems.append("AGENT_RESULT inválido pelo schema")
        if meta["content_sha256"] != _sha(json.dumps(body, sort_keys=True, ensure_ascii=False)):
            problems.append("AGENT_RESULT não confere com content_sha256")
        directory = rel.rsplit("/", 1)[0] + "/"
        artifacts = {}
        for key, prefix in (("prompt_log", "prompt-log_"), ("resume", "prompt-resume_")):
            target = meta["artifacts"][key]
            if normalize_path(target) != target or not target.startswith(directory) or "/" in target[len(directory):] or not target[len(directory):].startswith(prefix):
                problems.append(f"artefato {key} fora do diretório do papel ou com nome inválido: {target}")
            else:
                artifacts[key] = target
        if "resume" in artifacts:
            resume = handoff.decode_text((root / artifacts["resume"]).read_bytes())
            if meta["resume_sha256"] != handoff.sha256_text(resume):
                problems.append("prompt-resume não confere com resume_sha256")
        if "prompt_log" in artifacts:
            log = handoff.decode_text((root / artifacts["prompt_log"]).read_bytes())
            text = log[len(LOG_HEADER):] if log.startswith(LOG_HEADER) else None
            if text is None:
                problems.append("prompt-log sem o cabeçalho esperado")
            elif "prompt_log_body_sha256" in meta:
                if _sha(text.strip()) != meta["prompt_log_body_sha256"]:
                    problems.append("corpo do prompt-log não confere com prompt_log_body_sha256")
            else:
                warnings.append("registro anterior a prompt_log_body_sha256: o hash legado do prompt-log não é reconstituível e não foi comparado")
        return data, problems, warnings
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return None, problems + [f"registro ilegível ou incompleto ({exc.__class__.__name__}: {exc})"], warnings


def run_manifest(run_dir: Path, exclude: tuple[str, ...]) -> dict[str, str]:
    """sha256 of every file in a run directory except the supervisor's own live files (state/events/cancel);
    links are recorded as links. The current attempt folder is compared whole: before the child runs it holds only prompt.md."""
    out: dict[str, str] = {}
    if not run_dir.is_dir():
        return out
    for path in sorted(run_dir.rglob("*")):
        rel = path.relative_to(run_dir).as_posix()
        if rel in exclude:
            continue
        if path.is_symlink() or _is_junction(path):
            out[rel] = "link"
        elif path.is_file():
            out[rel] = _sha(path.read_bytes())
    return out


def run_manifest_problems(before: dict[str, str], after: dict[str, str]) -> list[str]:
    problems = [f"alterou/removeu arquivo do próprio run: {rel}" for rel, digest in before.items() if after.get(rel) != digest]
    problems += [f"criou arquivo no próprio run: {rel}" for rel in sorted(set(after) - set(before))]
    return problems


def _entry_problem(root: Path, rel: str, role: str, task_id: str) -> tuple[str | None, set[str]]:
    """Why a new AGENT_RESULT cannot be trusted (identity, ownership of the task, hashes) and the artifacts it claims."""
    parts = rel.split("/")
    data, problems, _ = audit_record(root, rel)
    if data is None or problems:
        return f"{role} criou registro do journal sem hashes/vínculos válidos: {rel} ({'; '.join(problems)})", set()
    if "prompt_log_body_sha256" not in data["metadata"]:
        return f"{role} criou registro do journal sem prompt_log_body_sha256: {rel}", set()
    own_task = data["task_id"]
    if data["role"] != parts[1] or f"_{own_task}_" not in parts[2]:
        return f"{role} criou registro cujo conteúdo (papel/tarefa) não bate com o nome do arquivo: {rel}", set()
    if own_task == task_id and parts[1] != role:
        return f"{role} gravou no journal como outro papel ({parts[1]}): {rel}", set()
    return None, {data["metadata"]["artifacts"]["prompt_log"], data["metadata"]["artifacts"]["resume"]}


def journal_problems(root: Path, before: dict[str, str], after: dict[str, str], role: str, task_id: str) -> list[str]:
    """Existing entries may never change or vanish; every new file must belong to a fully valid new record of this
    step's role (any role for other tasks); stray prompt-logs/resumes are refused."""
    problems = []
    for rel, digest in before.items():
        if rel in _REBUILT:
            continue
        if rel not in after:
            problems.append(f"{role} removeu entrada do journal: {rel}")
        elif after[rel] != digest:
            problems.append(f"{role} alterou entrada existente do journal: {rel}")
    claimed: set[str] = set()
    unclaimed: list[str] = []
    for rel in sorted(set(after) - set(before)):
        if rel in _REBUILT or rel.startswith(f"{JOURNAL}/events/"):
            continue
        parts = rel.split("/")
        known = len(parts) == 3 and parts[1] in _JOURNAL_ROLES and _ENTRY_NAME.match(parts[2]) is not None
        if not known:
            problems.append(f"{role} criou arquivo desconhecido no journal: {rel}")
        elif parts[2].startswith("AGENT_RESULT_"):
            issue, artifacts = _entry_problem(root, rel, role, task_id)
            if issue:
                problems.append(issue)
            claimed |= artifacts
        else:
            unclaimed.append(rel)
    for rel in unclaimed:
        if rel not in claimed:
            problems.append(f"{role} criou prompt-log/resume órfão (nenhum registro válido novo o referencia): {rel}")
    for rel in sorted(claimed):
        if rel not in after or rel in before:
            problems.append(f"{role} registro novo aponta para artefato inexistente ou preexistente: {rel}")
    return problems


_JOURNAL_ROLES = ("coordenador", "orquestrador", "code", "reviewer", "qa", "gate")


Snapshotter = Callable[[Path], Snapshot]
