#!/usr/bin/env python3
"""OFF-1759: the QA runner's dispatcher-only writer account `qa-operator`.

The `qa-operator` account logs in to a root-owned command dispatcher, never a
shell. The dispatcher accepts exactly one invocation form, `-c "<command>"`,
splits the command into words without eval or a shell, refuses every input
outside the allowlisted grammar, and hands the validated words to the root-owned
writer wrapper through sudo (the wrapper itself is OFF-1892). These tests run
the real dispatcher file against a stub `sudo` that logs its argv, and check
the invocation contract, the grammar refusals, the handoff, the sudoers entry
(including `visudo -cf`), the account's groups and shell, the file modes and
the credential-directory inaccessibility obligations of the role.

Run with
    python3 -m unittest discover -s tests -v
"""
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROLE = pathlib.Path(__file__).resolve().parent.parent / "roles" / "qa-runner"
FILES = ROLE / "files"
DISPATCHER = FILES / "qa-operator-dispatcher"
SUDOERS = FILES / "sudoers-officina-qa-operator"
WRAPPER_PATH = "/usr/local/sbin/qa-operator-write"

# The ten allowlisted commands and one valid word per argument position.
COMMANDS = {
    "me": [],
    "ping": ["acct-42"],
    "cell-create": ["small-1", "home", "large"],
    "cell-retry": ["qa-cell-01.dev.example"],
    "cell-delete-failed": ["qa-cell-01.dev.example", "--remove-backups"],
    "cell-remove": ["qa-cell-01.dev.example", "--keep-backups"],
    "job-resume": ["job-42"],
    "qa-cancel-run": ["job-42", "deploy"],
    "tenant-deprovision": ["t-77"],
    "deprovision-retry": ["t-77"],
}
# Every command that takes --env, on the delete commands in either order with the backup flag.
ENV_FORMS = [
    ("cell-create", ["small-1", "home", "--env", "devstage"]),
    ("tenant-deprovision", ["t-77", "--env", "dev"]),
    ("deprovision-retry", ["t-77", "--env", "devstage"]),
    ("cell-retry", ["qa-cell-01.dev.example", "--env", "dev"]),
    ("cell-retry", ["qa-cell-01.dev.example", "--env", "devstage"]),
    ("cell-delete-failed", ["qa-cell-01.dev.example", "--remove-backups", "--env", "devstage"]),
    ("cell-delete-failed", ["qa-cell-01.dev.example", "--env", "devstage", "--remove-backups"]),
    ("cell-remove", ["qa-cell-01.dev.example", "--keep-backups", "--env", "devstage"]),
    ("cell-remove", ["qa-cell-01.dev.example", "--env", "devstage", "--keep-backups"]),
]


def replace_constant(text, name, value):
    pattern = re.compile(rf"^{name}=.*$", re.M)
    matches = pattern.findall(text)
    if len(matches) != 1:
        raise AssertionError(f"expected one {name}= line, found {len(matches)}")
    return pattern.sub(lambda _: f"{name}={value}", text)


