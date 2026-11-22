"""Version of the provider CLI that is actually installed (review N1 / decision E3; R12-1, R12-2).

The flag allow-lists are annotated per CLI version, so a list may only validate the executable of that same version. The check runs
`<executable> --version` only (no shell, no prompt, closed stdin, the role's minimal environment) and is made by the supervisor after
the human authorization and before the prompt is given to the CLI. Plan/dry-run never calls it.

The probe goes through the same `ProcessRunner` as the agents: the whole process tree is isolated (Job Object / process group), the
output is collected with a hard cap *while it is produced* (the rest is drained and dropped, so memory stays bounded and the child never
blocks), a timeout kills the tree, and the supervisor's cancellation is polled while the probe runs.
"""

from __future__ import annotations

from typing import Callable, Mapping

from cli_help import HelpError, parse_version

from .runner import ProcessRunner, ProcessSpec

PROBE_TIMEOUT = 20.0
MAX_OUTPUT = 4096  # bytes kept per stream; the probe fails closed when the CLI writes more than this
VERSION_ARGS = ("--version",)


class VersionProbeError(Exception):
    """The installed version could not be determined; the run must not continue on an unverified CLI."""


class VersionProbeCancelled(Exception):
    """The operator cancelled while the probe was running; the tree was terminated and no prompt may be delivered."""


# (executable, env, cwd, cancel) -> installed version
VersionProbe = Callable[[str, Mapping[str, str], str, Callable[[], bool]], str]


def probe_cli_version(executable: str, env: Mapping[str, str], cwd: str, cancel: Callable[[], bool] = lambda: False) -> str:
    spec = ProcessSpec([executable, *VERSION_ARGS], cwd, dict(env), None, PROBE_TIMEOUT, MAX_OUTPUT)
    outcome = ProcessRunner().run(spec, cancel)
    if outcome.cancelled:
        raise VersionProbeCancelled("cancelamento durante `--version`")
    if outcome.error:
        raise VersionProbeError(f"`--version` não pôde ser executado: {outcome.error.split(':')[0]}")
    if outcome.timed_out:
        raise VersionProbeError(f"`--version` excedeu {PROBE_TIMEOUT:g}s (processo encerrado)")
    if outcome.stdout_truncated or outcome.stderr_truncated:
        raise VersionProbeError(f"`--version` escreveu mais de {MAX_OUTPUT} bytes (coleta limitada; saída descartada)")
    if outcome.exit_code != 0:
        raise VersionProbeError(f"`--version` terminou com exit {outcome.exit_code}")
    text = outcome.stdout.decode("utf-8", errors="replace") or outcome.stderr.decode("utf-8", errors="replace")
    try:
        return parse_version(text)
    except HelpError as exc:
        raise VersionProbeError(str(exc)) from exc
