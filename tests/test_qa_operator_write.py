#!/usr/bin/env python3
"""OFF-1892: the QA writer wrapper behind the qa-operator dispatcher.

The root-owned wrapper /usr/local/sbin/qa-operator-write is the one program the
qa-operator sudoers entry grants. The dispatcher hands it the validated command
as one argv word per command word; the wrapper scrubs its environment through
the QA wrapper library and validates the command grammar again, stricter than
the dispatcher, refusing everything outside it before any Infisical lookup and
before any request.

These tests run the real wrapper file, directly and through the real dispatcher's
sudo handoff, against stubs that record their host, arguments and stdin, and
check the role task that installs it.

Run with
    python3 -m unittest discover -s tests -v
"""
import json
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
WRITER = FILES / "qa-operator-write"
LIB = FILES / "qa-lib.sh"
DISPATCHER = FILES / "qa-operator-dispatcher"
SUDOERS = FILES / "sudoers-officina-qa-operator"
WRAPPER_PATH = "/usr/local/sbin/qa-operator-write"
LIB_PATH = "/usr/local/lib/officina-qa/qa-lib.sh"
NAME = "qa-operator-write"

# Every allowlisted command with one valid word per argument position.
COMMANDS = [
    ["me"],
    ["cell-create", "small-1", "home"],
    ["cell-create", "small-1", "home", "large"],
    ["cell-retry", "qa-cell-01.dev.example"],
    ["cell-delete-failed", "qa-cell-01.dev.example", "--remove-backups"],
    ["cell-delete-failed", "qa-cell-01.dev.example", "--keep-backups"],
    ["cell-remove", "qa-cell-01.dev.example", "--remove-backups"],
    ["cell-remove", "qa-cell-01.dev.example", "--keep-backups"],
    ["job-resume", "job-42"],
    ["qa-cancel-run", "job-42", "deploy"],
    ["tenant-deprovision", "t-77"],
    ["deprovision-retry", "t-77"],
    # The --env forms, both values.
    ["cell-create", "small-1", "home", "--env", "dev"],
    ["cell-create", "small-1", "home", "large", "--env", "devstage"],
    ["tenant-deprovision", "t-77", "--env", "dev"],
    ["tenant-deprovision", "t-77", "--env", "devstage"],
    ["deprovision-retry", "t-77", "--env", "dev"],
    ["deprovision-retry", "t-77", "--env", "devstage"],
]

# All stubs record their name and arguments. Only request stubs record stdin.
REQUEST_PROGRAMS = ("infisical", "curl", "wget", "jq", "setpriv", "sudo", "ssh", "nc")
BOOTSTRAP = """QA_INFISICAL_HOST=https://example.invalid
QA_INFISICAL_PROJECT_ID=officina
QA_INFISICAL_ENV=dev
QA_INFISICAL_PATH=/qa-operator-write
export QA_INFISICAL_CLIENT_ID='fixture-id'
QA_INFISICAL_CLIENT_SECRET="fixture-secret" # comment
"""
WRITER_KEYS = ["QA_OPERATOR_WRITE_CF_ACCESS_CLIENT_ID", "QA_OPERATOR_WRITE_CF_ACCESS_CLIENT_SECRET"]
PROTECTED = ("fixture-id", "fixture-secret", "fixture-token", "writer-id", "writer-secret")


def replace_constant(text, name, value):
    pattern = re.compile(rf"^{name}=.*$", re.M)
    matches = pattern.findall(text)
    if len(matches) != 1:
        raise AssertionError(f"expected one {name}= line, found {len(matches)}")
    return pattern.sub(lambda _: f"{name}={value}", text)


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise AssertionError(f"expected one {old!r}, found {text.count(old)}")
    return text.replace(old, new)