class DispatcherCase(unittest.TestCase):
    """The real dispatcher file run against a stub sudo in a temp tree."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = self.tmp / "argv.log"
        self.log.touch()
        self.stub = self.tmp / "sudo"
        self.stub.write_text(
            "#!/bin/bash\n"
            f"printf '%s\\x1f' sudo \"$@\" >> {self.log}\n"
            f"printf '\\n' >> {self.log}\n"
            "printf 'stub-sudo-ok\\n'\n"
            "exit 0\n"
        )
        self.stub.chmod(0o755)
        text = replace_constant(DISPATCHER.read_text(), "QA_SUDO", str(self.stub))
        text = replace_constant(text, "QA_OPERATOR_WRITE", WRAPPER_PATH)
        self.dispatcher = self.tmp / "qa-operator-dispatcher"
        self.dispatcher.write_text(text)
        self.dispatcher.chmod(0o755)

    def run_dispatcher(self, *args):
        """Run the dispatcher with the given argv (after argv[0]); return the result."""
        return subprocess.run(
            [str(self.dispatcher), *args],
            capture_output=True,
            text=True,
            env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
            cwd=self.tmp,
            timeout=60,
        )

    def calls(self):
        return [line.split("\x1f")[:-1] for line in self.log.read_text().splitlines()]

    def assert_refused(self, *args):
        """The dispatcher exits non-zero, executes nothing and starts no shell."""
        self.log.write_text("")
        res = self.run_dispatcher(*args)
        self.assertNotEqual(res.returncode, 0, f"dispatcher accepted {args!r}: {res.stdout!r}")
        self.assertEqual(self.calls(), [], f"dispatcher executed something for {args!r}")
        self.assertNotIn("bash", res.stdout)
        # The refusal is the dispatcher's own single prefixed line; a shell that
        # started would say so in its own form (bash: ..., line N: ...), and the
        # dispatcher legitimately refuses commands whose name may be "bash".
        self.assertTrue(
            res.stderr.startswith("qa-operator-dispatcher: ")
            and len(res.stderr.splitlines()) == 1,
            f"stderr is not one dispatcher refusal line for {args!r}: {res.stderr!r}",
        )
        self.assertNotRegex(res.stderr, r"^bash: |line \d+: ")
        return res

    def assert_handoff(self, words):
        """A valid command reaches the stub sudo as the exact wrapper argv."""
        self.log.write_text("")
        res = self.run_dispatcher("-c", " ".join(words))
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(
            calls[0], ["sudo", "--non-interactive", "-u", "root", "--", WRAPPER_PATH, *words]
        )
        self.assertIn("stub-sudo-ok", res.stdout)


class DispatcherInvocation(DispatcherCase):
    """AC: a login runs the dispatcher, never a shell; invalid invocations exit non-zero."""

    def test_no_arguments_is_refused_without_a_shell(self):
        # The login form: argv[0] only, as sshd or login execs a shell with no command.
        res = self.assert_refused()
        self.assertEqual(res.stdout, "")

    def test_login_shell_dash_argv0_is_refused(self):
        # A login shell is exec'd with a dash-prefixed argv[0]; still no -c command.
        res = self.run_dash_login()
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.calls(), [])

    def run_dash_login(self):
        # bash refuses to exec a shell whose argv[0] starts with '-' only via exec -a;
        # invoke the file directly with the dash form by way of a tiny wrapper.
        wrapper = self.tmp / "login.sh"
        wrapper.write_text(
            "#!/bin/bash\n"
            f"exec -a -{self.dispatcher.name} {self.dispatcher}\n"
        )
        wrapper.chmod(0o755)
        return subprocess.run(
            [str(wrapper)],
            capture_output=True,
            text=True,
            env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
            cwd=self.tmp,
            timeout=60,
        )

    def test_command_without_c_is_refused(self):
        self.assert_refused("me")
        self.assert_refused("cell-retry", "qa-cell-01.dev.example")

    def test_other_flags_are_refused(self):
        self.assert_refused("-x", "me")
        self.assert_refused("--command", "me")
        self.assert_refused("-c")  # -c with no command word

    def test_extra_arguments_are_refused(self):
        self.assert_refused("-c", "me", "extra")
        self.assert_refused("-c", "me", "--env", "dev")

    def test_c_after_the_command_is_refused(self):
        self.assert_refused("me", "-c")


class DispatcherGrammarAccepts(DispatcherCase):
    """The allowlisted grammar reaches the wrapper through sudo, words intact."""

    def test_every_allowlisted_command_is_handed_off(self):
        for command, args in COMMANDS.items():
            with self.subTest(command=command):
                self.assert_handoff([command, *args])

    def test_env_forms_are_handed_off(self):
        for command, args in ENV_FORMS:
            with self.subTest(command=command, args=args):
                self.assert_handoff([command, *args])

    def test_cell_create_without_size(self):
        self.assert_handoff(["cell-create", "small-1", "home"])
        self.assert_handoff(["cell-create", "small-1", "home", "--env", "dev"])

    def test_cell_create_with_size_and_env(self):
        # The six-word form: cell-create <shape> <jurisdiction> <size> --env dev|devstage
        self.assert_handoff(["cell-create", "small-1", "home", "large", "--env", "dev"])
        self.assert_handoff(["cell-create", "small-1", "home", "large", "--env", "devstage"])

    def test_env_values_dev_and_devstage(self):
        self.assert_handoff(["cell-create", "small-1", "home", "--env", "dev"])
        self.assert_handoff(["cell-create", "small-1", "home", "--env", "devstage"])

    def test_allowlist_characters_are_accepted(self):
        # shape/jurisdiction/size/step: [a-z0-9_-]{1,64}
        self.assert_handoff(["cell-create", "a" * 64, "b_c-9", "Z" .lower() + "1"])
        # host: lowercase DNS name
        self.assert_handoff(["cell-retry", "a.b.c-d.example-1.internal"])
        # jobId/tenantId/accountId: [A-Za-z0-9-]{1,64}
        self.assert_handoff(["job-resume", "Job-42_X".replace("_", "-")])
        self.assert_handoff(["tenant-deprovision", "T-9z" + "a" * 60])
        self.assert_handoff(["ping", "3f2b8c1e-5d4a-4c7b-9e1f-0a2b3c4d5e6f"])
        self.assert_handoff(["ping", "A" + "9" * 63])
        # single-character arguments
        self.assert_handoff(["cell-retry", "a"])
        self.assert_handoff(["job-resume", "J"])
        self.assert_handoff(["ping", "a"])

    def test_handoff_scrubs_the_caller_environment(self):
        # The handoff re-execs under env -i: caller-controlled variables (here
        # LANG, which sshd's AcceptEnv lets a caller set, and a probe variable)
        # must not reach the root wrapper through the dispatcher.
        probe = "QA_CALLER_ENV_PROBE"
        self.stub.write_text(
            "#!/bin/bash\n"
            f'if [ -n "${{{probe}:-}}" ] || [ -n "${{LANG:-}}" ]; then\n'
            '  printf "leaked\\n"\n'
            "else\n"
            '  printf "stub-sudo-ok\\n"\n'
            "fi\n"
            "exit 0\n"
        )
        self.stub.chmod(0o755)
        res = subprocess.run(
            [str(self.dispatcher), "-c", "me"],
            capture_output=True,
            text=True,
            env={"PATH": os.environ["PATH"], "LC_ALL": "C", "LANG": "en_US.UTF-8", probe: "leak"},
            cwd=self.tmp,
            timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("stub-sudo-ok", res.stdout)
        self.assertNotIn("leaked", res.stdout)


class DispatcherGrammarRefuses(DispatcherCase):
    """AC: input outside the allowlisted grammar executes nothing and exits non-zero."""

    def test_unknown_commands(self):
        for command in ("", "Me", "ME", "cellcreate", "cell_create", "whoami", "rm", "sudo",
                        "cell-create ", " me", "me ", "me x", "me --env dev", "me extra",
                        "cell", "cell-", "create", "retry", "resume", "cancel", "deprovision",
                        "deprovision-run", "cell-re", "qa_cancel_run", "JOBS-RESUME", "me;id"):
            with self.subTest(command=command):
                self.assert_refused("-c", command)

    def test_wrong_arity(self):
        for command in (
            "ping",
            "ping acct-42 extra",
            "cell-create small-1",
            "cell-create small-1 home extra1 extra2",
            "cell-retry",
            "cell-retry a b",
            "cell-delete-failed qa-cell-01.dev.example",
            "cell-delete-failed qa-cell-01.dev.example --remove-backups --keep-backups",
            "cell-remove qa-cell-01.dev.example",
            "job-resume",
            "job-resume j extra",
            "qa-cancel-run j",
            "qa-cancel-run j deploy extra",
            "tenant-deprovision",
            "tenant-deprovision t extra",
            "deprovision-retry t extra",
        ):
            with self.subTest(command=command):
                self.assert_refused("-c", command)

    def test_flags(self):
        for command in (
            # unknown flags
            "cell-create small-1 home --force",
            "cell-create small-1 home --env dev --env dev",
            "cell-retry a --keep-backups",
            "cell-retry a --force",
            "cell-retry a --env dev --env dev",
            "cell-retry a --env dev extra",
            "cell-remove a --keep-backups --force",
            "cell-remove a --env dev --keep-backups --env dev",
            "cell-delete-failed a --env dev --keep-backups extra",
            "ping acct-42 --env dev",
            "ping acct-42 --keep-backups",
            "job-resume j --env dev",
            "qa-cancel-run j deploy --env dev",
            "tenant-deprovision t --env",
            "tenant-deprovision t --remove-backups",
            "cell-delete-failed qa-cell-01.dev.example --env dev",
            # --env without its value
            "cell-create small-1 home --env",
            "cell-create small-1 home large --env",
            "cell-retry a --env",
            "cell-delete-failed a --keep-backups --env",
            "cell-remove a --env --keep-backups",
            # --env=dev as one word
            "cell-retry a --env=dev",
            "cell-delete-failed a --keep-backups --env=dev",
            "cell-remove a --env=dev --keep-backups",
            "cell-create small-1 home --env=dev",
            "tenant-deprovision t --env=devstage",
            "cell-create small-1 home --env =dev",
            # conflicting or missing backup flags
            "cell-delete-failed qa-cell-01.dev.example --keep-backups --remove-backups",
            "cell-delete-failed qa-cell-01.dev.example --remove-backups extra",
            "cell-remove qa-cell-01.dev.example --keep-backups --remove-backups",
            "cell-remove qa-cell-01.dev.example --keep-backups --keep-backups",
            "cell-remove qa-cell-01.dev.example --keep-backups --env dev --remove-backups",
            # a dash-prefixed word in a positional slot is an unknown flag
            "cell-create -shape home",
            "cell-retry -host",
            "ping -acct",
            "job-resume -job",
            # --env value outside dev/devstage
            "cell-create small-1 home --env prod",
            "cell-create small-1 home --env stage",
            "tenant-deprovision t --env prod",
            "tenant-deprovision t --env Stage",
            "deprovision-retry t --env DEV",
            "cell-retry a --env prod",
            "cell-delete-failed a --env stage --keep-backups",
            "cell-remove a --keep-backups --env prod",
        ):
            with self.subTest(command=command):
                self.assert_refused("-c", command)

    def test_metacharacters_quotes_backslashes_path_characters(self):
        for command in (
            "me;id", "me|id", "me&id", "me$(id)", "me`id`", "me > /tmp/x", "me < /etc/passwd",
            "me 2>&1", "me\nid", "me\tid", "me\r", "me\\", "me\"", "me'", "me*", "me?",
            "me#x", "me[0]", "me{1}", "me(1)", "me!", "me%HOME%", "me~", "me^x",
            "/usr/bin/id", "../etc/passwd", "a/b", "me/../x", "..", "a..b", "me#comment",
            "cell-retry qa-cell-01.dev.example;id", "cell-retry qa-cell-01.dev.example|x",
            "job-resume $(whoami)", "tenant-deprovision t`id`",
            "ping acct;id", "ping $(whoami)", "ping a/b", "ping ..",
        ):
            with self.subTest(command=command):
                self.assert_refused("-c", command)

    def test_whitespace_and_control_characters(self):
        for command in (
            " me", "me ", "me  create", " cell-create small-1 home",
            "cell-create  small-1 home", "cell-create small-1  home",
            # NUL cannot travel in an execve argv, so it is not an invocable class here.
            "me\x01", "me\x1f", "me\x7f", "cell-create\x09small-1 home",
            "cell-create\x0bsmall-1 home", "cell-create\x0csmall-1 home",
            "\x1b[31mme", "me\x1b",
        ):
            with self.subTest(command=command):
                self.assert_refused("-c", command)

    def test_empty_command(self):
        self.assert_refused("-c", "")

    def test_cell_create_six_word_refusals(self):
        for command in (
            # the fifth word must be --env: a non-dash word is too many arguments
            "cell-create small-1 home large extra1 extra2",
            # a dash-prefixed non---env fifth word is an unknown flag
            "cell-create small-1 home large --force dev",
            # the sixth word must be dev or devstage
            "cell-create small-1 home large --env prod",
            "cell-create small-1 home large --env stage",
            # seven words is too many
            "cell-create small-1 home large --env dev extra",
            "cell-create small-1 home large extra1 extra2 extra3",
        ):
            with self.subTest(command=command):
                self.assert_refused("-c", command)

    def test_refusal_messages_distinguish_the_faults(self):
        # A missing --env value, a misplaced --env and extra trailing arguments
        # are different faults and must not share one misleading message.
        res = self.assert_refused("-c", "cell-create small-1 home large --env")
        self.assertIn("--env takes a value after it", res.stderr)
        res = self.assert_refused("-c", "cell-create small-1 home large extra1 extra2")
        self.assertIn("too many arguments", res.stderr)
        res = self.assert_refused("-c", "cell-create small-1 home large --force dev")
        self.assertIn("unknown flag", res.stderr)
        for command in ("tenant-deprovision", "deprovision-retry"):
            with self.subTest(command=command):
                res = self.assert_refused("-c", f"{command} t-77 --env")
                self.assertIn("--env takes a value after it", res.stderr)
                res = self.assert_refused("-c", f"{command} t-77 --env dev extra")
                self.assertIn("too many arguments", res.stderr)

    def test_arguments_outside_their_character_allowlists(self):
        for command in (
            # shape/jurisdiction/size/step allow [a-z0-9_-]: uppercase, dot, dotdot refused
            "cell-create Small-1 home",
            "cell-create small.1 home",
            "cell-create small..1 home",
            "cell-create small-1 HOME",
            "cell-create small-1 home SIZE",
            "cell-create " + "a" * 65 + " home",
            "cell-create small-1 " + "h" * 65,
            "qa-cancel-run job-42 Deploy",
            "qa-cancel-run job-42 de.ploy",
            # host allowlist: lowercase DNS only
            "cell-retry QA-CELL-01.dev.example",
            "cell-retry qa_cell_01.dev.example",
            "cell-retry -a",
            "cell-retry a..b",
            "cell-retry a.",
            "cell-retry .a",
            "cell-retry a b",
            "cell-retry " + "a" * 254,
            "cell-delete-failed QA-CELL-01.dev.example --keep-backups",
            "cell-remove QA-CELL-01.dev.example --keep-backups",
            # jobId/tenantId/accountId allow [A-Za-z0-9-]: underscore and dot refused
            "ping acct_42",
            "ping acct.42",
            "ping " + "a" * 65,
            "job-resume job_42",
            "job-resume job.42",
            "job-resume " + "j" * 65,
            "tenant-deprovision t_77",
            "tenant-deprovision t.77",
            "qa-cancel-run job_42 deploy",
            "deprovision-retry t..77",
        ):
            with self.subTest(command=command):
                self.assert_refused("-c", command)


class DispatcherSyntax(unittest.TestCase):
    def test_dispatcher_parses(self):
        subprocess.run(["bash", "-n", str(DISPATCHER)], check=True)

    def test_dispatcher_runs_bash_in_privileged_mode(self):
        self.assertEqual(DISPATCHER.read_text().splitlines()[0], "#!/bin/bash -p")

    def test_dispatcher_never_uses_eval_or_a_shell(self):
        code = "\n".join(
            line
            for line in DISPATCHER.read_text().splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotRegex(code, r"\beval\b")
        # No shell invocation of any kind: the handoff execs env -i onto the
        # sudo constant, which scrubs the caller's environment before sudo runs.
        self.assertNotRegex(code, r"(?m)^\s*(bash|sh|zsh|dash|ksh)\b")
        self.assertRegex(code, r'exec\s+/usr/bin/env\s+-i\s+"\$QA_SUDO"')


class Sudoers(unittest.TestCase):
    def setUp(self):
        self.text = SUDOERS.read_text()
        self.rules = [l for l in self.text.splitlines() if l.strip() and not l.lstrip().startswith("#")]

    def test_visudo_accepts_the_file(self):
        visudo = shutil.which("visudo") or "/usr/sbin/visudo"
        self.assertTrue(os.path.exists(visudo), "visudo is required for this test")
        subprocess.run([visudo, "-cf", str(SUDOERS)], check=True, capture_output=True)

    def test_qa_operator_may_run_only_the_writer_wrapper_as_root(self):
        user_rules = [l for l in self.rules if not l.startswith("Defaults")]
        self.assertEqual(user_rules, [f"qa-operator ALL=(root) NOPASSWD: {WRAPPER_PATH}"])

    def test_the_dispatcher_calls_the_sudoers_wrapper_path(self):
        # The runtime tests overwrite the dispatcher's constants before running
        # it, so the committed values are checked here: the dispatcher must hand
        # off to the exact wrapper path the sudoers rule grants, or every QA
        # write fails on the runner with both the guard and visudo green.
        user_rules = [l for l in self.rules if not l.startswith("Defaults")]
        wrapper = user_rules[0].split("NOPASSWD: ")[1]
        text = DISPATCHER.read_text()
        self.assertIn(f"QA_OPERATOR_WRITE={wrapper}", text)
        self.assertIn("QA_SUDO=/usr/bin/sudo", text)

    def test_environment_is_reset_and_never_settable(self):
        # env_reset + !setenv + !env_keep: sudo resets the environment, the
        # caller cannot set variables, and the env_keep list is disabled, so
        # sudo forwards no caller variable through env_keep. sudo's built-in
        # env_check set (LANG, LC_*, TERM and friends) is still checked, which
        # is why the dispatcher scrubs its environment before the handoff.
        self.assertIn("Defaults:qa-operator env_reset, !setenv, !env_keep", self.rules)
        defaults = [r for r in self.rules if r.startswith("Defaults")]
        self.assertEqual(defaults, ["Defaults:qa-operator env_reset, !setenv, !env_keep"])
        # No SETENV tag, no wildcards, no broad grant; env_keep may appear only
        # in the negated !env_keep form pinned above.
        self.assertNotRegex("\n".join(self.rules), r"SETENV|\*|\?|ALL\s+ALL|\(ALL")
        self.assertNotRegex("\n".join(self.rules), r"(?<![!])\benv_keep\b")

    def test_the_qa_account_sudoers_file_is_unchanged(self):
        # The writer account gets its own file; the probe account's entry is untouched.
        qa = (FILES / "sudoers-officina-qa").read_text()
        self.assertIn("Defaults:qa env_reset, !setenv", qa)
        self.assertNotIn("qa-operator", qa)


class RoleTasks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
        cls.defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())

    def task(self, name):
        found = [t for t in self.tasks if t.get("name") == name]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def test_qa_operator_account(self):
        user = self.task("Create the unprivileged qa-operator writer account")["ansible.builtin.user"]
        self.assertEqual(user["name"], "{{ qa_operator_user }}")
        self.assertEqual(user["shell"], "/usr/local/sbin/qa-operator-dispatcher")
        self.assertEqual(user["groups"], "")
        self.assertIs(user["append"], False)
        # The dispatcher-only account gets no home directory: a writable home
        # would be state it never needs, and the dispatcher, the sudoers entry
        # and the wrapper are all absolute root-owned paths.
        self.assertIs(user["create_home"], False)
        self.assertEqual(self.defaults["qa_operator_user"], "qa-operator")
        # The sudoers file carries the name literally, so the override assertion pins it.
        a = self.task("Refuse overrides the static QA wrapper files cannot follow")["ansible.builtin.assert"]
        self.assertIn("qa_operator_user == 'qa-operator'", a["that"])

    def test_qa_operator_is_in_no_privileged_group(self):
        # The account task adds it to no group; the role adds it to no other group either.
        for t in self.tasks:
            u = t.get("ansible.builtin.user")
            if u and u.get("name") == "{{ qa_operator_user }}":
                self.assertEqual(u.get("groups", ""), "")
        names = [t.get("name", "") for t in self.tasks]
        self.assertFalse([n for n in names if "qa-operator" in n and "group" in n.lower()])

    def test_dispatcher_installed_root_owned_executable(self):
        c = self.task("Install the qa-operator dispatcher")["ansible.builtin.copy"]
        self.assertEqual(c["src"], "qa-operator-dispatcher")
        self.assertEqual(c["dest"], "/usr/local/sbin/qa-operator-dispatcher")
        self.assertEqual((c["owner"], c["group"], c["mode"]), ("root", "root", "0755"))

    def test_qa_operator_sudoers_installed_validated(self):
        s = self.task("Install the qa-operator sudoers entries")["ansible.builtin.copy"]
        self.assertEqual(s["src"], "sudoers-officina-qa-operator")
        self.assertEqual(s["dest"], "/etc/sudoers.d/officina-qa-operator")
        self.assertEqual((s["owner"], s["group"], s["mode"]), ("root", "root", "0440"))
        self.assertEqual(s["validate"], "visudo -cf %s")

    def test_sudoers_installed_after_the_dispatcher(self):
        names = [t.get("name") for t in self.tasks]
        self.assertLess(
            names.index("Install the qa-operator dispatcher"),
            names.index("Install the qa-operator sudoers entries"),
        )
        # The account's login shell is the dispatcher, so the dispatcher must
        # exist before the account is created: a failed converge then never
        # leaves the account with a missing login shell.
        self.assertLess(
            names.index("Install the qa-operator dispatcher"),
            names.index("Create the unprivileged qa-operator writer account"),
        )

    def test_credential_directory_stays_root_only(self):
        # AC3: /etc/officina-qa (0700 root:root) is enforced by the existing task and
        # the role never places anything qa-operator-readable inside it.
        f = self.task("Restrict the QA credential directory to root")["ansible.builtin.file"]
        self.assertEqual((f["path"], f["state"], f["owner"], f["group"], f["mode"]),
                         ("/etc/officina-qa", "directory", "root", "root", "0700"))
        self.assertNotIn("recurse", f)
        # Every task's every string is scanned, not only the top-level dict
        # args of the file modules: tasks nested in block/rescue/always, argv
        # lists, free-form command strings and any other key would all be
        # skipped by a shallower scan, and any other task touching
        # /etc/officina-qa would weaken the root-only guarantee AC3 relies on.
        def walk(tasks):
            for t in tasks:
                yield t
                for key in ("block", "rescue", "always"):
                    nested = t.get(key)
                    if isinstance(nested, list):
                        yield from walk(nested)

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for v in value.values():
                    yield from strings(v)
            elif isinstance(value, list):
                for v in value:
                    yield from strings(v)

        for t in walk(self.tasks):
            if t.get("name") == "Restrict the QA credential directory to root":
                continue
            for value in strings(t):
                self.assertNotIn("/etc/officina-qa", value, t.get("name"))

    def test_no_task_grants_qa_operator_anything_else(self):
        # No file task, no cron, no key: the only qa-operator artifacts are the
        # dispatcher, the writer wrapper, the sudoers entry and the account itself.
        for t in self.tasks:
            blob = yaml.dump(t)
            if "qa_operator" in blob or "qa-operator" in blob:
                self.assertIn(
                    t.get("name"),
                    (
                        "Refuse overrides the static QA wrapper files cannot follow",
                        "Create the unprivileged qa-operator writer account",
                        "Install the qa-operator dispatcher",
                        "Install the qa-operator writer wrapper",
                        "Install the qa-operator sudoers entries",
                    ),
                    t.get("name"),
                )


if __name__ == "__main__":
    unittest.main()
