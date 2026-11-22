"""Provider adapters (argv/stdout shaping) and strict AGENT_RESULT extraction/validation."""

from __future__ import annotations

import json
import re
from typing import Any

import agent_handoff as handoff

from .config import AgentConfig
from .states import JUDGES

MAX_ARG_PROMPT = 24_000  # conservative Windows command-line budget for prompt_via=arg


class AdapterError(RuntimeError):
    pass


class ProviderAdapter:
    """Generic adapter: placeholder substitution, no provider-specific flags assumed.

    Flags live in the config (verified per CLI version by a human), never in this code.
    """

    name = "generic"

    def build_argv(self, agent: AgentConfig, executable: str, *, task_id: str, cwd: str, prompt: str, prompt_file: str) -> list[str]:
        values = {"model": agent.model, "role": agent.role, "task_id": task_id, "cwd": cwd, "prompt": prompt, "prompt_file": prompt_file}
        if agent.prompt_via == "arg" and len(prompt) > MAX_ARG_PROMPT:
            raise AdapterError("prompt excede o limite seguro de linha de comando; use prompt_via=stdin")
        argv = [executable]
        for arg in agent.args:
            argv.append(re.sub(r"\{([a-z_]+)\}", lambda m: values[m.group(1)], arg))
        return argv

    def extract_text(self, stdout: str) -> str:
        return stdout


class ClaudeAdapter(ProviderAdapter):
    name = "claude"

    def extract_text(self, stdout: str) -> str:
        """`--output-format json` wraps the final message in a `result` field; plain text passes through."""
        try:
            data = handoff.parse_json_strict(stdout)
        except ValueError:
            return stdout
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            return data["result"]
        return stdout


def adapter_for(provider: str) -> ProviderAdapter:
    return ClaudeAdapter() if provider == "claude" else ProviderAdapter()


def _reject(name: str) -> Any:
    raise ValueError(f"constante não finita: {name}")


def extract_results(text: str) -> list[dict[str, Any]]:
    """Every top-level JSON object in the text that declares protocol AGENT_RESULT."""
    decoder = json.JSONDecoder(parse_constant=_reject)
    found, index = [], 0
    while True:
        index = text.find("{", index)
        if index < 0:
            return found
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            index += 1
            continue
        if isinstance(value, dict) and value.get("protocol") == "AGENT_RESULT":
            found.append(value)
        index = end


def criterion_matches(evidence_criterion: str, wanted: str) -> bool:
    """Evidence names a criterion exactly or as 'A5 detail' / 'A5: detail'."""
    text = evidence_criterion.strip()
    return text == wanted or text.startswith(wanted + " ") or text.startswith(wanted + ":")


def validate_contract(role: str, task_id: str, results: list[dict[str, Any]], required_criteria: tuple[str, ...] = ()) -> tuple[dict[str, Any] | None, list[str]]:
    """Exactly one result, canonical schema + the shared strict semantics, right role/task, no self-approval.

    The semantic rules live in `agent_handoff.semantic_errors` (single source, also behind
    `validate --strict`); this function only adds extraction ambiguity and `required_criteria`.
    """
    if not results:
        return None, ["contract_missing: nenhum AGENT_RESULT encontrado na saída"]
    if len(results) > 1:
        return None, [f"contract_ambiguous: {len(results)} objetos AGENT_RESULT na saída; exige exatamente um"]
    result = results[0]
    errors = [f"schema:{e['field']}:{e['code']}" for e in handoff.validate(result)]
    if errors:
        return None, errors
    errors = [f"{e['field']}: {e['message']}" for e in handoff.semantic_errors(result, role, task_id)]
    needs_evidence = result["status"] == "implemented" or (role in JUDGES and result.get("verdict") == "pass")
    if not errors and needs_evidence:
        passed = {e["criterion"].strip() for e in result["evidence"] if e.get("semantic_verdict") == "pass"}
        missing = [c for c in required_criteria if not any(criterion_matches(p, c) for p in passed)]
        if missing:
            errors.append(f"evidence: critérios exigidos sem evidência pass: {missing}")
    return (None, errors) if errors else (result, [])