class WriterCase(unittest.TestCase):
    """The real wrapper and library, wired to recording stubs in a temp tree."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.requests = self.tmp / "requests.log"
        self.requests.touch()
        for name in REQUEST_PROGRAMS:
            self._stub(
                name,
                "#!/bin/bash\n"
                f"{{ printf 'host=%s\\x1f' {name}; printf '%s\\x1f' \"$@\"; "
                "printf 'stdin='; cat; printf '\\n'; } >> "
                f"{self.requests}\n"
                "exit 0\n",
            )
        lib = LIB.read_text()
        self.login_marker = self.tmp / "login-started"
        lib = replace_once(lib, "qa_login() {", f"qa_login() {{\n  : > {self.login_marker}")
        lib = replace_constant(lib, "QA_ENV_FILE", str(self.tmp / "infisical.env"))
        lib = replace_constant(lib, "QA_INFISICAL", str(self.bin / "infisical"))
        lib = replace_constant(lib, "QA_SETPRIV", str(self.bin / "setpriv"))
        lib = replace_constant(lib, "QA_JQ", str(self.bin / "jq"))
        # The stub directory goes first on the wrapper's fixed PATH, so any
        # request program looked up by name reaches a recording stub.
        lib = replace_once(lib, "export PATH=/usr/local/bin:", f"export PATH={self.bin}:/usr/local/bin:")
        (self.tmp / "infisical.env").write_text("QA_INFISICAL_CLIENT_SECRET=never-read\n")
        self.lib = self.tmp / "qa-lib.sh"
        self.lib.write_text(lib)
        self.writer = self.tmp / NAME
        self.bootstrap = self.tmp / "writer-infisical.env"
        self.bootstrap.write_text(BOOTSTRAP)
        self.bootstrap.chmod(0o600)
        text = replace_constant(WRITER.read_text(), "QA_LIB", str(self.lib))
        self.writer.write_text(text.replace("/etc/officina-qa/writer-infisical.env", str(self.bootstrap)))
        self.writer.chmod(0o755)
        self.response = self.tmp / "response.json"
        self.values = dict(zip(WRITER_KEYS, PROTECTED[-2:]))
        self.write_response(self.values)
        # Keep the argv record, but pass jq its original stdin untouched.
        self._stub("jq", "#!/bin/bash\n"
                   f"printf 'host=jq\\x1f%s\\n' \"$*\" >> {self.requests}\n"
                   'exec /usr/bin/jq "$@"\n')
        self._stub("infisical", f"""#!/bin/bash
printf 'host=infisical\\x1f%s\\n' "$*" >> {self.requests}
echo 'fixture-id fixture-secret fixture-token writer-id writer-secret' >&2
case "$1" in
  login)
    [[ $INFISICAL_UNIVERSAL_AUTH_CLIENT_ID == fixture-id &&
       $INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET == fixture-secret ]] || exit 90
    echo fixture-token ;;
  secrets)
    [[ $INFISICAL_TOKEN == fixture-token ]] || exit 91
    cat {self.response} ;;
  *) exit 92 ;;
