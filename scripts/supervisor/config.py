"""Supervisor configuration: per-role provider, CLI, model, limits and safety policy.

Everything that varies (executable, argv, model, timeouts) comes from TOML or a dict.
The only hardcoded data is the *policy* from docs/harness/model-policy.md, used to
reject a role routed to the wrong provider or model family; there is no fallback.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Callable

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - the supervisor needs Python >= 3.11
    tomllib = None  # type: ignore[assignment]

ROLES = ("coordenador", "orquestrador", "code", "reviewer", "qa", "gate")
ROLE_PROVIDER = {"coordenador": "claude", "code": "claude", "orquestrador": "codex", "reviewer": "codex", "qa": "antigravity", "gate": "antigravity"}
PROVIDER_FAMILY = {"claude": "claude-", "codex": "gpt-", "antigravity": "gemini-"}
# (principal, manual alternates). An alternate needs an explicit justification in the config.
ROLE_MODELS = {
    "coordenador": ("claude-opus-5-5", ("claude-sonnet-5-5",)),
    "code": ("claude-sonnet-5-5", ("claude-opus-5-5",)),
    "orquestrador": ("gpt-6.1-terra", ("gpt-6.1-sol",)),
    "reviewer": ("gpt-6.1-sol", ("gpt-6-astra",)),
    "qa": ("gemini-3.8-flash", ("gemini-4-hydrogen",)),
    "gate": ("gemini-4-hydrogen", ("gemini-4-carbon",)),
}
PLACEHOLDERS = {"model", "role", "task_id", "cwd", "prompt", "prompt_file"}
PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_]+)\}")
BYPASS_RE = re.compile(r"(?i)(dangerous|bypass|skip[-_]?permissions|danger-full-access|yolo|auto[-_]?approve|full-auto|approval_policy\W*never|sandbox_mode\W*danger)")
BYPASS_VALUES = {"bypasspermissions", "auto", "dontask"}
PROVIDER_EXE = {"claude": {"claude"}, "codex": {"codex"}, "antigravity": {"agy"}}
MODEL_FLAGS = {"claude": {"--model"}, "codex": {"-m", "--model"}, "antigravity": {"--model"}}
# Only Code writes project files; QA may only declare cache globs; every other role is read-only.
CACHE_TOKENS = ("__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".cache")
SHELLS = {"cmd", "powershell", "pwsh", "bash", "sh", "zsh", "wsl", "cscript", "wscript"}
SECRET_ENV = re.compile(r"(?i)(key|token|secret|password|credential|auth)")
DEFAULT_ENV = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "TEMP", "TMP", "USERNAME", "HOMEDRIVE", "HOMEPATH", "LANG")


class ConfigError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class AgentConfig:
    role: str
    provider: str
    executable: str
    model: str
    args: tuple[str, ...]
    prompt_via: str = "stdin"
    timeout_seconds: float = 1800.0
    max_output_bytes: int = 2_000_000
    env_allow: tuple[str, ...] = DEFAULT_ENV
    alternate_justification: str = ""
    ownership: tuple[str, ...] = ()
    required_criteria: tuple[str, ...] = ()
    cli_version: str = ""  # version the flag list was validated for; the installed executable must report exactly this (checked before the prompt)


@dataclass(frozen=True)
class Limits:
    max_iterations: int = 2
    max_attempts: int = 2
    retry_on: tuple[str, ...] = ("timeout", "process_failed")


@dataclass(frozen=True)
class SupervisorConfig:
    agents: dict[str, AgentConfig]
    limits: Limits = field(default_factory=Limits)
    test_mode: bool = False
    digest: str = ""


def _is_alternate(role: str, model: str) -> bool:
    principal, alternates = ROLE_MODELS[role]
    return not _matches(model, principal) and any(_matches(model, alt) for alt in alternates)


def _matches(model: str, base: str) -> bool:
    return model == base or model.startswith(base + "-")  # agy IDs carry an effort suffix


def _agent_errors(role: str, raw: dict[str, Any], test_mode: bool) -> list[str]:
    errs: list[str] = []
    tag = f"agents.{role}"
    provider, model = raw.get("provider"), raw.get("model")
    fake = test_mode and provider == "fake"
    if not fake and provider != ROLE_PROVIDER[role]:
        errs.append(f"{tag}: provider deve ser {ROLE_PROVIDER[role]!r} (política de modelos), recebeu {provider!r}")
    if provider == "fake" and not test_mode:
        errs.append(f"{tag}: provider 'fake' só é aceito em modo de teste")
    if not isinstance(model, str) or not model.strip():
        errs.append(f"{tag}: model ausente")
    elif not fake:
        family = PROVIDER_FAMILY.get(str(provider), "")
        if family and not model.startswith(family):
            errs.append(f"{tag}: modelo {model!r} não pertence à família do provider {provider} ({family}*)")
        principal, alternates = ROLE_MODELS[role]
        if not any(_matches(model, base) for base in (principal, *alternates)):
            errs.append(f"{tag}: modelo {model!r} fora da matriz do papel (principal {principal})")
        elif _is_alternate(role, model) and not str(raw.get("alternate_justification", "")).strip():
            errs.append(f"{tag}: modelo alternativo exige alternate_justification explícita")
    executable = raw.get("executable")
    if not isinstance(executable, str) or not executable.strip():
        errs.append(f"{tag}: executable ausente")
    else:
        stem = PurePath(executable).stem.lower()
        if stem in SHELLS or re.search(r"[&|;<>`$\"\n]", executable):
            errs.append(f"{tag}: executable não pode ser shell nem conter metacaracteres")
        if executable.lower().endswith((".cmd", ".bat")):
            errs.append(f"{tag}: shims .cmd/.bat não são aceitos (exigiriam shell)")
    args = raw.get("args", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return errs + [f"{tag}: args deve ser lista de strings"]
    if raw.get("prompt_via", "stdin") not in ("stdin", "arg"):
        errs.append(f"{tag}: prompt_via deve ser stdin ou arg")
    joined = " ".join(args)
    if raw.get("prompt_via", "stdin") == "arg" and "{prompt}" not in joined:
        errs.append(f"{tag}: prompt_via=arg exige o placeholder {{prompt}} em args")
    if raw.get("prompt_via", "stdin") == "stdin" and "{prompt}" in joined:
        errs.append(f"{tag}: {{prompt}} só vale com prompt_via=arg")
    for index, arg in enumerate(args):
        if BYPASS_RE.search(arg):
            errs.append(f"{tag}: argumento de bypass/perigoso recusado: {arg!r}")
        for name in PLACEHOLDER_RE.findall(arg):
            if name not in PLACEHOLDERS:
                errs.append(f"{tag}: placeholder desconhecido {{{name}}}")
        if arg in ("--permission-mode", "--mode") and index + 1 < len(args) and args[index + 1].lower() in BYPASS_VALUES:
            errs.append(f"{tag}: modo de permissão que dispensa aprovação recusado: {args[index + 1]!r}")
        if arg.lower().startswith(("--permission-mode=", "--mode=")) and arg.split("=", 1)[1].lower() in BYPASS_VALUES:
            errs.append(f"{tag}: modo de permissão que dispensa aprovação recusado: {arg!r}")
    if test_mode and provider != "fake":
        errs.append(f"{tag}: modo de teste exige provider fake (nunca um provedor real)")
    version = raw.get("cli_version", RECORDED_CLI_VERSION.get(str(provider)))
    lists = FLAG_LISTS.get((str(provider), str(version)))
    if provider in RECORDED_CLI_VERSION and provider != "agy" and not fake and lists is None:
        known = sorted(v for (name, v) in FLAG_LISTS if name == provider)
        errs.append(f"{tag}: cli_version {version!r} sem lista de flags anotada para {provider} (versões anotadas: {known}); registre a ajuda desta versão com `py -3 scripts/cli_help.py capture {provider}` e acrescente a lista por mudança revisada (testada por tests.test_cli_help), nunca derivada da ajuda")
    if provider == "codex" and lists is not None:
        errs.extend(_codex_sandbox_errors(tag, args))
        errs.extend(_flag_errors(tag, args, lists["valued"], lists["bare"], ("-s", "-m", "-C", "-c", "-o")))
        errs.extend(_codex_path_errors(tag, args))
    elif provider == "codex":
        errs.extend(_codex_sandbox_errors(tag, args))
    if provider == "claude" and lists is not None:
        errs.extend(_claude_permission_errors(tag, role, args, lists, version))
        errs.extend(_claude_agent_errors(tag, role, args))
    errs.extend(_duplicate_mode_errors(tag, args))
    if not fake and provider in PROVIDER_EXE and isinstance(executable, str) and executable.strip():
        stem = PurePath(executable).stem.lower()
        if stem not in PROVIDER_EXE[provider]:
            errs.append(f"{tag}: executable {executable!r} não pertence ao provider {provider} (esperado {sorted(PROVIDER_EXE[provider])})")
        errs.extend(_model_binding_errors(tag, provider, str(model), args))
    timeout = raw.get("timeout_seconds", 1800)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 86400:
        errs.append(f"{tag}: timeout_seconds deve estar em (0, 86400]")
    limit = raw.get("max_output_bytes", 2_000_000)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1024 <= limit <= 50_000_000:
        errs.append(f"{tag}: max_output_bytes deve estar em [1024, 50000000]")
    env = raw.get("env_allow", list(DEFAULT_ENV))
    if not isinstance(env, list) or not all(isinstance(e, str) and e for e in env):
        errs.append(f"{tag}: env_allow deve ser lista de nomes")
    else:
        for name in env:
            if SECRET_ENV.search(name):
                errs.append(f"{tag}: variável sensível {name!r} não pode ser repassada")
    own = raw.get("ownership", [])
    if not isinstance(own, list) or not all(isinstance(o, str) and o and not o.startswith(("/", "..")) and ".." not in o.split("/") for o in own):
        errs.append(f"{tag}: ownership deve ser lista de globs relativos sem '..'")
    elif role == "code" and not own:
        errs.append(f"{tag}: Code exige ownership explícito (globs dos arquivos exclusivos)")
    elif role == "code" and any(not o.strip("*/") for o in own):
        errs.append(f"{tag}: ownership de Code não pode ser um curinga irrestrito")
    elif role == "qa" and not all(any(token in o for token in CACHE_TOKENS) for o in own):
        errs.append(f"{tag}: QA só pode declarar globs de cache ({', '.join(CACHE_TOKENS)})")
    elif role not in ("code", "qa") and own:
        errs.append(f"{tag}: papel somente leitura não pode ter ownership de escrita")
    criteria = raw.get("required_criteria", [])
    if not isinstance(criteria, list) or not all(isinstance(c, str) and c.strip() for c in criteria):
        errs.append(f"{tag}: required_criteria deve ser lista de strings")
    return errs


def _model_binding_errors(tag: str, provider: str, model: str, args: list[str]) -> list[str]:
    """The model the CLI really receives must be the validated one: one flag, `{model}` or the same literal."""
    flags = MODEL_FLAGS[provider]
    values: list[str] = []
    errs: list[str] = []
    for index, arg in enumerate(args):
        if arg in flags:
            if index + 1 >= len(args):
                errs.append(f"{tag}: {arg} sem valor")
            else:
                values.append(args[index + 1])
        elif any(arg.startswith(flag + "=") for flag in flags if flag.startswith("--")):
            values.append(arg.split("=", 1)[1])
        elif re.search(r"(?i)\bmodel\s*=", arg):
            errs.append(f"{tag}: seleção de modelo por override ({arg!r}) é recusada; use {sorted(flags)[0]} {{model}}")
    if len(values) != 1:
        errs.append(f"{tag}: args deve selecionar o modelo exatamente uma vez ({'/'.join(sorted(flags))} {{model}}); encontradas {len(values)}")
    elif values[0] not in ("{model}", model):
        errs.append(f"{tag}: modelo nos args ({values[0]!r}) difere do modelo validado ({model!r})")
    return errs


CODEX_CONFIG_ALLOWED = {"model_reasoning_effort"}  # any other -c/--config key could widen the sandbox, tools or network
MODE_FLAGS = ("--permission-mode", "--mode")


def _codex_options(args: list[str]) -> list[tuple[str, str | None]]:
    """(flag, value) for the options this validator cares about, whatever their syntax:
    `-s v`, `-sv`, `-s=v`, `--sandbox v`, `--sandbox=v` (same for -c/--config, --add-dir, --profile/-p)."""
    wanted_long = {"--sandbox", "--config", "--add-dir", "--profile"}
    wanted_short = {"-s": "--sandbox", "-c": "--config", "-p": "--profile"}
    found: list[tuple[str, str | None]] = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        name, value = None, None
        if arg in wanted_long or arg in wanted_short:
            name = wanted_short.get(arg, arg)
            value = args[index] if index < len(args) else None
            index += 1
        elif arg.startswith("--") and "=" in arg and arg.split("=", 1)[0] in wanted_long:
            name, value = arg.split("=", 1)
        elif arg.startswith(tuple(wanted_short)) and not arg.startswith("--") and len(arg) > 2:
            name, value = wanted_short[arg[:2]], arg[2:].removeprefix("=")
        elif re.match(r"--[a-z-]*sandbox[a-z-]*", arg) and arg.split("=", 1)[0] != "--sandbox":
            name, value = arg.split("=", 1)[0], arg.split("=", 1)[1] if "=" in arg else None  # e.g. --sandbox-mode: unknown, refused below
        if name is not None:
            found.append((name, value))
    return found


def _codex_sandbox_errors(tag: str, args: list[str]) -> list[str]:
    """Codex must run with exactly one sandbox selection, `read-only`, and nothing that widens it."""
    errs: list[str] = []
    selections = [value for name, value in _codex_options(args) if name == "--sandbox"]
    if not selections:
        errs.append(f"{tag}: Codex só roda com sandbox read-only explícito (-s read-only)")
    elif len(selections) > 1:
        errs.append(f"{tag}: sandbox do Codex selecionado {len(selections)} vezes ({selections}); exige exatamente uma seleção 'read-only'")
    elif selections[0] != "read-only":
        errs.append(f"{tag}: sandbox do Codex deve ser exatamente 'read-only', recebeu {selections[0]!r}")
    for name, value in _codex_options(args):
        if name == "--config":
            key = (value or "").split("=", 1)[0].strip().strip("\"'").lower()
            if key not in CODEX_CONFIG_ALLOWED and not re.match(r"^model\s*$", key):
                errs.append(f"{tag}: override -c/--config de {key or '<vazio>'!r} recusado (pode ampliar sandbox, aprovação, rede ou ferramentas)")
        elif name in ("--add-dir", "--profile"):
            errs.append(f"{tag}: {name} recusado (amplia a área gravável ou troca o perfil de permissões)")
        elif name not in ("--sandbox",):
            errs.append(f"{tag}: opção de sandbox desconhecida recusada: {name}")
    return errs


CODEX_VALUED = {"-m", "--model", "-s", "--sandbox", "-C", "--cd", "-o", "--output-last-message", "--color", "-c", "--config"}
CODEX_BARE = {"--skip-git-repo-check", "--json", "--ephemeral"}
CLAUDE_VALUED = {"--model", "--agent", "--output-format", "--permission-mode"}  # --max-turns left the list: absent from the recorded claude 2.1.326 --help
CLAUDE_TOOL_FLAGS = {"--allowedTools", "--allowed-tools", "--tools"}  # only the role that writes may widen the toolset
CLAUDE_BARE = {"-p", "--print", "--verbose"}
# Flag lists are annotated per CLI version. The primary source is the `--help` captured by `scripts/cli_help.py` in
# docs/harness/cli-help/<cli>/<version>-<command>.json (claude 2.1.326 main; codex 0.169.0 exec; agy 1.5.10 main), and
# tests/test_cli_help.py requires every flag listed here to appear in that recorded help. agy has no verified list at all:
# it can load and plan, never execute. A new CLI version is refused until its `--help` is recorded (`cli_help.py capture`)
# and a list is added here by a reviewed change, never derived automatically from the help (fail-closed).
RECORDED_CLI_VERSION = {"claude": "2.1.326", "codex": "0.169.0", "agy": "1.5.10"}
# `--permission-mode` per CLI version and role: the policy for the role intersected with the choices recorded in that version's
# `--help` (tests/test_cli_help.py checks every value below against the recorded choices). 2.1.326 does not list `default`
# and it is NOT assumed equal to `manual`; `manual` has no verified behaviour here, so it is not allowed either. auto,
# bypassPermissions and dontAsk are refused everywhere (BYPASS_VALUES). "*" covers the roles that are not named.
CLAUDE_PERMISSION_MODES: dict[tuple[str, str], dict[str, tuple[str, ...]]] = {
    ("claude", "2.1.326"): {"code": ("acceptEdits", "plan"), "*": ("plan",)},
}


FLAG_LISTS: dict[tuple[str, str], dict[str, set[str]]] = {
    ("claude", "2.1.326"): {"valued": CLAUDE_VALUED, "tools": CLAUDE_TOOL_FLAGS, "bare": CLAUDE_BARE},
    ("codex", "0.169.0"): {"valued": CODEX_VALUED, "bare": CODEX_BARE},
}


def _flag_errors(tag: str, args: list[str], valued: set[str], bare: set[str], attached: tuple[str, ...] = ()) -> list[str]:
    """Allowlist: every option must be known; a permission flag nobody has verified is refused (fail-closed)."""
    errs: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if not arg.startswith("-") or arg == "-":
            continue
        name = arg.split("=", 1)[0]
        if name in valued:
            index += 0 if "=" in arg else 1
        elif name in bare:
            continue
        elif not arg.startswith("--") and arg[:2] in attached and len(arg) > 2:
            continue
        else:
            errs.append(f"{tag}: opção desconhecida recusada (permissão não verificada): {arg!r}")
    return errs


def _claude_permission_errors(tag: str, role: str, args: list[str], lists: dict[str, set[str]] | None = None, version: str | None = None) -> list[str]:
    version = version or RECORDED_CLI_VERSION["claude"]
    lists = lists or FLAG_LISTS[("claude", version)]
    valued = lists["valued"] | (lists["tools"] if role == "code" else set())
    errs = _flag_errors(tag, args, valued, lists["bare"])
    by_role = CLAUDE_PERMISSION_MODES.get(("claude", version), {})
    modes = by_role.get(role, by_role.get("*", ()))
    for index, arg in enumerate(args):
        value = None
        if arg == "--permission-mode" and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith("--permission-mode="):
            value = arg.split("=", 1)[1]
        if value is not None and value not in modes:
            errs.append(f"{tag}: --permission-mode {value!r} não é permitido para {role} (permitidos: {', '.join(modes)})")
    return errs


def _option_values(args: list[str], short: str | None, long: str) -> list[str | None]:
    """Every value given to one option, whatever the syntax (`-C v`, `-Cv`, `--cd v`, `--cd=v`); None when the value is missing."""
    found: list[str | None] = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == long or (short and arg == short):
            found.append(args[index] if index < len(args) else None)
            index += 1
        elif arg.startswith(long + "="):
            found.append(arg.split("=", 1)[1])
        elif short and arg.startswith(short) and not arg.startswith("--") and len(arg) > 2:
            found.append(arg[2:].removeprefix("="))
    return found


def _inside_worktree(value: str | None) -> bool:
    """Only the worktree itself (`.` or `{cwd}`) or a safe relative path below it; never absolute, `..`, drive, ADS or 8.3 aliases."""
    from .workspace import normalize_path

    if not value:
        return False
    if value == "{cwd}":
        return True
    if value.startswith("{cwd}/"):  # exactly `{cwd}` or `{cwd}/...`; `{cwd}-sibling` is a different directory
        value = value[len("{cwd}/"):]
    if "{" in value or "}" in value:
        return False
    return value == "." or normalize_path(value) == value


def argv_path_problems(argv: list[str], root: Path) -> list[str]:
    """After placeholder expansion: every codex -C/-o path must resolve inside the worktree (checked before the spawn)."""
    base = root.resolve()
    problems = []
    for short, long in (("-C", "--cd"), ("-o", "--output-last-message")):
        for value in _option_values(argv, short, long):
            if value is None or value == "-":
                continue
            target = Path(value)
            resolved = (target if target.is_absolute() else base / target).resolve()
            if resolved != base and base not in resolved.parents:
                problems.append(f"{long} expandido para {value!r}, fora do worktree {base}")
    return problems


def _codex_path_errors(tag: str, args: list[str]) -> list[str]:
    """`-C/--cd` and `-o/--output-last-message` must stay inside the worktree and be given at most once."""
    errs: list[str] = []
    for label, short, long in (("diretório de trabalho", "-C", "--cd"), ("arquivo de saída", "-o", "--output-last-message")):
        values = _option_values(args, short, long)
        if len(values) > 1:
            errs.append(f"{tag}: {long} repetido {len(values)} vezes; o {label} deve ser dado uma única vez")
        for value in values:
            if not _inside_worktree(value):
                errs.append(f"{tag}: {long} {value!r} fora do worktree (use {{cwd}}, '.' ou caminho relativo seguro); {label} não pode escapar")
    return errs


def _claude_agent_errors(tag: str, role: str, args: list[str]) -> list[str]:
    """The Claude agent definition selected must be the role's own (tools/permissions come from it)."""
    values = _option_values(args, None, "--agent")
    if not values:
        return []
    errs = []
    if len(values) > 1:
        errs.append(f"{tag}: --agent repetido {len(values)} vezes")
    errs.extend(f"{tag}: --agent {value!r} difere do papel {role!r}; o agente do Claude deve ser o do próprio papel" for value in values if value != role)
    return errs


