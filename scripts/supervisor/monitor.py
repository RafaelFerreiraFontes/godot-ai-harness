"""Read-only monitoring and error diagnosis of supervisor runs (never writes, never spawns)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .store import RunStore, StoreError, list_runs

HINTS = {
    "executable_missing": "Instale/ajuste o PATH ou o campo executable do papel; não há fallback de provider.",
    "contract_invalid": "A saída não trouxe exatamente um AGENT_RESULT válido; veja stdout.log do passo e o campo reason.",
    "ownership_violation": "Um papel alterou arquivos fora do seu ownership ou o HEAD mudou; inspecione git status/diff antes de qualquer retomada.",
    "drift": "A árvore ou o HEAD mudou desde o último snapshot; reconcilie manualmente e abra nova execução.",
    "persistence_uncertain": "O journal não pôde ser relido de forma consistente; verifique .chat-decisions/ manualmente.",
    "process_possibly_alive": "Um PID da tentativa anterior ainda existe; confirme o processo antes de prosseguir.",
    "isolation_unavailable": "O isolamento de árvore de processos não pôde ser garantido; a execução foi recusada.",
    "process_unkillable": "O filho pode continuar vivo (kill/wait falhou); use o PID registrado na tentativa, encerre manualmente e abra nova execução.",
    "timeout": "Timeout esgotou as tentativas; revise timeout_seconds ou o tamanho da tarefa.",
    "process_failed": "O processo saiu com código diferente de zero; veja stderr.log do passo.",
    "iteration_limit": "Reviewer/QA/Gate falharam além do limite; decisão humana necessária.",
    "awaiting_human": "Rota concluída. human_approval continua pending; a aprovação é exclusivamente humana.",
}


def summarize(run: dict[str, Any], store: RunStore | None = None) -> dict[str, Any]:
    steps = []
    for step in run["steps"]:
        steps.append({"index": step["index"], "role": step["role"], "iteration": step["iteration"], "result": step.get("result_path"),
                      "attempts": [{"n": a["n"], "pid": a.get("pid"), "exit_code": a.get("exit_code"), "classification": a.get("classification"), "dir": a.get("dir")} for a in step["attempts"]]})
    reason = run.get("reason") or {}
    out = {"task_id": run["task_id"], "run_id": run["run_id"], "state": run["state"], "mode": run.get("mode"), "current_step": run["current"], "reason": reason, "hint": HINTS.get(reason.get("code", "")), "steps": steps, "updated_at": run.get("updated_at")}
    if store is not None:
        out["events_chain_ok"] = store.verify_events()  # never raises
        try:
            out["events"] = len(store.read_events())
        except (OSError, ValueError, KeyError, TypeError):
            out["events"] = None  # unreadable: events_chain_ok is already False
    return out


def status(root: Path, task_id: str | None = None, run_id: str | None = None) -> dict[str, Any]:
    if task_id and run_id:
        store = RunStore(root, task_id, run_id)
        return summarize(store.load_state(), store)
    runs = []
    for task, run in list_runs(root, task_id):
        try:
            state = RunStore(root, task, run).load_state()
            runs.append({"task_id": task, "run_id": run, "state": state["state"], "reason": (state.get("reason") or {}).get("code")})
        except StoreError as exc:
            runs.append({"task_id": task, "run_id": run, "state": "UNREADABLE", "reason": str(exc)})
    return {"runs": runs}


def verify(root: Path, task_id: str, run_id: str) -> dict[str, Any]:
    """Read-only audit of one run: event chain, record hashes, every attempt's files, prompt hashes and the shared index.

    Nothing is written or repaired.  Records written before `prompt_log_body_sha256` existed are
    reported as warnings (their legacy hash cannot be reconstructed), never as failures.  Anything
    unreadable or malformed becomes a problem in the report, never a traceback.
    """
    import hashlib

    import agent_handoff as handoff
    from .workspace import audit_record, normalize_path

    def sha(value: str | bytes) -> str:
        return hashlib.sha256(value if isinstance(value, bytes) else value.encode("utf-8")).hexdigest()

    problems: list[str] = []
    warnings: list[str] = []
    store = RunStore(root, task_id, run_id)
    try:
        run = store.load_state()
    except StoreError as exc:
        return {"ok": False, "problems": [str(exc)], "warnings": [], "records": 0}
    if not store.verify_events():
        problems.append("cadeia de eventos inconsistente ou ilegível")
    records = 0
    last_result = None
    run_prefix = f".chat-decisions/runs/{task_id}/{run_id}/"
    try:
        steps = list(run["steps"])
    except (KeyError, TypeError):
        return {"ok": False, "problems": problems + ["state.json sem a lista de passos"], "warnings": warnings, "records": 0}
    for step in steps:
        try:
            tag = f"passo {step['index']} ({step['role']})"
            # Every attempt: prompt.md must be the prompt that was sent, stdout/stderr must match the registered hashes.
            if step.get("prompt") is not None and step.get("prompt_sha256") != sha(step["prompt"]):
                problems.append(f"{tag}: prompt_sha256 do estado não confere com o prompt preparado")
            for attempt in step.get("attempts", []):
                folder = attempt.get("dir")
                if not isinstance(folder, str) or normalize_path(folder) != folder or not folder.startswith(run_prefix):
                    problems.append(f"{tag}: tentativa {attempt.get('n')} fora do diretório do run: {folder!r}")
                    continue
                checks = [("prompt.md", step.get("prompt_sha256"))]
                if attempt.get("completed") and attempt.get("stdout_sha256") is not None:
                    checks += [("stdout.log", attempt.get("stdout_sha256")), ("stderr.log", attempt.get("stderr_sha256"))]
                for name, expected in checks:
                    try:
                        actual = sha((root / folder / name).read_bytes())
                    except OSError:
                        problems.append(f"{tag}: tentativa {attempt.get('n')}: {name} ausente ou ilegível")
                        continue
                    if actual != expected:
                        problems.append(f"{tag}: tentativa {attempt.get('n')}: {name} não confere com o hash registrado")
            rel = step.get("result_path")
            if not rel:
                continue
            records += 1
            last_result = rel
            if normalize_path(rel) != rel or not rel.startswith(".chat-decisions/"):
                problems.append(f"{tag}: result_path fora do journal: {rel!r}")
                continue
            data, found, notes = audit_record(root, rel)
            problems += [f"{tag}: {item}" for item in found]
            warnings += [f"{tag}: {item}" for item in notes]
            if data is None:
                continue
            body = {k: v for k, v in data.items() if k != "metadata"}
            supervisor_meta = data["metadata"].get("supervisor", {})
            if handoff.semantic_errors(body, step["role"], task_id) and supervisor_meta:
                problems.append(f"{tag}: AGENT_RESULT reprovado pelas regras semânticas")
            if supervisor_meta.get("prompt_sha256") and step.get("prompt_sha256") != supervisor_meta["prompt_sha256"]:
                problems.append(f"{tag}: hash do prompt no registro difere do estado da execução")
            log = handoff.decode_text((root / data["metadata"]["artifacts"]["prompt_log"]).read_bytes()) if not found else ""
            if log and supervisor_meta.get("prompt_sha256") and f"sha256 {supervisor_meta['prompt_sha256']}" not in log:
                problems.append(f"{tag}: prompt-log não cita o hash do prompt enviado")
            if data.get("task_id") != task_id or data.get("role") != step["role"]:
                problems.append(f"{tag}: registro pertence a outra tarefa ou papel ({data.get('task_id')}/{data.get('role')})")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            problems.append(f"passo ilegível ou incompleto ({exc.__class__.__name__}: {exc})")
    try:
        latest = handoff.Journal(root).latest(task_id, locked=False)
        row = latest["result"]
        if last_result and run["state"] == "AWAITING_HUMAN" and row != last_result:
            problems.append("índice não aponta para o último registro da execução")
        if normalize_path(row) != row or not (root / row).is_file():
            problems.append("índice aponta para arquivo inexistente ou fora do journal")
        else:
            indexed = handoff.load_json(root / row)
            for field in ("role", "status", "verdict", "next_agent"):
                if latest.get(field) != indexed.get(field):
                    problems.append(f"índice diverge do registro apontado em '{field}': {latest.get(field)!r} != {indexed.get(field)!r}")
            if latest.get("recorded_at_utc") != indexed.get("metadata", {}).get("recorded_at_utc"):
                problems.append("índice diverge do registro apontado em 'recorded_at_utc'")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if records:
            problems.append(f"índice ilegível ou sem a tarefa: {exc}")
    return {"ok": not problems, "problems": problems, "warnings": warnings, "records": records}
