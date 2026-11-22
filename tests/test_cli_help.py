"""Tests for scripts/cli_help.py and for the flag lists it grounds. No real CLI is run: processes are injected fakes."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cli_help as ch  # noqa: E402
from supervisor import config as cfg  # noqa: E402

MAIN_HELP: str = """Usage: tool [options] [command]

Options:
  -p, --print                 Print response and exit
  -m, --model <model>         Model to use
                              (continues here)
  --flag-eq=<value>           Equals style
  --verbose                   Be verbose
  -h, --help                  Display help

Commands:
  exec [options] [prompt]     Run non-interactively
  resume [options]            Resume a session
  install                     Installs things
  help [command]              Display help
"""


def completed(stdout, code=0, stderr=b""):
    return subprocess.CompletedProcess([], code, stdout.encode() if isinstance(stdout, str) else stdout, stderr)


class FakeCli:
    """Records every argv and answers like a CLI would; never touches a real executable."""

    def __init__(self, version="9.9.9", help_text=MAIN_HELP, version_code=0):
        self.calls, self.version, self.help_text, self.version_code = [], version, help_text, version_code

    def __call__(self, argv, env):
        self.calls.append((argv, env))
        if argv[1:] == ["--version"]:
            return completed(f"tool {self.version} (build x)\n", self.version_code)
        if argv[-1] == "--help":
            return completed(self.help_text)
        raise AssertionError(f"comando fora do contrato: {argv}")


def which_for(path):
    return lambda name: path


class ExtractionTests(unittest.TestCase):
    def test_flags_aliases_values_and_continuations_are_extracted(self):
        flags = {f["name"]: f for f in ch.extract_flags(MAIN_HELP.split("\n"))}
        self.assertEqual(flags["--print"]["aliases"], ["-p"])
        self.assertFalse(flags["--print"]["takes_value"])
        self.assertEqual((flags["--model"]["aliases"], flags["--model"]["takes_value"]), (["-m"], True))
        self.assertIn("continues here", flags["--model"]["description"])
        self.assertTrue(flags["--flag-eq"]["takes_value"])
        self.assertIn("--verbose", flags)

    def test_subcommands_come_from_the_commands_section_only(self):
        names = [item["name"] for item in ch.extract_subcommands(MAIN_HELP.split("\n"))]
        self.assertEqual(names, ["exec", "resume", "install"])

    def test_version_is_normalized_from_noisy_output(self):
        self.assertEqual(ch.parse_version("codex-cli 0.169.0\n"), "0.169.0")
        self.assertEqual(ch.parse_version("2.1.326 (Claude Code)"), "2.1.326")
        with self.assertRaises(ch.HelpError):
            ch.parse_version("sem versão")


class SanitizeTests(unittest.TestCase):
    def test_user_profile_and_secrets_never_reach_the_record(self):
        home = str(Path.home())
        text = f"config em {home}\\x e {home.replace(chr(92), '/')}/y e C:\\Users\\someone\\z token sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 api_key=hunter2hunter2 Bearer abcdefghijklmnopqrstuvwxyz012345"
        clean = ch.sanitize(text)
        self.assertNotIn(home, clean)
        self.assertNotIn("someone", clean)
        for leaked in ("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "hunter2", "abcdefghijklmnopqrstuvwxyz012345"):
            self.assertNotIn(leaked, clean)
        self.assertGreaterEqual(clean.count("<HOME>"), 3)

    def test_ansi_and_control_characters_are_removed(self):
        self.assertEqual(ch.clean_text(b"\x1b[31mred\x1b[0m\r\nline\x07 two\r\n"), "red\nline two")


class ResolveTests(unittest.TestCase):
    def test_wrappers_wrong_names_and_unknown_clis_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "claude.exe"
            good.write_text("x")
            self.assertEqual(ch.resolve_executable("claude", which_for(str(good))), str(good))
            for name in ("claude.cmd", "claude.bat", "claude.ps1", "other.exe"):
                bad = Path(tmp) / name
                bad.write_text("x")
                with self.assertRaises(ch.HelpError, msg=name):
                    ch.resolve_executable("claude", which_for(str(bad)))
            with self.assertRaises(ch.HelpError):
                ch.resolve_executable("bash", which_for(str(good)))
            with self.assertRaises(ch.HelpError):
                ch.resolve_executable("claude", which_for(None))

    def test_the_environment_is_minimal_and_has_no_secrets(self):
        old = os.environ.get("ANTHROPIC_API_KEY")
        os.environ["ANTHROPIC_API_KEY"] = "secret-value"
        try:
            env = ch.minimal_env()
        finally:
            os.environ.pop("ANTHROPIC_API_KEY") if old is None else os.environ.__setitem__("ANTHROPIC_API_KEY", old)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["NO_COLOR"], "1")


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        self.exe = Path(self._tmp.name) / "codex.exe"
        self.exe.write_text("x")
        self.which = which_for(str(self.exe))

    def test_capture_runs_only_version_and_help_and_writes_only_under_cli_help(self):
        runner = FakeCli()
        result = ch.capture("codex", self.root, commands=["exec"], which=self.which, runner=runner)
        self.assertEqual([call[0][1:] for call in runner.calls], [["--version"], ["--help"], ["exec", "--help"]])
        self.assertTrue(all(call[0][0] == str(self.exe) for call in runner.calls))
        self.assertEqual(sorted(result["files"]), ["docs/harness/cli-help/codex/9.9.9-exec.json", "docs/harness/cli-help/codex/9.9.9-main.json"])
        written = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file())
        self.assertEqual(written, sorted(result["files"]))  # nothing else was written
        entry = json.loads((self.root / result["files"][0]).read_text(encoding="utf-8"))
        self.assertEqual((entry["cli"], entry["version"], entry["exit_code"]), ("codex", "9.9.9", 0))
        self.assertEqual(entry["argv"], ["codex", "--help"])  # never the absolute path
        self.assertEqual(entry["raw"][0], "Usage: tool [options] [command]")
        self.assertEqual(entry["raw_sha256"], __import__("hashlib").sha256("\n".join(entry["raw"]).encode()).hexdigest())

    def test_default_commands_are_exec_and_resume_for_codex(self):
        result = ch.capture("codex", self.root, which=self.which, runner=FakeCli())
        self.assertEqual(sorted(Path(f).name for f in result["files"]), ["9.9.9-exec.json", "9.9.9-main.json", "9.9.9-resume.json"])

    def test_unknown_or_unsafe_subcommands_are_refused_before_running_them(self):
        runner = FakeCli()
        for name in ("nope", "exec; rm", "../x", "Exec"):
            with self.assertRaises(ch.HelpError, msg=name):
                ch.capture("codex", self.root, commands=[name], which=self.which, runner=runner)
        self.assertEqual([call[0][1:] for call in runner.calls], [["--version"], ["--help"]] * 4)  # only the two fixed calls each time

    def test_discover_skips_state_changing_commands(self):
        result = ch.capture("codex", self.root, commands=[], discover=True, which=self.which, runner=FakeCli())
        names = sorted(Path(f).name for f in result["files"])
        self.assertIn("9.9.9-exec.json", names)
        self.assertNotIn("9.9.9-install.json", names)

    def test_failed_version_or_empty_help_writes_nothing(self):
        with self.assertRaises(ch.HelpError):
            ch.capture("codex", self.root, which=self.which, runner=FakeCli(version_code=1))
        with self.assertRaises(ch.HelpError):
            ch.capture("codex", self.root, which=self.which, runner=FakeCli(help_text=""))
        self.assertEqual(list(self.root.rglob("*.json")), [])


class ShowCheckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        exe = Path(self._tmp.name) / "codex.exe"
        exe.write_text("x")
        self.which = which_for(str(exe))
        ch.capture("codex", self.root, commands=["exec"], which=self.which, runner=FakeCli("1.2.3"))
        ch.capture("codex", self.root, commands=["exec"], which=self.which, runner=FakeCli("1.10.0"))

    def test_show_defaults_to_the_newest_version_and_finds_flags_by_alias(self):
        self.assertEqual(ch.show(self.root, "codex")["version"], "1.10.0")  # numeric order, not lexical
        found = ch.show(self.root, "codex", version="1.2.3", command="exec", flag="-m")
        self.assertTrue(found["found"])
        self.assertEqual(found["flag"]["name"], "--model")
        missing = ch.show(self.root, "codex", flag="--nothing")
        self.assertFalse(missing["found"])
        with self.assertRaises(ch.HelpError):
            ch.show(self.root, "codex", version="0.0.1")
        with self.assertRaises(ch.HelpError):
            ch.show(self.root, "claude")

    def test_check_reports_registered_and_requests_the_capture_for_an_unregistered_version(self):
        same = ch.check(self.root, "codex", which=self.which, runner=FakeCli("1.2.3"))
        self.assertEqual((same["status"], same["installed"]), ("registered", "1.2.3"))
        other = ch.check(self.root, "codex", which=self.which, runner=FakeCli("2.0.0"))
        self.assertEqual(other["status"], "unregistered")
        self.assertIn("cli_help.py capture codex", other["action"])

    def test_cli_exit_codes_and_compact_json(self):
        done = subprocess.run([sys.executable, str(ROOT / "scripts" / "cli_help.py"), "--root", str(self.root), "show", "codex", "--flag=--model"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("\n  ", done.stdout)  # compact
        self.assertTrue(json.loads(done.stdout)["found"])
        failed = subprocess.run([sys.executable, str(ROOT / "scripts" / "cli_help.py"), "--root", str(self.root), "show", "claude"], capture_output=True, text=True)
        self.assertEqual(failed.returncode, 2)
        self.assertNotIn("Traceback", failed.stderr)


class RecordedHelpGroundsFlagListsTests(unittest.TestCase):
    """Every flag of FLAG_LISTS[(cli, version)] must appear in the recorded --help of the same version."""

    COMMANDS = {"claude": ("main",), "codex": ("main", "exec")}  # the help the supervisor's argv actually follows

    @staticmethod
    def names(cli, version, commands):
        found, raw = set(), []
        for command in commands:
            entry = ch.load_entry(ROOT, cli, version, command)
            for flag in entry["flags"]:
                found.add(flag["name"])
                found.update(flag["aliases"])
            raw.extend(entry["raw"])
        return found, "\n".join(raw)

    def test_every_listed_flag_is_in_the_recorded_help_of_its_version(self):
        self.assertTrue(cfg.FLAG_LISTS)
        for (cli, version), lists in cfg.FLAG_LISTS.items():
            recorded, raw = self.names(cli, version, self.COMMANDS[cli])
            for kind, flags in lists.items():
                for flag in sorted(flags):
                    with self.subTest(cli=cli, version=version, kind=kind, flag=flag):
                        self.assertIn(flag, recorded, f"{flag} não aparece no --help registrado de {cli} {version} ({'/'.join(self.COMMANDS[cli])})")

    def test_every_allowed_permission_mode_is_a_recorded_choice_of_its_version(self):
        """Review N2: the allowed `--permission-mode` values are the policy of the role intersected with the recorded choices."""
        import re

        self.assertTrue(cfg.CLAUDE_PERMISSION_MODES)
        for (cli, version), by_role in cfg.CLAUDE_PERMISSION_MODES.items():
            _, raw = self.names(cli, version, self.COMMANDS[cli])
            block = re.search(r"--permission-mode <mode>.*?\(choices:(.*?)\)", raw, re.DOTALL)
            self.assertIsNotNone(block, f"--permission-mode sem choices no --help registrado de {cli} {version}")
            assert block is not None
            recorded = set(re.findall(r'"(\w+)"', block.group(1)))
            self.assertTrue(recorded)
            self.assertNotIn("default", recorded)  # the 2.1.326 capture really lacks it; this guards the premise of the test
            for role, modes in by_role.items():
                for mode in modes:
                    with self.subTest(cli=cli, version=version, role=role, mode=mode):
                        self.assertIn(mode, recorded)
                        self.assertNotIn(mode.lower(), cfg.BYPASS_VALUES)

    def test_each_recorded_version_has_its_main_help_and_matches_the_declared_one(self):
        for cli, version in cfg.RECORDED_CLI_VERSION.items():
            with self.subTest(cli=cli):
                entry = ch.load_entry(ROOT, cli, version, "main")
                self.assertEqual((entry["cli"], entry["version"], entry["exit_code"]), (cli, version, 0))
                self.assertTrue(entry["raw"])
                self.assertEqual(entry["raw_sha256"], __import__("hashlib").sha256("\n".join(entry["raw"]).encode()).hexdigest())
        for command in ("exec", "resume"):
            self.assertEqual(ch.load_entry(ROOT, "codex", "0.169.0", command)["exit_code"], 0)

    def test_the_committed_records_hold_no_user_profile_path(self):
        home = str(Path.home())
        for path in (ROOT / "docs" / "harness" / "cli-help").rglob("*.json"):
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=path.name):
                self.assertNotIn(home, text)
                self.assertNotIn(home.replace("\\", "/"), text)
                self.assertNotIn(home.replace("\\", "\\\\"), text)

    def test_an_unregistered_version_is_refused_with_the_capture_instruction(self):
        raw = {"agents": {"reviewer": {"provider": "codex", "executable": "codex", "model": "gpt-6.1-sol", "args": ["exec", "-m", "{model}", "-s", "read-only"], "cli_version": "9.9.9"}}}
        with self.assertRaises(cfg.ConfigError) as caught:
            cfg.parse_config(raw)
        self.assertIn("cli_help.py capture codex", " ".join(caught.exception.errors))
        self.assertIn("nunca derivada da ajuda", " ".join(caught.exception.errors))

    def test_registering_a_help_does_not_make_the_version_executable(self):
        # A recorded help without a FLAG_LISTS entry (reviewed change) is still refused: the lists are never derived from the help.
        self.assertNotIn(("agy", "1.5.10"), cfg.FLAG_LISTS)
        self.assertEqual(ch.load_entry(ROOT, "agy", "1.5.10", "main")["version"], "1.5.10")


if __name__ == "__main__":
    unittest.main()
