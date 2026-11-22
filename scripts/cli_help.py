#!/usr/bin/env python3
"""Registro e consulta do `--version`/`--help` das CLIs de provider (claude, codex, agy). Stdlib apenas.

Serve a quem decide flags (supervisor 02C, agentes no terminal): a ajuda de cada versão fica registrada em
`docs/harness/cli-help/<cli>/<versão>-<comando>.json`, junto com o texto bruto e uma extração heurística das flags.

Limites deliberados (decisão E3):
- `capture` roda **somente** `<cli> --version` e `<cli> [subcomando] --help`: sem shell, sem prompt, sem inferência, com
  ambiente mínimo (sem chaves/tokens), stdin fechado e timeout. Nada mais das CLIs é usado.
- O executável é resolvido por `shutil.which`, deve se chamar exatamente como a CLI (claude/codex/agy) e nunca ser `.cmd`/`.bat`/`.ps1`.
- A saída é saneada (ANSI/controle removidos), redigida (segredos) e o perfil do usuário vira `<HOME>`.
- `capture` só grava em `docs/harness/cli-help/<cli>/`. Registrar uma versão **não** a torna executável: a lista de flags
  dela (`FLAG_LISTS` em `scripts/supervisor/config.py`) é acrescentada por mudança revisada, nunca derivada da ajuda.
- `raw` é sempre preservado: a extração de `flags` é heurística.
- `raw_sha256` é o SHA-256 do texto saneado em UTF-8 (`"\n".join(raw)`, sem quebra de linha final); `raw` é a lista de
  linhas desse mesmo texto, de modo que o hash pode ser recomputado a partir do registro.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_handoff import redact  # noqa: E402

CLIS = ("claude", "codex", "agy")
DEFAULT_COMMANDS = {"claude": (), "codex": ("exec", "resume"), "agy": ()}
# Subcomandos que mudam estado local, autenticam ou instalam: nunca capturados por --discover (só se pedidos com --command).
DENY_DISCOVERED = frozenset({"install", "update", "upgrade", "uninstall", "login", "logout", "auth", "setup-token", "migrate-installer", "doctor", "config", "mcp", "plugin", "plugins", "completion"})
TIMEOUT_SECONDS = 30
MAX_RAW_BYTES = 400_000
FORMAT = 1
BAD_SUFFIXES = (".cmd", ".bat", ".ps1")
ENV_KEEP = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "LANG", "LC_ALL")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.\-]+)?")
SAFE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
TOKEN_RE = re.compile(r"(?:sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9\-]{10,}|AIza[0-9A-Za-z_\-]{20,}|AKIA[0-9A-Z]{16})(?![A-Za-z0-9_-])|(?i:bearer)\s+[A-Za-z0-9._\-]{20,}")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")


class HelpError(Exception):
    pass


Runner = Callable[[list[str], dict[str, str]], "subprocess.CompletedProcess[bytes]"]


def default_root() -> Path:
    return Path(__file__).resolve().parents[1]


def help_dir(root: Path, cli: str) -> Path:
    return root / "docs" / "harness" / "cli-help" / cli


# ---- execução ------------------------------------------------------------------------------
def resolve_executable(cli: str, which: Callable[[str], str | None] = shutil.which) -> str:
    if cli not in CLIS:
        raise HelpError(f"CLI desconhecida: {cli!r} (permitidas: {', '.join(CLIS)})")
    found = which(cli)
    if not found:
        raise HelpError(f"executável de {cli} não encontrado no PATH")
    path = Path(found)
    if path.suffix.lower() in BAD_SUFFIXES:
        raise HelpError(f"{found}: wrapper {path.suffix} recusado (resolva o executável real de {cli})")
    if path.stem.lower() != cli:
        raise HelpError(f"{found}: o executável resolvido não se chama {cli}; recusado")
    if not path.is_absolute() or not path.is_file():
        raise HelpError(f"{found}: caminho não absoluto ou inexistente")
    return str(path)


def minimal_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in ENV_KEEP if key in os.environ}
    env.update({"NO_COLOR": "1", "TERM": "dumb", "CI": "1"})
    return env


def run_process(argv: list[str], env: dict[str, str]) -> "subprocess.CompletedProcess[bytes]":
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT_SECONDS, shell=False, env=env, check=False)


def clean_text(data: bytes) -> str:
    text = data[:MAX_RAW_BYTES].decode("utf-8", errors="replace")
    text = ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    return "\n".join(line.rstrip() for line in text.split("\n")).strip("\n")


def sanitize(text: str) -> str:
    """Redige segredos e troca o perfil do usuário (qualquer separador, qualquer caixa) por <HOME>."""
    text = TOKEN_RE.sub("[REDACTED]", redact(text))
    homes = {str(Path.home()), os.environ.get("USERPROFILE", ""), os.environ.get("HOME", "")}
    for home in sorted((h for h in homes if h and len(h) > 3), key=len, reverse=True):
        for variant in {home, home.replace("\\", "/"), home.replace("/", "\\")}:
            text = re.sub(re.escape(variant), "<HOME>", text, flags=re.IGNORECASE)
    return re.sub(r"(?i)[a-z]:[\\/]+users[\\/]+[^\\/\s'\"]+", "<HOME>", text)


def parse_version(output: str) -> str:
    match = VERSION_RE.search(output)
    if not match:
        raise HelpError(f"versão não reconhecida em: {output[:120]!r}")
    return match.group(0)


# ---- extração (heurística; `raw` é a fonte) ---------------------------------------------------
OPTION_LINE = re.compile(r"^\s{1,12}(-[^\s].*?)(?:\s{2,}(.*))?$")
SECTION = re.compile(r"^(?P<title>[A-Za-z][A-Za-z ]*):\s*$")


def extract_flags(lines: list[str]) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    last: dict[str, Any] | None = None
    for line in lines:
        match = OPTION_LINE.match(line)
        if match and not line.lstrip().startswith("---"):
            spec, description = match.group(1), (match.group(2) or "").strip()
            tokens = [t for t in re.split(r"[,\s]+", spec) if t]
            names = []
            for token in tokens:
                if token.startswith("-") and not token.startswith("<"):
                    name = re.split(r"[=\[<]", token, maxsplit=1)[0]
                    if re.fullmatch(r"--?[A-Za-z0-9][A-Za-z0-9-]*", name):
                        names.append(name)
            if not names:
                last = None
                continue
            takes_value = bool(re.search(r"[=<]|\[[A-Za-z_-]+\]|\s[A-Z][A-Z_]{2,}\b", spec))
            long_names = [n for n in names if n.startswith("--")]
            primary = max(long_names or names, key=len)
            last = {"name": primary, "aliases": [n for n in names if n != primary], "takes_value": takes_value, "description": description}
            flags.append(last)
        elif last is not None and line.startswith(" " * 8) and line.strip() and not line.lstrip().startswith("-"):
            last["description"] = (last["description"] + " " + line.strip()).strip()
        elif not line.strip() or SECTION.match(line):
            last = None
    return flags


def extract_subcommands(lines: list[str]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    in_commands = False
    for line in lines:
        title = SECTION.match(line)
        if title:
            in_commands = "command" in title.group("title").lower()
            continue
        if in_commands:
            if not line.strip():
                in_commands = False
                continue
            match = re.match(r"^\s{1,8}([a-z][a-z0-9-]*)(?:\|[a-z][a-z0-9-]*)*(?:\s+\[?<?[^\s]*>?\]?)*\s{2,}(.*)$", line) or re.match(r"^\s{1,8}([a-z][a-z0-9-]*)\s*$", line)
            if match and SAFE_NAME.match(match.group(1)) and match.group(1) != "help":
                found.append({"name": match.group(1), "description": (match.group(2) if match.lastindex and match.lastindex >= 2 else "").strip()})
    unique: dict[str, dict[str, str]] = {}
    for item in found:
        unique.setdefault(item["name"], item)
    return list(unique.values())


# ---- captura ---------------------------------------------------------------------------------
def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry(cli: str, version: str, command: str, argv: list[str], done: "subprocess.CompletedProcess[bytes]") -> dict[str, Any]:
    raw_text = sanitize(clean_text(done.stdout or b"") or clean_text(done.stderr or b""))
    lines = raw_text.split("\n") if raw_text else []
    return {
        "format": FORMAT, "cli": cli, "version": version, "command": command, "argv": argv,
        "captured_at_utc": now_utc(), "exit_code": done.returncode,
        "raw_sha256": hashlib.sha256(raw_text.encode("utf-8")).hexdigest(), "raw": lines,
        "flags": extract_flags(lines), "subcommands": extract_subcommands(lines),
    }


def capture(cli: str, root: Path, commands: list[str] | None = None, discover: bool = False, which: Callable[[str], str | None] = shutil.which, runner: Runner = run_process) -> dict[str, Any]:
    exe = resolve_executable(cli, which)
    env = minimal_env()
    try:
        version_run = runner([exe, "--version"], env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HelpError(f"{cli} --version falhou: {exc}") from exc
    if version_run.returncode != 0:
        raise HelpError(f"{cli} --version terminou com exit {version_run.returncode}")
    version = parse_version(clean_text(version_run.stdout or b"") or clean_text(version_run.stderr or b""))
    entries: list[dict[str, Any]] = []
    main_run = runner([exe, "--help"], env)
    main = _entry(cli, version, "main", [cli, "--help"], main_run)
    if main["exit_code"] != 0 or not main["raw"]:
        raise HelpError(f"{cli} --help terminou com exit {main['exit_code']} ou sem texto")
    entries.append(main)
    available = {item["name"] for item in main["subcommands"]}
    wanted = list(commands if commands is not None else DEFAULT_COMMANDS[cli])
    if discover:
        wanted += [name for name in sorted(available) if name not in DENY_DISCOVERED and name not in wanted]
    for name in wanted:
        if not SAFE_NAME.match(name):
            raise HelpError(f"nome de subcomando inválido: {name!r}")
        if name not in available:
            raise HelpError(f"subcomando {name!r} não aparece na ajuda principal de {cli} {version}")
        entries.append(_entry(cli, version, name, [cli, name, "--help"], runner([exe, name, "--help"], env)))
        if entries[-1]["exit_code"] != 0:
            raise HelpError(f"{cli} {name} --help terminou com exit {entries[-1]['exit_code']}")
    target = help_dir(root, cli)
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for entry in entries:
        path = target / f"{version}-{entry['command']}.json"
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(entry, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        written.append(path.relative_to(root).as_posix())
    return {"cli": cli, "version": version, "files": written}


# ---- consulta --------------------------------------------------------------------------------
def registered(root: Path, cli: str) -> dict[str, list[str]]:
    """version -> commands registered for it."""
    versions: dict[str, list[str]] = {}
    folder = help_dir(root, cli)
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            match = re.match(r"^(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.\-]+)?)-([a-z][a-z0-9-]*)\.json$", path.name)
            if match:
                versions.setdefault(match.group(1), []).append(match.group(2))
    return versions


def _version_key(version: str) -> tuple[Any, ...]:
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"[.\-+]", version))


def load_entry(root: Path, cli: str, version: str, command: str) -> dict[str, Any]:
    path = help_dir(root, cli) / f"{version}-{command}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HelpError(f"registro ausente ou ilegível: {path.name}: {exc}") from exc


def show(root: Path, cli: str, version: str | None = None, command: str = "main", flag: str | None = None) -> dict[str, Any]:
    versions = registered(root, cli)
    if not versions:
        raise HelpError(f"nenhuma versão registrada para {cli}; rode: py -3 scripts/cli_help.py capture {cli}")
    chosen = version or max(versions, key=_version_key)
    if chosen not in versions:
        raise HelpError(f"versão {chosen} não registrada para {cli} (registradas: {', '.join(sorted(versions, key=_version_key))})")
    entry = load_entry(root, cli, chosen, command)
    if flag:
        wanted = flag if flag.startswith("-") else "--" + flag
        for item in entry["flags"]:
            if wanted == item["name"] or wanted in item["aliases"]:
                return {"cli": cli, "version": chosen, "command": command, "flag": item, "found": True}
        mentioned = any(re.search(rf"(?<![\w-]){re.escape(wanted)}(?![\w-])", line) for line in entry["raw"])
        return {"cli": cli, "version": chosen, "command": command, "flag": wanted, "found": False, "mentioned_in_raw": mentioned}
    return {"cli": cli, "version": chosen, "command": command, "commands": sorted(versions[chosen]), "exit_code": entry["exit_code"], "raw_sha256": entry["raw_sha256"],
            "flags": [item["name"] for item in entry["flags"]], "subcommands": [item["name"] for item in entry["subcommands"]]}


def check(root: Path, cli: str, which: Callable[[str], str | None] = shutil.which, runner: Runner = run_process) -> dict[str, Any]:
    exe = resolve_executable(cli, which)
    done = runner([exe, "--version"], minimal_env())
    if done.returncode != 0:
        raise HelpError(f"{cli} --version terminou com exit {done.returncode}")
    installed = parse_version(clean_text(done.stdout or b"") or clean_text(done.stderr or b""))
    versions = registered(root, cli)
    ok = installed in versions
    report: dict[str, Any] = {"cli": cli, "installed": installed, "registered": sorted(versions, key=_version_key), "status": "registered" if ok else "unregistered"}
    if not ok:
        report["action"] = f"py -3 scripts/cli_help.py capture {cli}  (depois, acrescente a lista de flags desta versão por mudança revisada em scripts/supervisor/config.py e rode tests.test_cli_help)"
    return report


# ---- CLI --------------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="cli_help.py", description=(__doc__ or "").split("\n\n")[0])
    top.add_argument("--root", default=str(default_root()), help="raiz do repositório (padrão: o deste script)")
    sub = top.add_subparsers(dest="cmd", required=True)
    cap = sub.add_parser("capture", help="roda só --version e --help (e subcomandos) e grava em docs/harness/cli-help/<cli>/")
    cap.add_argument("cli", choices=CLIS)
    cap.add_argument("--command", action="append", dest="commands", help="subcomando a registrar (repetível; substitui o padrão)")
    cap.add_argument("--discover", action="store_true", help="registra também os subcomandos da ajuda principal fora da lista de negação")
    cap.set_defaults(func=lambda a: capture(a.cli, Path(a.root), a.commands, a.discover))
    sho = sub.add_parser("show", help="consulta compacta em JSON")
    sho.add_argument("cli", choices=CLIS)
    sho.add_argument("--version")
    sho.add_argument("--command", default="main")
    sho.add_argument("--flag")
    sho.set_defaults(func=lambda a: show(Path(a.root), a.cli, a.version, a.command, a.flag))
    chk = sub.add_parser("check", help="compara a versão instalada (--version) com as registradas")
    chk.add_argument("cli", choices=CLIS)
    chk.set_defaults(func=lambda a: check(Path(a.root), a.cli))
    return top


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="backslashreplace")
    args = build_parser().parse_args(argv)
    try:
        result = args.func(args)
    except (HelpError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("status", "registered") == "registered" else 1


if __name__ == "__main__":
    raise SystemExit(main())