def _duplicate_mode_errors(tag: str, args: list[str]) -> list[str]:
    errs: list[str] = []
    for flag in MODE_FLAGS:
        count = sum(1 for arg in args if arg == flag or arg.startswith(flag + "="))
        if count > 1:
            errs.append(f"{tag}: {flag} repetido {count} vezes; o modo de permissão deve ser selecionado uma única vez")
    return errs


def parse_config(raw: dict[str, Any], *, test_mode: bool = False) -> SupervisorConfig:
    errs: list[str] = []
    run = raw.get("run", {})
    if not isinstance(run, dict):
        raise ConfigError(["[run] deve ser tabela"])
    limits = Limits(
        max_iterations=run.get("max_iterations", 2),
        max_attempts=run.get("max_attempts", 2),
        retry_on=tuple(run.get("retry_on", ("timeout", "process_failed"))),
    )
    for name in ("max_iterations", "max_attempts"):
        value = getattr(limits, name)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10 or (name == "max_attempts" and value < 1):
            errs.append(f"run.{name} fora do intervalo permitido (max_iterations 0..10, max_attempts 1..10)")
    if not set(limits.retry_on) <= {"timeout", "process_failed"}:
        errs.append("run.retry_on aceita apenas timeout e process_failed")
    agents_raw = raw.get("agents", {})
    if not isinstance(agents_raw, dict) or not agents_raw:
        raise ConfigError(errs + ["[agents.*] ausente"])
    agents: dict[str, AgentConfig] = {}
    for role, item in agents_raw.items():
        if role not in ROLES:
            errs.append(f"agents.{role}: papel desconhecido")
            continue
        if not isinstance(item, dict):
            errs.append(f"agents.{role}: deve ser tabela")
            continue
        found = _agent_errors(role, item, test_mode)
        errs.extend(found)
        if not found:
            agents[role] = AgentConfig(
                role=role, provider=item["provider"], executable=item["executable"], model=item["model"], args=tuple(item.get("args", [])),
                prompt_via=item.get("prompt_via", "stdin"), timeout_seconds=float(item.get("timeout_seconds", 1800)),
                max_output_bytes=int(item.get("max_output_bytes", 2_000_000)), env_allow=tuple(item.get("env_allow", DEFAULT_ENV)),
                alternate_justification=str(item.get("alternate_justification", "")), ownership=tuple(item.get("ownership", [])),
                required_criteria=tuple(item.get("required_criteria", [])),
                cli_version=str(item.get("cli_version", RECORDED_CLI_VERSION.get(str(item["provider"]), ""))) if item["provider"] in ("claude", "codex") else "",
            )
    if errs:
        raise ConfigError(errs)
    digest = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
    return SupervisorConfig(agents=agents, limits=limits, test_mode=test_mode, digest=digest)


def load_config(path: Path, *, test_mode: bool = False) -> SupervisorConfig:
    if tomllib is None:
        raise ConfigError(["Python >= 3.11 é necessário para ler TOML"])
    try:
        raw = tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError([f"configuração ilegível ({path.name}): {exc}"]) from exc
    return parse_config(raw, test_mode=test_mode)


def resolve_executable(agent: AgentConfig, which: Callable[[str], str | None] = shutil.which) -> str | None:
    """PATH discovery only; never starts the program."""
    found = which(agent.executable)
    if found and found.lower().endswith((".cmd", ".bat")):
        return None
    return found