esac
[[ ! -e {self.tmp}/fail-$1 ]]
""")

    def write_response(self, values):
        self.response.write_text(json.dumps([
            {"secretKey": key, "secretValue": value} for key, value in values.items()
        ]))

    def _stub(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def run_writer(self, *args, env=None):
        base = {"PATH": os.environ["PATH"]}
        base.update(env or {})
        return subprocess.run(
            [str(self.writer), *args],
            input="stdin-probe\n",
            capture_output=True,
            text=True,
            env=base,
            cwd=self.tmp,
            timeout=60,
        )

    def request_log(self):
        return self.requests.read_text()

    def assert_private(self, res):
        for value in PROTECTED:
            for channel in (res.stdout, res.stderr, self.request_log(), *res.args):
                self.assertNotIn(value, channel)
        self.assertNotRegex(self.request_log(), r"host=(?!infisical\x1f|jq\x1f)")

    def assert_refused_result(self, res, args):
        self.assertFalse(self.login_marker.exists(), "grammar refusal reached bootstrap parsing")
        self.assertEqual(res.returncode, 1, f"wrapper did not refuse {args!r}: {res.stderr!r}")
        self.assertEqual(res.stdout, "", f"wrapper printed to stdout for {args!r}")
        self.assertTrue(
            res.stderr.startswith(f"{NAME}: refusing: ") and len(res.stderr.splitlines()) == 1,
            f"stderr is not one refusal line for {args!r}: {res.stderr!r}",
        )
        self.assertEqual(self.request_log(), "", f"a request program ran for {args!r}")

    def assert_refused(self, *args, env=None):
        """Non-zero, one refusal line, and no stub ran: no lookup, no request."""
        self.login_marker.unlink(missing_ok=True)
        self.requests.write_text("")
        res = self.run_writer(*args, env=env)
        self.assert_refused_result(res, args)
        return res

    def assert_accepted_result(self, res, words):
        self.assertTrue(self.login_marker.exists())
        self.assert_private(res)
        self.assertIn("host=infisical\x1flogin ", self.request_log())
        self.assertIn("host=infisical\x1fsecrets --projectId=officina --env=dev --path=/qa-operator-write "
                      "--domain=https://example.invalid/api",
                      self.request_log())
        self.assertNotIn("refusing", res.stderr, f"wrapper refused {words!r}")
        self.assertEqual(res.returncode, 3, f"{words!r}: {res.stderr!r}")
        self.assertEqual(res.stderr, f"{NAME}: {words[0]}: accepted; no request is sent\n")
        self.assertEqual(res.stdout, "")

    def assert_accepted(self, *words, env=None):
        self.requests.write_text("")
        res = self.run_writer(*words, env=env)
        self.assert_accepted_result(res, words)
        return res


class WriterCredentials(WriterCase):
    def assert_failed(self, calls):
        self.requests.write_text("")
        res = self.run_writer("me")
        self.assert_private(res)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(re.findall(r"host=infisical\x1f(\w+)", self.request_log()), calls)
        return res

    def test_missing_owner_read_bit_even_when_readable(self):
        # Model root's successful -r check on a mode-000 file without requiring root.
        self._stub("stat", "#!/bin/bash\necho ----------\n")
        self.assert_failed([])

    def test_absent_unreadable_and_nonregular(self):
        self.bootstrap.chmod(0)
        self.assert_failed([])
        self.bootstrap.unlink()
        self.assert_failed([])
        target = self.tmp / "valid"
        target.write_text(BOOTSTRAP)
        self.bootstrap.symlink_to(target)
        self.assert_failed([])
        self.bootstrap.unlink()
        self.bootstrap.mkdir()
        self.assert_failed([])
        self.bootstrap.rmdir()
        os.mkfifo(self.bootstrap)
        self.assert_failed([])

    def test_malformed_missing_or_empty_assignment(self):
        for bad in ("bad", "X=$(id)", 'X="$HOME"', "X=a\r", "X='unclosed"):
            with self.subTest(bad=bad):
                self.bootstrap.write_text(BOOTSTRAP + bad)
                self.assert_failed([])
        for line in BOOTSTRAP.splitlines():
            for replacement in ("", line.split("=")[0] + "="):
                with self.subTest(line=line, replacement=replacement):
                    self.bootstrap.write_text(BOOTSTRAP.replace(line, replacement))
                    self.assert_failed([])

    def test_login_or_lookup_fails_even_with_output(self):
        for command, calls in (("login", ["login"]), ("secrets", ["login", "secrets"])):
            failure = self.tmp / f"fail-{command}"
            failure.touch()
            self.assert_failed(calls)
            failure.unlink()

    def test_malformed_lookup_suppresses_parser_diagnostics(self):
        self.response.write_text(PROTECTED[-1])
        res = self.assert_failed(["login", "secrets"])
        self.assertEqual(res.stderr, f"{NAME}: reading the writer credentials failed\n")

    def test_either_key_missing_empty_or_containing_controls(self):
        for key in WRITER_KEYS:
            self.write_response({k: v for k, v in self.values.items() if k != key})
            self.assert_failed(["login", "secrets"])
            for value in ("", None, "a\0b", "a\r", "a\n", "a\tb", "\x01a", "a\x1f", "a\x7f"):
                with self.subTest(key=key, value=value):
                    self.write_response({**self.values, key: value})
                    self.assert_failed(["login", "secrets"])


class RecordingStubs(WriterCase):
    """The no-request assertions mean something only if every stub records a call."""

    def test_each_stub_records_its_host_and_arguments(self):
        for name in REQUEST_PROGRAMS:
            with self.subTest(stub=name):
                self.requests.write_text("")
                res = subprocess.run(
                    [str(self.bin / name), "https://example.invalid", "a b"],
                    input="body",
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if name in ("infisical", "jq"):
                    self.assertEqual(self.request_log(), f"host={name}\x1fhttps://example.invalid a b\n")
                    continue
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(
                    self.request_log(),
                    f"host={name}\x1fhttps://example.invalid\x1fa b\x1fstdin=body\n",
                )

    def test_a_call_with_stderr_discarded_is_still_recorded(self):
        # The wiring the refusal tests rely on: a lookup the wrapper would make
        # through the library constant or the fixed PATH reaches a stub even
        # when its stderr is thrown away.
        self.requests.write_text("")
        subprocess.run(
            ["/bin/bash", "-c", f'. "{self.lib}"; qa_clean_env; curl -s x 2>/dev/null; "$QA_INFISICAL" login 2>/dev/null'],
            input="",
            capture_output=True,
            text=True,
            env={},
            timeout=60,
        )
        calls = [l.split("\x1f")[0] for l in self.request_log().splitlines()]
        self.assertEqual(calls, ["host=curl", "host=infisical"])


class WriterAccepts(WriterCase):
    """The allowlisted grammar passes the wrapper's own validation."""

    def test_every_allowlisted_command(self):
        for words in COMMANDS:
            with self.subTest(words=words):
                self.assert_accepted(*words)

    def test_allowlist_boundaries(self):
        # <shape> <jurisdiction> [size] <step>: [a-z0-9][a-z0-9_-]{0,63}
        self.assert_accepted("cell-create", "a" * 64, "b_c-9", "0")
        self.assert_accepted("qa-cancel-run", "J", "s_" + "x" * 62)
        # <host>: [a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?
        self.assert_accepted("cell-retry", "a")
        self.assert_accepted("cell-retry", "a.b.c-d.example-1.internal")
        self.assert_accepted("cell-retry", "a" * 253)
        # <jobId> <tenantId>: [A-Za-z0-9][A-Za-z0-9-]{0,63}
        self.assert_accepted("job-resume", "J" + "-" * 63)
        self.assert_accepted("tenant-deprovision", "T-9z" + "a" * 60)

    def test_flags_in_either_order_after_the_positionals(self):
        self.assert_accepted("cell-create", "small-1", "home", "large", "--env", "dev")
        self.assert_accepted("cell-delete-failed", "h", "--keep-backups")

    def test_caller_environment_cannot_steer_the_wrapper(self):
        # The library re-execs under env -i and clears every exported variable,
        # and bash -p imports no function and reads no BASH_ENV, so none of these
        # change what the wrapper accepts or refuses, or run anything.
        marker = self.tmp / "MARKER"
        hook = self.tmp / "hook.sh"
        hook.write_text(f"touch {marker}\n")
        env = {
            "BASH_ENV": str(hook),
            "ENV": str(hook),
            "IFS": "-",
            "SHELLOPTS": "xtrace",
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "BASH_FUNC_printf%%": f"() {{ touch {marker}; }}",
        }
        self.assert_accepted("cell-create", "small-1", "home", "--env", "dev", env=env)
        self.assert_refused("cell-create", "small-1", "home", "--env", "prod", env=env)
        self.assertFalse(marker.exists(), "the caller's environment ran code in the wrapper")
        self.assertEqual(self.request_log(), "")


class WriterRefuses(WriterCase):
    """AC3: input outside the grammar exits non-zero before any lookup or request."""

    def test_zero_arguments(self):
        self.assert_refused()

    def test_empty_arguments(self):
        for args in (
            [""],
            ["me", ""],
            ["cell-retry", ""],
            ["cell-create", "small-1", ""],
            ["cell-create", "small-1", "home", ""],
            ["cell-create", "small-1", "home", "--env", ""],
            ["cell-remove", "h", ""],
            ["", "me"],
        ):
            with self.subTest(args=args):
                res = self.assert_refused(*args)
                self.assertEqual(res.stderr, f"{NAME}: refusing: empty argument\n")

    def test_unknown_commands(self):
        for command in ("Me", "ME", "cellcreate", "cell_create", "whoami", "rm", "sudo", "help",
                        "cell", "cell-", "create", "deprovision", "-c", "--env", "--help", "-",
                        "me.", "qa-cancel", "JOB-RESUME"):
            with self.subTest(command=command):
                self.assert_refused(command)

    def test_wrong_arity(self):
        for args in (
            ["me", "extra"],
            ["cell-create"],
            ["cell-create", "small-1"],
            ["cell-create", "small-1", "home", "large", "extra"],
            ["cell-retry"],
            ["cell-retry", "a", "b"],
            ["cell-delete-failed"],
            ["cell-delete-failed", "h", "x", "--keep-backups"],
            ["cell-remove", "--keep-backups"],
            ["job-resume"],
            ["job-resume", "j", "extra"],
            ["qa-cancel-run", "j"],
            ["qa-cancel-run", "j", "deploy", "extra"],
            ["tenant-deprovision"],
            ["tenant-deprovision", "t", "extra"],
            ["deprovision-retry"],
            ["deprovision-retry", "t", "extra", "--env", "dev"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_arity_refusals_name_the_fault(self):
        res = self.assert_refused("cell-retry", "a", "b")
        self.assertEqual(res.stderr, f"{NAME}: refusing: cell-retry: too many arguments\n")
        res = self.assert_refused("qa-cancel-run", "j")
        self.assertEqual(res.stderr, f"{NAME}: refusing: qa-cancel-run: too few arguments\n")

    def test_positional_arguments_starting_with_a_dash(self):
        for args in (
            ["cell-create", "-small", "home"],
            ["cell-create", "small-1", "-home"],
            ["cell-create", "small-1", "home", "-large"],
            ["cell-retry", "-a"],
            ["cell-retry", "-"],
            ["cell-remove", "-h", "--keep-backups"],
            ["job-resume", "-j"],
            ["qa-cancel-run", "j", "-deploy"],
            ["tenant-deprovision", "-t"],
            ["deprovision-retry", "--t"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_unknown_duplicate_and_conflicting_flags(self):
        for args in (
            # unknown
            ["cell-create", "small-1", "home", "--force"],
            ["cell-create", "small-1", "home", "-e", "dev"],
            ["cell-create", "small-1", "home", "--ENV", "dev"],
            ["cell-remove", "h", "--keep-backup"],
            ["cell-remove", "h", "--keep-backups", "-v"],
            # duplicate
            ["cell-create", "small-1", "home", "--env", "dev", "--env", "dev"],
            ["tenant-deprovision", "t", "--env", "dev", "--env", "devstage"],
            ["cell-remove", "h", "--keep-backups", "--keep-backups"],
            ["cell-delete-failed", "h", "--remove-backups", "--remove-backups"],
            # conflicting
            ["cell-remove", "h", "--keep-backups", "--remove-backups"],
            ["cell-delete-failed", "h", "--remove-backups", "--keep-backups"],
            # a flag before the positionals, or a positional after a flag
            ["cell-create", "--env", "dev", "small-1", "home"],
            ["cell-create", "small-1", "--env", "dev", "home"],
            ["cell-create", "small-1", "home", "--env", "dev", "large"],
            ["cell-remove", "--keep-backups", "h"],
            ["tenant-deprovision", "--env", "dev", "t"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_env_on_a_command_that_does_not_take_it(self):
        for args in (
            ["me", "--env", "dev"],
            ["cell-retry", "h", "--env", "dev"],
            ["cell-delete-failed", "h", "--keep-backups", "--env", "dev"],
            ["cell-remove", "h", "--env", "dev", "--keep-backups"],
            ["job-resume", "j", "--env", "dev"],
            ["qa-cancel-run", "j", "deploy", "--env", "devstage"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_backup_flags_on_a_command_that_does_not_take_them(self):
        for args in (
            ["me", "--keep-backups"],
            ["cell-retry", "h", "--remove-backups"],
            ["cell-create", "small-1", "home", "--keep-backups"],
            ["tenant-deprovision", "t", "--remove-backups"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_env_values_other_than_dev_and_devstage(self):
        for value in ("prod", "stage", "DEV", "Dev", "devstage2", "dev-stage", "production", "d",
                      "--env", "--keep-backups", "-dev"):
            for command in (["cell-create", "small-1", "home"], ["tenant-deprovision", "t"],
                            ["deprovision-retry", "t"]):
                with self.subTest(command=command[0], value=value):
                    self.assert_refused(*command, "--env", value)

    def test_env_without_its_value(self):
        for args in (
            ["cell-create", "small-1", "home", "--env"],
            ["cell-create", "small-1", "home", "large", "--env"],
            ["tenant-deprovision", "t", "--env"],
            ["deprovision-retry", "t", "--env"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_env_value_written_as_one_word(self):
        for args in (
            ["cell-create", "small-1", "home", "--env=dev"],
            ["tenant-deprovision", "t", "--env=devstage"],
            ["deprovision-retry", "t", "--env=dev"],
            ["cell-create", "small-1", "home", "--env", "=dev"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_missing_backup_flag(self):
        self.assert_refused("cell-delete-failed", "qa-cell-01.dev.example")
        self.assert_refused("cell-remove", "qa-cell-01.dev.example")

    def test_characters_outside_every_allowlist(self):
        # Shell metacharacters, quotes, backslashes, path characters, whitespace,
        # control and non-ASCII characters, each placed in every argument kind.
        bad = [
            ";", "|", "&", "$", "`", ">", "<", "(", ")", "{", "}", "[", "]", "*", "?", "!",
            "~", "^", "%", "=", ",", ":", "@", "+", "'", '"', "\\", "/", "#",
            " ", "\t", "\n", "\r", "\x0b", "\x0c", "\x01", "\x1b", "\x1f", "\x7f",
            "é", " ", "‐", "－", "ａ", "а",
        ]
        templates = [
            lambda c: ["me" + c],
            lambda c: [c + "me"],
            lambda c: ["cell-create", "small" + c + "1", "home"],
            lambda c: ["cell-create", "small-1", "ho" + c + "me"],
            lambda c: ["cell-create", "small-1", "home", "lar" + c + "ge"],
            lambda c: ["cell-retry", "qa-cell" + c + "01.dev.example"],
            lambda c: ["cell-retry", "qa-cell-01.dev.example" + c],
            lambda c: ["job-resume", "job" + c + "42"],
            lambda c: ["qa-cancel-run", "job-42", "dep" + c + "loy"],
            lambda c: ["tenant-deprovision", "t" + c + "77"],
            lambda c: ["deprovision-retry", "t-77", "--env", "dev" + c],
            lambda c: ["cell-remove", "h", "--keep-backups" + c],
        ]
        for c in bad:
            for make in templates:
                args = make(c)
                with self.subTest(args=args):
                    self.assert_refused(*args)

    def test_path_traversal_and_path_words(self):
        for args in (
            ["cell-retry", "a..b"],
            ["cell-retry", ".."],
            ["cell-retry", "a.."],
            ["cell-create", "small..1", "home"],
            ["job-resume", ".."],
            ["/usr/bin/id"],
            ["../etc/passwd"],
            ["cell-retry", "../etc/passwd"],
            ["job-resume", "a/b"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_arguments_outside_their_character_allowlists(self):
        for args in (
            # <shape> <jurisdiction> [size] <step>: [a-z0-9][a-z0-9_-]{0,63}
            ["cell-create", "Small-1", "home"],
            ["cell-create", "small.1", "home"],
            ["cell-create", "_small", "home"],
            ["cell-create", "small-1", "_home"],
            ["cell-create", "small-1", "home", "_large"],
            ["cell-create", "small-1", "HOME"],
            ["cell-create", "small-1", "home", "Large"],
            ["cell-create", "a" * 65, "home"],
            ["cell-create", "small-1", "h" * 65],
            ["cell-create", "small-1", "home", "l" * 65],
            ["qa-cancel-run", "job-42", "Deploy"],
            ["qa-cancel-run", "job-42", "_deploy"],
            ["qa-cancel-run", "job-42", "de.ploy"],
            ["qa-cancel-run", "job-42", "s" * 65],
            # <host>: [a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?
            ["cell-retry", "QA-CELL-01.dev.example"],
            ["cell-retry", "qa_cell_01.dev.example"],
            ["cell-retry", "a."],
            ["cell-retry", ".a"],
            ["cell-retry", "a-"],
            ["cell-retry", "a" * 254],
            ["cell-delete-failed", "QA-CELL-01.dev.example", "--keep-backups"],
            ["cell-remove", "qa_cell.dev.example", "--remove-backups"],
            # <jobId> <tenantId>: [A-Za-z0-9][A-Za-z0-9-]{0,63}
            ["job-resume", "job_42"],
            ["job-resume", "job.42"],
            ["job-resume", "j" * 65],
            ["qa-cancel-run", "job_42", "deploy"],
            ["tenant-deprovision", "t_77"],
            ["tenant-deprovision", "t.77"],
            ["tenant-deprovision", "t" * 65],
            ["deprovision-retry", "t.77", "--env", "dev"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)


class WriterThroughTheDispatcher(WriterCase):
    """The dispatcher's sudo handoff form reaches the wrapper and matches its contract."""

    def setUp(self):
        super().setUp()
        # A stand-in for sudo: it checks the dispatcher's exact handoff form and
        # then execs the command with an empty environment, as env_reset does.
        self.handoffs = self.tmp / "handoff.log"
        self.handoffs.touch()
        self.sudo = self.tmp / "handoff-sudo"
        self.sudo.write_text(
            "#!/bin/bash\n"
            f"printf '%s\\x1f' \"$@\" >> {self.handoffs}; printf '\\n' >> {self.handoffs}\n"
            '[ "$1" = --non-interactive ] && [ "$2" = -u ] && [ "$3" = root ] && [ "$4" = -- ] || exit 99\n'
            "shift 4\n"
            'exec /usr/bin/env -i "$@"\n'
        )
        self.sudo.chmod(0o755)
        text = replace_constant(DISPATCHER.read_text(), "QA_SUDO", str(self.sudo))
        text = replace_constant(text, "QA_OPERATOR_WRITE", str(self.writer))
        self.dispatcher = self.tmp / "qa-operator-dispatcher"
        self.dispatcher.write_text(text)
        self.dispatcher.chmod(0o755)

    def run_dispatcher(self, command):
        self.handoffs.write_text("")
        self.requests.write_text("")
        return subprocess.run(
            [str(self.dispatcher), "-c", command],
            input="stdin-probe\n",
            capture_output=True,
            text=True,
            env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
            cwd=self.tmp,
            timeout=60,
        )

    def handoff_calls(self):
        return [line.split("\x1f")[:-1] for line in self.handoffs.read_text().splitlines()]

    def test_every_dispatcher_command_is_accepted_word_for_word(self):
        for words in COMMANDS:
            with self.subTest(words=words):
                res = self.run_dispatcher(" ".join(words))
                self.assertEqual(
                    self.handoff_calls(),
                    [["--non-interactive", "-u", "root", "--", str(self.writer), *words]],
                )
                self.assert_accepted_result(res, words)

    def test_words_the_dispatcher_passes_but_the_wrapper_refuses(self):
        # The dispatcher's slug class allows a leading underscore; the wrapper's
        # allowlist does not. The handoff happens and the wrapper still refuses.
        for command in (
            "cell-create _small home",
            "cell-create small-1 _home",
            "cell-create small-1 home _large",
            "qa-cancel-run job-42 _deploy",
        ):
            with self.subTest(command=command):
                res = self.run_dispatcher(command)
                self.assertEqual(len(self.handoff_calls()), 1, res.stderr)
                self.assert_refused_result(res, command)

    def test_dispatcher_refusals_never_reach_the_wrapper(self):
        for command in ("me;id", "cell-create small-1 home --env prod", "cell-remove h",
                        "cell-create small-1 home --env=dev", ""):
            with self.subTest(command=command):
                res = self.run_dispatcher(command)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(self.handoff_calls(), [])
                self.assertEqual(self.request_log(), "")


class WriterSource(unittest.TestCase):
    def setUp(self):
        self.text = WRITER.read_text()
        self.code = "\n".join(
            line for line in self.text.splitlines() if not line.lstrip().startswith("#")
        )

    def test_wrapper_parses(self):
        subprocess.run(["bash", "-n", str(WRITER)], check=True)

    def test_wrapper_runs_bash_in_privileged_mode(self):
        self.assertEqual(self.text.splitlines()[0], "#!/bin/bash -p")

    def test_wrapper_scrubs_its_environment_through_the_installed_library_first(self):
        # The library's top level re-execs under env -i and clears every exported
        # variable; it must be the first thing the wrapper runs, from the path the
        # role installs it to, followed by the fixed environment.
        lines = [l for l in self.code.splitlines() if l.strip()]
        self.assertEqual(lines[0], f"QA_LIB={LIB_PATH}")
        self.assertEqual(lines[1], '. "$QA_LIB" || exit 1')
        self.assertEqual(lines[2], "qa_clean_env")

    def test_wrapper_never_uses_eval_or_a_shell(self):
        self.assertNotRegex(self.code, r"\beval\b")
        self.assertNotRegex(self.code, r"(?m)^\s*(bash|sh|zsh|dash|ksh)\b")
        self.assertNotRegex(self.code, r"\bsource\b")

    def test_sudoers_grants_the_path_the_role_installs(self):
        rules = [
            l for l in SUDOERS.read_text().splitlines()
            if l.strip() and not l.lstrip().startswith("#") and not l.startswith("Defaults")
        ]
        self.assertEqual(rules, [f"qa-operator ALL=(root) NOPASSWD: {WRAPPER_PATH}"])


class RoleInstallsTheWrapper(unittest.TestCase):
    """AC2: the role installs the wrapper root-owned at the sudoers path."""

    @classmethod
    def setUpClass(cls):
        cls.tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
        cls.names = [t.get("name") for t in cls.tasks]

    def task(self, name):
        found = [t for t in self.tasks if t.get("name") == name]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def test_install_task_path_owner_and_mode(self):
        t = self.task("Install the qa-operator writer wrapper")
        self.assertEqual(set(t), {"name", "ansible.builtin.copy"})
        c = t["ansible.builtin.copy"]
        self.assertEqual(
            c,
            {
                "src": "qa-operator-write",
                "dest": WRAPPER_PATH,
                "owner": "root",
                "group": "root",
                "mode": "0755",
            },
        )
        # 0755: executable by root, not writable by group or others.
        mode = int(c["mode"], 8)
        self.assertTrue(mode & 0o100)
        self.assertEqual(mode & 0o022, 0)

    def test_the_wrapper_is_the_only_task_that_installs_to_its_path(self):
        hits = [t.get("name") for t in self.tasks if WRAPPER_PATH in yaml.dump(t)]
        self.assertEqual(hits, ["Install the qa-operator writer wrapper"])

    def test_installed_after_its_library_and_before_the_sudoers_entry(self):
        i = self.names.index("Install the qa-operator writer wrapper")
        self.assertLess(self.names.index("Install the QA wrapper library"), i)
        self.assertLess(i, self.names.index("Install the qa-operator sudoers entries"))

    def test_library_task_installs_the_path_the_wrapper_sources(self):
        c = self.task("Install the QA wrapper library")["ansible.builtin.copy"]
        self.assertEqual(c["dest"], LIB_PATH)


if __name__ == "__main__":
    unittest.main()
