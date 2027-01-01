#!/usr/bin/env python3
"""OFF-1698: the QA runner's unprivileged `qa` probe account and its root-owned read-only wrappers.

QA probes run as `qa`, which reaches root only through four wrappers in /usr/local/sbin:
`qa-run <probe> [args]`, `qa-canary`, `qa-names` and `qa-digest <KEY>...`.
These tests cover the exported key set, the dropped variables, the sudoers entries
(including `visudo -cf`), file modes, group membership, and the shell syntax of each
wrapper. The wrappers run for real against stub `infisical` and `setpriv` binaries,
with every secret value checked against their argv logs and output.

Run with
    python3 -m unittest discover -s tests -v
"""
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROLE = pathlib.Path(__file__).resolve().parent.parent / "roles" / "qa-runner"
FILES = ROLE / "files"
WRAPPERS = ("qa-run", "qa-canary", "qa-names", "qa-digest")
LIB = FILES / "qa-lib.sh"
SUDOERS = FILES / "sudoers-officina-qa"

# The documented /qa read-only key set (officina docs/qa-automation.md).
LISTED_KEYS = {
    "QA_TEST_CUSTOMER_EMAIL",
    "QA_TEST_CUSTOMER_PASSWORD",
    "QA_OPERATOR_CF_ACCESS_CLIENT_ID",
    "QA_OPERATOR_CF_ACCESS_CLIENT_SECRET",
    "QA_MARKETING_CF_ACCESS_CLIENT_ID",
    "QA_MARKETING_CF_ACCESS_CLIENT_SECRET",
    "QA_PADDLE_SANDBOX_API_KEY",
    "QA_GH_TOKEN",
    "QA_LINEAR_API_KEY",
    "QA_GRAFANA_SA_TOKEN",
    "QA_GRAFANA_URL",
}
# Non-secret variables the probe environment may carry besides the listed keys.
PROBE_BASE_ENV = {"PATH", "HOME", "LANG", "USER", "LOGNAME", "SHELL", "PLAYWRIGHT_BROWSERS_PATH"}
# Variables bash itself may export into a child (never a secret).
BASH_AUTO_ENV = {"PWD", "OLDPWD", "SHLVL", "_"}

CLIENT_SECRET = "fake-bootstrap-client-secret-7f3a"
ACCESS_TOKEN = "fake-infisical-access-token-91bd"
# /qa as the stub serves it: every listed key but QA_GRAFANA_URL (absent on the live runner),
# plus a key outside the listed set, which must never reach a probe.
SECRETS = {k: f"value-of-{k.lower()}-c0ffee" for k in LISTED_KEYS - {"QA_GRAFANA_URL"}}
# A value that would run a command or split words if anything evaluated it.
SECRETS["QA_TEST_CUSTOMER_PASSWORD"] = "p@ss w=rd\n$(touch MARKER)`touch MARKER` \"'; x"
SECRETS["QA_NOT_LISTED_SECRET"] = "value-of-unlisted-key-badd00d"
SECRET_VALUES = [CLIENT_SECRET, ACCESS_TOKEN] + list(SECRETS.values())


def digest(value):
    """The wrapper's digest: the first 12 hex chars of SHA-256 over the value plus one newline."""
    return hashlib.sha256((value + "\n").encode()).hexdigest()[:12]


def replace_constant(text, name, value):
    pattern = re.compile(rf"^{name}=.*$", re.M)
    matches = pattern.findall(text)
    if len(matches) != 1:
        raise AssertionError(f"expected one {name}= line, found {len(matches)}")
    return pattern.sub(lambda _: f"{name}={value}", text)


class Harness:
    """A copy of the wrappers wired to stub infisical/setpriv/canary in a temp tree."""

    def __init__(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "argv.log"
        self.log.touch()
        self.envfile = self.tmp / "infisical.env"
        self.envfile.write_text(
            "QA_INFISICAL_HOST=https://infisical.example\n"
            "QA_INFISICAL_PROJECT_ID=proj-123\n"
            "QA_INFISICAL_ENV=dev\n"
            "QA_INFISICAL_PATH=/qa\n"
            "QA_INFISICAL_CLIENT_ID=client-id-abc\n"
            f"QA_INFISICAL_CLIENT_SECRET={CLIENT_SECRET}\n"
        )
        self.secrets_json = self.tmp / "secrets.json"
        self.secrets_json.write_text(
            json.dumps([{"secretKey": k, "secretValue": v} for k, v in sorted(SECRETS.items())])
        )
        self._stub(
            "infisical",
            f"""#!/bin/bash
printf '%s\\x1f' infisical "$@" >> {self.log}; printf '\\n' >> {self.log}
[ -e {self.tmp}/fail-login ] && [ "$1" = login ] && exit 1
case "$1" in
  login)
    [ "$INFISICAL_UNIVERSAL_AUTH_CLIENT_ID" = client-id-abc ] || exit 2
    [ "$INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET" = '{CLIENT_SECRET}' ] || exit 2
    printf '%s\\n' '{ACCESS_TOKEN}' ;;
  secrets)
    [ "$INFISICAL_TOKEN" = '{ACCESS_TOKEN}' ] || exit 3
    [ -e {self.tmp}/during-fetch.sh ] && bash {self.tmp}/during-fetch.sh
    cat {self.secrets_json} ;;
  *) exit 4 ;;
esac
""",
        )
        self._stub(
            "setpriv",
            f"""#!/bin/bash
printf '%s\\x1f' setpriv "$@" >> {self.log}; printf '\\n' >> {self.log}
pwd -P > {self.tmp}/setpriv-cwd
while [ "$#" -gt 0 ] && [ "$1" != -- ]; do
  case "$1" in
    --reuid=*|--regid=*|--init-groups|--no-new-privs|--inh-caps=*|--bounding-set=*) shift ;;
    *) echo "setpriv: unrecognized option '$1'" >&2; exit 1 ;;
  esac
done
shift
exec "$@"
""",
        )
        self._stub(
            "canary",
            f"""#!/bin/bash
printf '%s\\x1f' canary "$@" >> {self.log}; printf '\\n' >> {self.log}
python3 -c 'import json,os,sys; json.dump(dict(os.environ), open(sys.argv[1], "w"))' {self.tmp}/canary-env.json
echo CANARY-RAN
""",
        )
        self.probe = self._stub(
            "probe",
            """#!/usr/bin/python3
import json, os, sys
json.dump({"env": dict(os.environ), "argv": sys.argv[1:], "cwd": os.getcwd()}, open(sys.argv[1], "w"))
""",
        )
        lib = LIB.read_text()
        lib = replace_constant(lib, "QA_ENV_FILE", str(self.envfile))
        lib = replace_constant(lib, "QA_INFISICAL", str(self.bin / "infisical"))
        lib = replace_constant(lib, "QA_SETPRIV", str(self.bin / "setpriv"))
        lib = replace_constant(lib, "QA_CANARY", str(self.bin / "canary"))
        self.lib = self.tmp / "qa-lib.sh"
        self.lib.write_text(lib)
        self.wrappers = {}
        for name in WRAPPERS:
            text = replace_constant((FILES / name).read_text(), "QA_LIB", str(self.lib))
            path = self.tmp / name
            path.write_text(text)
            path.chmod(0o755)
            self.wrappers[name] = path

    def _stub(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def run(self, name, *args, env=None, cwd=None):
        base = {"PATH": os.environ["PATH"]}
        base.update(env or {})
        return subprocess.run(
            [str(self.wrappers[name]), *args],
            capture_output=True,
            text=True,
            env=base,
            cwd=cwd or self.tmp,
            timeout=60,
        )

    def calls(self):
        return [line.split("\x1f")[:-1] for line in self.log.read_text().splitlines()]

    def reset_calls(self):
        self.log.write_text("")

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class WrapperCase(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.cleanup)

    def assert_no_secret_leak(self, *texts):
        """No secret value in any stub's argv, nor in the given wrapper output."""
        argv = self.h.log.read_text()
        for value in SECRET_VALUES:
            for chunk in value.splitlines():
                if len(chunk) >= 8:
                    self.assertNotIn(chunk, argv, "secret value on a process command line")
                    for text in texts:
                        self.assertNotIn(chunk, text, "secret value in wrapper output")
        self.assertFalse((self.h.tmp / "MARKER").exists(), "a secret value was evaluated")


class WrapperSyntax(unittest.TestCase):
    def test_each_wrapper_and_the_library_parse(self):
        for path in [FILES / n for n in WRAPPERS] + [LIB, FILES / "qa-canary.sh"]:
            with self.subTest(path=path.name):
                subprocess.run(["bash", "-n", str(path)], check=True)

    def test_wrappers_run_bash_in_privileged_mode(self):
        """-p: bash ignores BASH_ENV, ENV, SHELLOPTS and exported functions from the caller."""
        for name in WRAPPERS:
            with self.subTest(wrapper=name):
                self.assertEqual((FILES / name).read_text().splitlines()[0], "#!/bin/bash -p")

    def test_library_key_list_is_the_documented_set(self):
        m = re.search(r"^QA_KEYS=\(([^)]*)\)", LIB.read_text(), re.M)
        self.assertIsNotNone(m)
        self.assertEqual(set(m.group(1).split()), LISTED_KEYS)
        self.assertEqual(len(m.group(1).split()), len(LISTED_KEYS))


class QaRun(WrapperCase):
    def run_probe(self, *extra, env=None):
        out = self.h.tmp / "probe.json"
        res = self.h.run("qa-run", str(self.h.probe), str(out), *extra, env=env)
        return res, (json.loads(out.read_text()) if out.exists() else None)

    def test_probe_gets_only_the_listed_keys_present_in_qa(self):
        res, seen = self.run_probe("--flag", "two words")
        self.assertEqual(res.returncode, 0, res.stderr)
        env = seen["env"]
        secret_keys = {k for k in env if k.startswith("QA_")}
        self.assertEqual(secret_keys, set(SECRETS) & LISTED_KEYS)
        for k in secret_keys:
            self.assertEqual(env[k], SECRETS[k])
        self.assertLessEqual(set(env) - secret_keys, PROBE_BASE_ENV | BASH_AUTO_ENV)
        self.assertEqual(seen["argv"][1:], ["--flag", "two words"])
        self.assertEqual(res.stdout, "")
        self.assert_no_secret_leak(res.stdout, res.stderr)

    def test_probe_identity_and_privilege_drop(self):
        res, seen = self.run_probe()
        self.assertEqual(res.returncode, 0, res.stderr)
        env = seen["env"]
        self.assertEqual((env["USER"], env["LOGNAME"], env["HOME"]), ("qa", "qa", "/home/qa"))
        self.assertEqual(env["PLAYWRIGHT_BROWSERS_PATH"], "/opt/ms-playwright")
        setpriv = [c for c in self.h.calls() if c[0] == "setpriv"]
        self.assertEqual(len(setpriv), 1)
        args = setpriv[0][1:]
        sep = args.index("--")
        self.assertEqual(
            args[:sep],
            ["--reuid=qa", "--regid=qa", "--init-groups", "--no-new-privs", "--inh-caps=-all", "--bounding-set=-all"],
        )
        # The directory change happens after the drop, as qa, so the kernel checks qa's permissions.
        self.assertEqual(args[sep + 1:sep + 7], [
            "/bin/bash", "--noprofile", "--norc", "-c",
            'cd -- "$1" || exit 1; shift; exec -- "$@"', "qa-exec",
        ])
        self.assertEqual(args[sep + 7:sep + 9], [str(self.h.tmp), str(self.h.probe)])
        self.assertEqual((self.h.tmp / "setpriv-cwd").read_text().strip(), "/")

    def test_an_argument_with_an_equals_sign_is_never_an_assignment(self):
        """A probe path or a bare NAME=VALUE is a command name, never env's NAME=VALUE (no env dump)."""
        for argv in (["QA_X=1"], ["./probe_env=dev.sh", "--check"]):
            with self.subTest(argv=argv):
                res = self.h.run("qa-run", *argv)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(res.stdout, "")
                self.assert_no_secret_leak(res.stdout, res.stderr)
        named = self.h.tmp / "probe_env=dev"
        shutil.copy(self.h.probe, named)
        out = self.h.tmp / "probe.json"
        res = self.h.run("qa-run", str(named), str(out))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out.read_text())["argv"], [str(out)])

    def test_infisical_credentials_are_dropped(self):
        res, seen = self.run_probe()
        self.assertEqual(res.returncode, 0, res.stderr)
        for k in seen["env"]:
            self.assertFalse(k.startswith("INFISICAL"), k)
            self.assertFalse(k.startswith("QA_INFISICAL"), k)

    def test_caller_environment_is_ignored(self):
        evil = self.h.tmp / "evil.env"
        evil.write_text("QA_INFISICAL_CLIENT_SECRET=attacker\n")
        hook = self.h.tmp / "hook.sh"
        hook.write_text(f"touch {self.h.tmp}/HOOK\n")
        res, seen = self.run_probe(
            env={
                "QA_INFISICAL_ENV_FILE": str(evil),
                "INFISICAL_TOKEN": "caller-token",
                "INFISICAL_API_URL": "https://attacker.example",
                "BASH_ENV": str(hook),
                "ENV": str(hook),
                "SHELLOPTS": "xtrace",
                # pwd is called by qa-run itself, so an imported function would run.
                "BASH_FUNC_pwd%%": f"() {{ touch {self.h.tmp}/HOOK; builtin pwd \"$@\"; }}",
                "LD_PRELOAD": "/nonexistent.so",
                "HOME": "/tmp",
                "QA_GH_TOKEN": "caller-supplied",
                # Names the wrappers themselves use: exported by the caller, they must neither
                # steer the wrapper nor be wiped from under it.
                "QA_ENV_FILE": str(evil),
                "QA_USER": "root",
                "QA_HOME": "/root",
                "QA_KEYS": "QA_NOT_LISTED_SECRET",
                "QA_PLAYWRIGHT_BROWSERS_PATH": "/tmp/evil",
                "QA_SETPRIV": "/bin/true",
                "caller_dir": "/root",
                "IFS": ":",
                "v": "injected",
                "QA__name": "injected",
            }
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        # Only the loader's own LD_PRELOAD notice may appear (sudo's env_reset strips it on the box):
        # no xtrace line, no hook output, no error from clearing the environment.
        stray = [l for l in res.stderr.splitlines() if "LD_PRELOAD" not in l]
        self.assertEqual(stray, [], "output caused by the caller's environment")
        self.assert_no_secret_leak(res.stdout, res.stderr)
        self.assertFalse((self.h.tmp / "HOOK").exists())
        env = seen["env"]
        for k in ("QA_INFISICAL_ENV_FILE", "INFISICAL_TOKEN", "INFISICAL_API_URL", "BASH_ENV", "ENV", "LD_PRELOAD",
                  "QA_ENV_FILE", "QA_USER", "QA_HOME", "QA_KEYS", "QA_PLAYWRIGHT_BROWSERS_PATH", "QA_SETPRIV",
                  "caller_dir", "IFS", "v", "QA__name", "SHELLOPTS"):
            self.assertNotIn(k, env)
        self.assertEqual(env["QA_GH_TOKEN"], SECRETS["QA_GH_TOKEN"])
        self.assertEqual((env["HOME"], env["USER"]), ("/home/qa", "qa"))
        self.assertEqual(env["PLAYWRIGHT_BROWSERS_PATH"], "/opt/ms-playwright")
        self.assertEqual(seen["cwd"], str(self.h.tmp))
        args = [c for c in self.h.calls() if c[0] == "setpriv"][0]
        self.assertIn("--reuid=qa", args)

    def test_login_failure_runs_no_probe(self):
        (self.h.tmp / "fail-login").touch()
        res, seen = self.run_probe()
        self.assertNotEqual(res.returncode, 0)
        self.assertIsNone(seen)
        self.assertEqual([c for c in self.h.calls() if c[0] == "setpriv"], [])
        self.assert_no_secret_leak(res.stdout, res.stderr)

    def test_root_never_follows_a_directory_swapped_during_the_fetch(self):
        work = self.h.tmp / "work"
        work.mkdir()
        target = self.h.tmp / "root-only"
        target.mkdir()
        (self.h.tmp / "during-fetch.sh").write_text(
            f"rmdir {shlex.quote(str(work))} && ln -s {shlex.quote(str(target))} {shlex.quote(str(work))}\n")
        out = self.h.tmp / "probe.json"
        res = self.h.run("qa-run", str(self.h.probe), str(out), cwd=work)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(work.is_symlink(), "the swap hook did not run")
        self.assertEqual((self.h.tmp / "setpriv-cwd").read_text().strip(), "/")
        args = [c for c in self.h.calls() if c[0] == "setpriv"][0]
        self.assertEqual(args[args.index("qa-exec") + 1], str(work))

    def test_only_unlisted_keys_is_refused(self):
        self.h.secrets_json.write_text(json.dumps([{"secretKey": "QA_NOT_LISTED_SECRET", "secretValue": "x" * 12}]))
        res, seen = self.run_probe()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("no listed QA key was found", res.stderr)
        self.assertIsNone(seen)
        self.assertEqual([c for c in self.h.calls() if c[0] == "setpriv"], [])

    def test_malformed_responses_fail_closed(self):
        payloads = {
            "non-object element": [{"secretKey": "QA_GH_TOKEN", "secretValue": "ok-token-1234"}, "not-an-object",
                                   {"secretKey": "QA_LINEAR_API_KEY", "secretValue": "dropped-token-1234"}],
            "embedded NUL": [{"secretKey": "QA_GH_TOKEN", "secretValue": "trunc\u0000QA_LINEAR_API_KEY\u0000spoofed"}],
            "null value": [{"secretKey": "QA_GH_TOKEN", "secretValue": None}],
            "missing value": [{"secretKey": "QA_LINEAR_API_KEY"}],
            "non-string key": [{"secretKey": 7, "secretValue": "v-1234567890"}],
            "empty key": [{"secretKey": "QA_GH_TOKEN", "secretValue": "ok-token-1234"},
                          {"secretKey": "", "secretValue": "v-1234567890"}],
            "duplicate key": [{"secretKey": "QA_GH_TOKEN", "secretValue": "first-token-1234"},
                              {"secretKey": "QA_GH_TOKEN", "secretValue": "second-token-1234"}],
        }
        raw = {label: json.dumps(p) for label, p in payloads.items()}
        # Several documents: a valid one last must not hide an invalid one before it.
        raw["invalid then valid document"] = (
            json.dumps([{"secretKey": "QA_GH_TOKEN", "secretValue": "trunc\u0000QA_LINEAR_API_KEY\u0000spoofed"}]) + " []")
        raw["two valid documents"] = (
            json.dumps([{"secretKey": "QA_GH_TOKEN", "secretValue": "first-token-1234"}]) + "\n"
            + json.dumps([{"secretKey": "QA_GH_TOKEN", "secretValue": "second-token-1234"}]))
        out = self.h.tmp / "probe.json"
        for label, text in raw.items():
            self.h.secrets_json.write_text(text)
            for wrapper, args in (("qa-run", (str(self.h.probe), str(out))), ("qa-names", ()), ("qa-digest", ("QA_GH_TOKEN",))):
                with self.subTest(payload=label, wrapper=wrapper):
                    res = self.h.run(wrapper, *args)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("unexpected Infisical response", res.stderr)
                    self.assertEqual(res.stdout, "")
                    self.assertFalse(out.exists())

    def test_no_probe_is_refused(self):
        res = self.h.run("qa-run")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.h.calls(), [])

    def test_infisical_gets_credentials_by_environment_only(self):
        res, _ = self.run_probe()
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = [c for c in self.h.calls() if c[0] == "infisical"]
        self.assertEqual([c[1] for c in calls], ["login", "secrets"])
        self.assertIn("--domain=https://infisical.example/api", calls[0])
        self.assertIn("--path=/qa", calls[1])
        self.assertIn("--projectId=proj-123", calls[1])
        self.assert_no_secret_leak(res.stdout, res.stderr)

    def test_credential_file_in_shell_assignment_forms(self):
        """The wrappers read the allowlisted assignment forms exactly as the canary's `. infisical.env` does."""
        self.h.envfile.write_text(
            "# QA bootstrap credential\n"
            "\n"
            'export QA_INFISICAL_HOST="https://infisical.example"\n'
            "  QA_INFISICAL_PROJECT_ID='proj-123'  # project\n"
            "QA_INFISICAL_ENV=dev # tier\n"
            "export   QA_INFISICAL_PATH=/qa\n"
            'QA_INFISICAL_CLIENT_ID="client-id-abc" # identity\n'
            f"QA_INFISICAL_CLIENT_SECRET='{CLIENT_SECRET}'\n"
        )
        sourced = subprocess.run(
            ["/bin/bash", "-c", 'set -a; . "$1"; printf "%s\\n" "$QA_INFISICAL_HOST" "$QA_INFISICAL_PROJECT_ID" '
             '"$QA_INFISICAL_ENV" "$QA_INFISICAL_PATH" "$QA_INFISICAL_CLIENT_ID"', "_", str(self.h.envfile)],
            capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, check=True)
        self.assertEqual(sourced.stdout.split(), ["https://infisical.example", "proj-123", "dev", "/qa", "client-id-abc"])
        res, seen = self.run_probe()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIsNotNone(seen)
        calls = [c for c in self.h.calls() if c[0] == "infisical"]
        self.assertIn("--domain=https://infisical.example/api", calls[0])
        self.assertIn("--projectId=proj-123", calls[1])
        self.assertIn("--env=dev", calls[1])
        self.assertIn("--path=/qa", calls[1])

    def test_credential_file_forms_the_parser_cannot_mirror_are_refused(self):
        """A form whose sourced meaning differs from a literal read stops before any login."""
        good = {
            "QA_INFISICAL_HOST": "https://infisical.example",
            "QA_INFISICAL_PROJECT_ID": "proj-123",
            "QA_INFISICAL_ENV": "dev",
            "QA_INFISICAL_PATH": "/qa",
            "QA_INFISICAL_CLIENT_ID": "client-id-abc",
        }
        # Every bad line carries the marker zq9mk, which must never reach any output.
        bad_lines = {
            "escaped quote": ('QA_INFISICAL_CLIENT_ID="zq9mk\\"id"', "escape or expansion"),
            "backslash": ('QA_INFISICAL_CLIENT_ID="zq9mk\\\\id"', "escape or expansion"),
            "dollar": ('QA_INFISICAL_CLIENT_ID="zq9mk$id"', "escape or expansion"),
            "backtick": ('QA_INFISICAL_CLIENT_ID="zq9mk`id`"', "escape or expansion"),
            "unclosed quote": ("QA_INFISICAL_CLIENT_ID='zq9mk-abc", "unclosed quote"),
            "unquoted whitespace": ("QA_INFISICAL_CLIENT_ID=zq9mk id", "text after the value"),
            "unquoted dollar": ("QA_INFISICAL_CLIENT_ID=zq9mk$id", "unquoted value outside the literal set"),
            "text after quote": ('QA_INFISICAL_CLIENT_ID="zq9mk"id', "text after the value"),
            "comment glued to quote": ('QA_INFISICAL_CLIENT_ID="zq9mk"#x', "text after the value"),
            "command after quote": ('QA_INFISICAL_CLIENT_ID="zq9mk";id', "text after the value"),
            "unquoted semicolon": ("QA_INFISICAL_CLIENT_ID=zq9mk;id", "unquoted value outside the literal set"),
            "unquoted ampersand": ("QA_INFISICAL_CLIENT_ID=zq9mk&id", "unquoted value outside the literal set"),
            "unquoted pipe": ("QA_INFISICAL_CLIENT_ID=zq9mk|id", "unquoted value outside the literal set"),
            "unquoted redirect": ("QA_INFISICAL_CLIENT_ID=zq9mk>out", "unquoted value outside the literal set"),
            "unquoted parens": ("QA_INFISICAL_CLIENT_ID=(zq9mk)", "unquoted value outside the literal set"),
            "unquoted glued hash": ("QA_INFISICAL_CLIENT_ID=zq9mk#id", "unquoted value outside the literal set"),
            "leading tilde": ("QA_INFISICAL_CLIENT_ID=~/zq9mk", "unquoted value outside the literal set"),
            "tilde after colon": ("QA_INFISICAL_CLIENT_ID=a:~/zq9mk", "unquoted value outside the literal set"),
            "carriage return unquoted": ("QA_INFISICAL_CLIENT_ID=zq9mk\r", "carriage return"),
            "carriage return after quote": ('QA_INFISICAL_CLIENT_ID="zq9mk"\r', "carriage return"),
            "carriage return in single quotes": ("QA_INFISICAL_CLIENT_ID='zq9mk\rid'", "carriage return"),
            "vertical tab": ("QA_INFISICAL_CLIENT_ID=zq9mk\x0bid", "unquoted value outside the literal set"),
            "form feed": ("QA_INFISICAL_CLIENT_ID=zq9mk\x0cid", "unquoted value outside the literal set"),
            "invalid name": ("QA INFISICAL_CLIENT_ID=zq9mk", "invalid name"),
            "not an assignment": ("zq9mk", "not an assignment"),
        }
        for label, (bad, reason) in bad_lines.items():
            with self.subTest(label):
                lines = [f"{k}={v}" for k, v in good.items() if k != "QA_INFISICAL_CLIENT_ID"]
                lines += [bad, f"QA_INFISICAL_CLIENT_SECRET='{CLIENT_SECRET}'"]
                self.h.envfile.write_text("\n".join(lines) + "\n")
                self.h.reset_calls()
                res = self.h.run("qa-run", str(self.h.probe), str(self.h.tmp / "probe.json"))
                self.assertNotEqual(res.returncode, 0, label)
                self.assertIn(f"unsupported syntax in the QA credential file (line 5: {reason})", res.stderr)
                self.assertNotIn("zq9mk", res.stdout + res.stderr, label)
                self.assertEqual(self.h.calls(), [], label)
                self.assert_no_secret_leak(res.stdout, res.stderr)

    def test_unquoted_literal_set_and_export_tab_are_read_as_sourced(self):
        literal = "Az09._/:@%+,=-x"
        self.h.envfile.write_text(
            "export\tQA_INFISICAL_HOST=https://infisical.example\n"
            f"QA_INFISICAL_PROJECT_ID={literal}\t# project\n"
            "QA_INFISICAL_ENV=dev\n"
            "QA_INFISICAL_PATH=/qa\n"
            "QA_INFISICAL_CLIENT_ID=client-id-abc\n"
            f"QA_INFISICAL_CLIENT_SECRET={CLIENT_SECRET}\n"
        )
        sourced = subprocess.run(
            ["/bin/bash", "-c", '. "$1"; printf "%s %s" "$QA_INFISICAL_HOST" "$QA_INFISICAL_PROJECT_ID"', "_",
             str(self.h.envfile)],
            capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, check=True)
        self.assertEqual(sourced.stdout, f"https://infisical.example {literal}")
        res, _ = self.run_probe()
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = [c for c in self.h.calls() if c[0] == "infisical"]
        self.assertIn("--domain=https://infisical.example/api", calls[0])
        self.assertIn(f"--projectId={literal}", calls[1])

    def test_single_quoted_value_is_literal_as_when_sourced(self):
        literal = 'p$1\\x`y"z#w'
        self.h.envfile.write_text(
            "QA_INFISICAL_HOST=https://infisical.example\n"
            f"QA_INFISICAL_PROJECT_ID='{literal}' # project\n"
            "QA_INFISICAL_ENV=dev\n"
            "QA_INFISICAL_PATH=/qa\n"
            "QA_INFISICAL_CLIENT_ID=client-id-abc\n"
            f"QA_INFISICAL_CLIENT_SECRET='{CLIENT_SECRET}'\n"
        )
        sourced = subprocess.run(
            ["/bin/bash", "-c", '. "$1"; printf "%s" "$QA_INFISICAL_PROJECT_ID"', "_", str(self.h.envfile)],
            capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, check=True)
        self.assertEqual(sourced.stdout, literal)
        res, _ = self.run_probe()
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = [c for c in self.h.calls() if c[0] == "infisical"]
        self.assertIn(f"--projectId={literal}", calls[1])

    def _source_lib_with_environ(self, environ_path):
        """Source a copy of the library whose environ path is environ_path, from an empty environment."""
        lib = LIB.read_text()
        self.assertEqual(lib.count('"/proc/$$/environ"'), 1)
        copy = self.h.tmp / "qa-lib-environ.sh"
        copy.write_text(lib.replace('"/proc/$$/environ"', f'"{environ_path}"'))
        driver = self.h.tmp / "environ-driver"
        driver.write_text(f'. "{copy}"\necho reached-after-guard\n')
        return subprocess.run(["/usr/bin/env", "-i", "/bin/bash", "-p", str(driver)],
                              capture_output=True, text=True, timeout=30)

    def test_environ_entry_without_nul_fails_closed(self):
        partial = self.h.tmp / "partial-environ"
        partial.write_text("X=1")
        res = self._source_lib_with_environ(partial)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("cannot read /proc/", res.stderr)
        self.assertNotIn("reached-after-guard", res.stdout)

    def test_unreadable_environ_fails_closed(self):
        res = self._source_lib_with_environ(self.h.tmp / "no-such-environ")
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(res.stderr.strip().splitlines(), [res.stderr.strip()], "only the wrapper's own message")
        self.assertIn("cannot read /proc/", res.stderr)
        self.assertNotIn("reached-after-guard", res.stdout)

    def test_empty_environ_continues(self):
        empty = self.h.tmp / "empty-environ"
        empty.write_text("")
        res = self._source_lib_with_environ(empty)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("reached-after-guard", res.stdout)

    def test_probe_runs_in_the_callers_directory(self):
        work = self.h.tmp / "work"
        work.mkdir()
        out = self.h.tmp / "probe.json"
        res = self.h.run("qa-run", str(self.h.probe), str(out), cwd=work)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out.read_text())["cwd"], str(work))


class QaNames(WrapperCase):
    def test_prints_sorted_names_only(self):
        res = self.h.run("qa-names")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), sorted(SECRETS))
        self.assert_no_secret_leak(res.stdout, res.stderr)

    def test_refuses_arguments(self):
        res = self.h.run("qa-names", "--plain")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.h.calls(), [])


class QaDigest(WrapperCase):
    def test_prints_digests_only(self):
        keys = ["QA_GH_TOKEN", "QA_TEST_CUSTOMER_PASSWORD"]
        res = self.h.run("qa-digest", *keys)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), [f"{digest(SECRETS[k])}  {k}" for k in keys])
        self.assert_no_secret_leak(res.stdout, res.stderr)

    def test_refuses_keys_outside_the_listed_set(self):
        for key in ("QA_NOT_LISTED_SECRET", "QA_INFISICAL_CLIENT_SECRET", "../x", "QA_GH_TOKEN;id", ""):
            with self.subTest(key=key):
                res = self.h.run("qa-digest", key)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(res.stdout, "")
        self.assertEqual(self.h.calls(), [])

    def test_refuses_no_key(self):
        self.assertNotEqual(self.h.run("qa-digest").returncode, 0)

    def test_listed_key_absent_from_qa_fails(self):
        res = self.h.run("qa-digest", "QA_GRAFANA_URL")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "")


class QaCanary(WrapperCase):
    def test_runs_the_canary_as_qa_with_only_the_listed_keys(self):
        res = self.h.run("qa-canary", env={"QA_INFISICAL_ENV_FILE": "/tmp/evil", "INFISICAL_TOKEN": "x"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("CANARY-RAN", res.stdout)
        self.assert_no_secret_leak(res.stdout, res.stderr)
        env = json.loads((self.h.tmp / "canary-env.json").read_text())
        for k in env:
            self.assertFalse(k.startswith("INFISICAL"), k)
            self.assertFalse(k.startswith("QA_INFISICAL"), k)
        secret_keys = {k for k in env if k.startswith("QA_")} - {"QA_CANARY_SECRETS_FROM_ENV"}
        self.assertEqual(secret_keys, set(SECRETS) & LISTED_KEYS)
        for k in secret_keys:
            self.assertEqual(env[k], SECRETS[k])
        self.assertEqual(env["QA_CANARY_SECRETS_FROM_ENV"], "1")
        self.assertEqual((env["USER"], env["HOME"]), ("qa", "/home/qa"))
        self.assertEqual(env.get("PWD", "/"), "/")
        # The role installs linear to /usr/local/bin, and the canary's Linear lane calls it by name.
        self.assertEqual(env["PATH"].split(":")[0], "/usr/local/bin")
        setpriv = [c for c in self.h.calls() if c[0] == "setpriv"]
        self.assertEqual(len(setpriv), 1)
        args = setpriv[0][1:]
        sep = args.index("--")
        self.assertEqual(
            args[:sep],
            ["--reuid=qa", "--regid=qa", "--init-groups", "--no-new-privs", "--inh-caps=-all", "--bounding-set=-all"],
        )
        self.assertEqual(args[sep + 7:], ["/", "/bin/bash", str(self.h.bin / "canary")])

    def test_canary_reads_keys_from_the_environment_under_the_wrapper(self):
        """In wrapper mode the canary opens no Infisical session and reads no credential file."""
        stubs = self.h.tmp / "canary-bin"
        stubs.mkdir()
        seen = self.h.tmp / "canary-seen"
        for name in ("infisical",):
            (stubs / name).write_text(f"#!/bin/bash\ntouch {self.h.tmp}/INFISICAL-CALLED\n")
        (stubs / "curl").write_text("#!/bin/bash\nexit 0\n")
        (stubs / "gh").write_text(
            f"#!/bin/bash\n[ \"$GH_TOKEN\" = '{SECRETS['QA_GH_TOKEN']}' ] && echo gh-token-ok >> {seen}\nexit 1\n")
        (stubs / "linear").write_text(
            f"#!/bin/bash\n[ \"$LINEAR_API_KEY\" = '{SECRETS['QA_LINEAR_API_KEY']}' ] && echo linear-key-ok >> {seen}\nexit 1\n")
        for p in stubs.iterdir():
            p.chmod(0o755)
        env = {k: SECRETS[k] for k in LISTED_KEYS if k in SECRETS}
        env.update({
            "PATH": f"{stubs}:/usr/bin:/bin",
            "HOME": str(self.h.tmp),
            "QA_CANARY_SECRETS_FROM_ENV": "1",
            "QA_INFISICAL_ENV_FILE": str(self.h.tmp / "absent.env"),
        })
        res = subprocess.run(["/bin/bash", str(FILES / "qa-canary.sh")], capture_output=True, text=True,
                             env=env, cwd=self.h.tmp, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("LINEAR", res.stdout)
        self.assertFalse((self.h.tmp / "INFISICAL-CALLED").exists())
        self.assertNotIn("absent.env", res.stderr)
        self.assertEqual(sorted(seen.read_text().split()), ["gh-token-ok", "gh-token-ok", "gh-token-ok", "linear-key-ok"])
        self.assert_no_secret_leak(res.stdout, res.stderr)

    def test_refuses_arguments(self):
        res = self.h.run("qa-canary", "x")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.h.calls(), [])


class Sudoers(unittest.TestCase):
    def setUp(self):
        self.text = SUDOERS.read_text()
        self.rules = [l for l in self.text.splitlines() if l.strip() and not l.lstrip().startswith("#")]

    def test_visudo_accepts_the_file(self):
        visudo = shutil.which("visudo") or "/usr/sbin/visudo"
        self.assertTrue(os.path.exists(visudo), "visudo is required for this test")
        subprocess.run([visudo, "-cf", str(SUDOERS)], check=True, capture_output=True)

    def test_qa_may_run_only_the_four_wrappers_as_root(self):
        user_rules = [l for l in self.rules if not l.startswith("Defaults")]
        self.assertEqual(
            user_rules,
            [
                "qa ALL=(root) NOPASSWD: /usr/local/sbin/qa-run, /usr/local/sbin/qa-canary \"\", "
                "/usr/local/sbin/qa-names \"\", /usr/local/sbin/qa-digest"
            ],
        )

    def test_environment_is_reset_and_never_settable(self):
        self.assertIn("Defaults:qa env_reset, !setenv", self.rules)
        self.assertNotRegex("\n".join(self.rules), r"SETENV|env_keep|ALL\s*$|\(ALL")


class RoleTasks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
        cls.defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())

    def task(self, name):
        found = [t for t in self.tasks if t.get("name") == name]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def test_qa_account(self):
        user = self.task("Create the unprivileged qa probe account")["ansible.builtin.user"]
        self.assertEqual(user["name"], "{{ qa_user }}")
        self.assertEqual(user["shell"], "/bin/bash")
        self.assertEqual(user["groups"], "")
        self.assertIs(user["append"], False)
        self.assertEqual(self.defaults["qa_user"], "qa")

    def test_probe_workdir_owned_by_qa(self):
        f = self.task("Create the qa probe working directory")["ansible.builtin.file"]
        self.assertEqual(f["path"], "{{ qa_probe_workdir }}")
        self.assertEqual((f["owner"], f["group"], f["mode"]), ("{{ qa_user }}", "{{ qa_user }}", "0750"))
        self.assertEqual(self.defaults["qa_probe_workdir"], "/opt/qa/work")

    def test_qa_workdir_is_root_owned(self):
        f = self.task("Ensure the QA working directory exists")["ansible.builtin.file"]
        self.assertEqual((f["owner"], f["group"], f["mode"]), ("root", "root", "0755"))

    def test_credential_directory_is_root_only_and_contents_unmanaged(self):
        f = self.task("Restrict the QA credential directory to root")["ansible.builtin.file"]
        self.assertEqual(f["path"], "/etc/officina-qa")
        self.assertEqual((f["state"], f["owner"], f["group"], f["mode"]), ("directory", "root", "root", "0700"))
        self.assertNotIn("recurse", f)
        for t in self.tasks:
            for module in ("ansible.builtin.copy", "ansible.builtin.template", "ansible.builtin.lineinfile"):
                dest = str((t.get(module) or {}).get("dest", ""))
                self.assertFalse(dest.startswith("/etc/officina-qa"), t.get("name"))

    def test_wrappers_and_library_are_root_owned(self):
        lib = self.task("Install the QA wrapper library")["ansible.builtin.copy"]
        self.assertEqual((lib["owner"], lib["group"], lib["mode"]), ("root", "root", "0644"))
        self.assertEqual(lib["dest"], "/usr/local/lib/officina-qa/qa-lib.sh")
        libdir = self.task("Create the QA wrapper library directory")["ansible.builtin.file"]
        self.assertEqual((libdir["owner"], libdir["group"], libdir["mode"]), ("root", "root", "0755"))
        w = self.task("Install the QA read-only wrappers")
        self.assertEqual(sorted(w["loop"]), sorted(WRAPPERS))
        c = w["ansible.builtin.copy"]
        self.assertEqual(c["dest"], "/usr/local/sbin/{{ item }}")
        self.assertEqual((c["owner"], c["group"], c["mode"]), ("root", "root", "0755"))
        canary = self.task("Deliver the QA canary script")["ansible.builtin.copy"]
        self.assertEqual((canary["owner"], canary["group"], canary["mode"]), ("root", "root", "0755"))

    def test_sudoers_installed_validated(self):
        s = self.task("Install the qa sudoers entries")["ansible.builtin.copy"]
        self.assertEqual(s["src"], "sudoers-officina-qa")
        self.assertEqual(s["dest"], "/etc/sudoers.d/officina-qa")
        self.assertEqual((s["owner"], s["group"], s["mode"]), ("root", "root", "0440"))
        self.assertEqual(s["validate"], "visudo -cf %s")

    def test_sudoers_installed_after_the_wrappers(self):
        names = [t.get("name") for t in self.tasks]
        self.assertLess(names.index("Install the QA read-only wrappers"), names.index("Install the qa sudoers entries"))
        self.assertLess(names.index("Install the QA wrapper library"), names.index("Install the qa sudoers entries"))

    def test_playwright_cache_is_out_of_root_and_shared(self):
        cache = self.defaults["qa_playwright_cache"]
        self.assertEqual(cache, "/opt/ms-playwright")
        install = self.task("Install the Playwright browser and its OS dependencies")
        self.assertEqual(install["environment"]["PLAYWRIGHT_BROWSERS_PATH"], "{{ qa_playwright_cache }}")
        d = self.task("Make the Playwright browser cache readable by qa")["ansible.builtin.file"]
        self.assertEqual((d["path"], d["owner"], d["group"]), ("{{ qa_playwright_cache }}", "root", "root"))
        # Recursive with symbolic X: every directory and browser binary under the cache is
        # traversable and executable by qa, whatever umask the browser was unpacked under.
        self.assertIs(d["recurse"], True)
        self.assertEqual(d["mode"], "u=rwX,go=rX")
        # A symlink in the cache must never re-mode its target as root.
        self.assertIs(d["follow"], False)
        lib = LIB.read_text()
        self.assertRegex(lib, r"PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright\b")

    def test_playwright_is_pinned(self):
        """A re-converge never moves Playwright on its own: the QA workdir installs the pinned version."""
        self.assertRegex(str(self.defaults["qa_playwright_version"]), r"^\d+\.\d+\.\d+$")
        npm = self.task("Install @playwright/test in the QA workdir at {{ qa_playwright_version }}")["community.general.npm"]
        self.assertEqual(
            (npm["name"], npm["version"], npm["path"], npm["state"]),
            ("@playwright/test", "{{ qa_playwright_version }}", "{{ qa_workdir }}", "present"),
        )

    def test_browser_install_follows_the_installed_playwright(self):
        """The install runs whenever Chromium does not launch from the cache, so a version change installs the
        matching build; no `creates` guard keeps a stale cache."""
        names = [t.get("name") for t in self.tasks]
        check = self.task("Check that Chromium launches from the Playwright browser cache")
        install = self.task("Install the Playwright browser and its OS dependencies")
        self.assertLess(names.index("Install @playwright/test in the QA workdir at {{ qa_playwright_version }}"),
                        names.index(check["name"]))
        self.assertLess(names.index(check["name"]), names.index(install["name"]))
        cmd = check["ansible.builtin.command"]
        self.assertEqual(cmd["chdir"], "{{ qa_workdir }}")
        self.assertEqual(cmd["argv"][:2], ["node", "-e"])
        self.assertIn("chromium.launch(options)", cmd["argv"][2])
        self.assertEqual(check["environment"]["PLAYWRIGHT_BROWSERS_PATH"], "{{ qa_playwright_cache }}")
        self.assertEqual(check["register"], "qa_playwright_launch")
        self.assertIs(check["changed_when"], False)
        self.assertIs(check["failed_when"], False)
        # Read-only, so it also runs under --check, where the install's `when` reads its rc.
        self.assertIs(check["check_mode"], False)
        icmd = install["ansible.builtin.command"]
        self.assertNotIn("creates", icmd)
        self.assertNotIn("cmd", icmd)
        # The pinned workdir binary (never npx --yes), --force so a damaged build is re-extracted.
        self.assertEqual(icmd["argv"], ["{{ qa_workdir }}/node_modules/.bin/playwright", "install", "--force",
                                        "--with-deps", "{{ qa_playwright_browser }}"])
        self.assertEqual(install["when"], "qa_playwright_launch.rc != 0")
        # Installed builds are made readable by qa after they land.
        self.assertLess(names.index(install["name"]), names.index("Make the Playwright browser cache readable by qa"))

    def test_launch_probe_exits_non_zero_when_any_installed_build_fails(self):
        """The install trigger and the qa converge gate read the probe's exit status: the headless shell, full
        Chromium (channel chromium) must both launch and open a page; every launched browser is closed, whatever
        fails, and the first failure is the one reported."""
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for this test")
        script = self.task("Check that Chromium launches from the Playwright browser cache")["ansible.builtin.command"]["argv"][2]
        # Each case overrides one behaviour of a stub where everything works: `missing` is the launch channel
        # that has no build ("undefined" is the default launch), `fail` the steps that reject.
        cases = {
            "every build works": ({"fail": []}, 0, None),
            "headless shell missing": ({"missing": "undefined", "fail": []}, 1, "no browser"),
            "full chromium missing": ({"missing": "chromium", "fail": []}, 1, "no browser"),
            "page cannot open": ({"fail": ["newPage"]}, 1, "newPage"),
            "browser close fails": ({"fail": ["browserClose"]}, 1, "browserClose"),
            "page and close fail": ({"fail": ["newPage", "browserClose"]}, 1, "newPage"),
        }
        stub = (
            "const fs = require('fs');\n"
            "const cfg = JSON.parse(process.env.STUB);\n"
            "const step = (n) => (cfg.fail.includes(n) ? Promise.reject(new Error(n)) : Promise.resolve({}));\n"
            "exports.chromium = { launch: (o) => {\n"
            "  if (cfg.missing === String(o.channel)) return Promise.reject(new Error('no browser'));\n"
            "  fs.appendFileSync(process.env.LOG, 'launch\\n');\n"
            "  return Promise.resolve({\n"
            "    newPage: () => step('newPage'),\n"
            "    close: () => { fs.appendFileSync(process.env.LOG, 'close\\n'); return step('browserClose'); },\n"
            "  });\n"
            "} };\n"
        )
        for case, (cfg, rc, error) in cases.items():
            with self.subTest(case), tempfile.TemporaryDirectory() as tmp:
                mod = pathlib.Path(tmp, "node_modules", "@playwright", "test")
                mod.mkdir(parents=True)
                (mod / "index.js").write_text(stub)
                log = pathlib.Path(tmp, "calls.log")
                log.write_text("")
                env = dict(os.environ, STUB=json.dumps(cfg), LOG=str(log))
                res = subprocess.run([node, "-e", script], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(res.returncode, rc, res.stderr)
                if error is not None:
                    self.assertEqual(res.stderr.strip(), error)
                calls = log.read_text().split()
                self.assertEqual(calls.count("launch"), calls.count("close"), calls)
                if rc == 0:
                    self.assertEqual(calls.count("launch"), 2)

    def test_no_task_fetches_playwright_through_npx(self):
        """npx --yes would fetch an unpinned Playwright from npm when the workdir's binary is missing."""
        self.assertNotIn("npx", json.dumps(self.tasks))

    def test_converge_fails_when_chromium_cannot_launch_as_qa(self):
        """The gate runs the probe through the same drop qa-run makes, so it passes only if a probe would."""
        names = [t.get("name") for t in self.tasks]
        task = self.task("Verify that Chromium launches as qa")
        argv = task["ansible.builtin.command"]["argv"]
        self.assertEqual(argv[:2], ["/usr/bin/env", "-i"])
        setpriv = argv.index("/usr/bin/setpriv")
        self.assertEqual(sorted(argv[2:setpriv]), sorted([
            "HOME=/home/{{ qa_user }}", "USER={{ qa_user }}", "LOGNAME={{ qa_user }}", "SHELL=/bin/bash",
            "LANG=C.UTF-8", "PATH=/usr/local/bin:/usr/bin:/bin", "PLAYWRIGHT_BROWSERS_PATH={{ qa_playwright_cache }}",
        ]))
        # The setpriv flags and the as-qa change of directory are qa_exec_as_qa's own.
        lib = LIB.read_text()
        flags = argv[setpriv + 1:argv.index("--", setpriv)]
        lib_flags = re.search(r'exec "\$QA_SETPRIV" (.*?) -- /bin/bash', re.sub(r"\s*\\\n\s*", " ", lib)).group(1)
        self.assertEqual([f.replace("{{ qa_user }}", '"$QA_USER"') for f in flags], lib_flags.split())
        inner = argv[argv.index("--", setpriv) + 1:]
        self.assertEqual(inner[:5], ["/bin/bash", "--noprofile", "--norc", "-c", 'cd -- "$1" || exit 1; shift; exec -- "$@"'])
        self.assertIn(f"-c '{inner[4]}'", lib)
        self.assertEqual(inner[5:7], ["qa-exec", "{{ qa_workdir }}"])
        self.assertEqual(inner[7:9], ["node", "-e"])
        self.assertEqual(inner[9], self.task("Check that Chromium launches from the Playwright browser cache")
                         ["ansible.builtin.command"]["argv"][2])
        self.assertEqual(len(inner), 10)
        # Root never changes into the workdir: qa does, inside the drop.
        self.assertNotIn("chdir", task["ansible.builtin.command"])
        self.assertIs(task["changed_when"], False)
        for key in ("failed_when", "ignore_errors", "when"):
            self.assertNotIn(key, task)
        for before in ("Create the unprivileged qa probe account", "Install the Playwright browser and its OS dependencies",
                       "Make the Playwright browser cache readable by qa"):
            self.assertLess(names.index(before), names.index(task["name"]), before)

    def test_root_login_shell_exports_the_browser_cache(self):
        t = self.task("Export the Playwright browser cache to login shells")["ansible.builtin.copy"]
        self.assertEqual(t["dest"], "/etc/profile.d/playwright.sh")
        self.assertEqual(t["content"], "export PLAYWRIGHT_BROWSERS_PATH={{ qa_playwright_cache }}\n")
        self.assertEqual((t["owner"], t["group"], t["mode"]), ("root", "root", "0644"))

    def test_roots_default_browser_cache_is_removed(self):
        t = self.task("Remove root's default Playwright browser cache")["ansible.builtin.file"]
        self.assertEqual((t["path"], t["state"]), ("/root/.cache/ms-playwright", "absent"))

    def test_overrides_the_static_files_cannot_follow_are_refused_first(self):
        first = self.tasks[0]
        self.assertEqual(first["name"], "Refuse overrides the static QA wrapper files cannot follow")
        that = first["ansible.builtin.assert"]["that"]
        lib = LIB.read_text()
        sudoers = SUDOERS.read_text()
        for var, literal in (("qa_user", "qa"), ("qa_workdir", "/opt/qa"), ("qa_playwright_cache", "/opt/ms-playwright")):
            with self.subTest(var=var):
                self.assertIn(f"{var} == '{literal}'", that)
                self.assertEqual(self.defaults[var], literal)
        # The launch probes drive chromium, so the installed browser must be chromium too.
        self.assertIn("qa_playwright_browser == 'chromium'", that)
        self.assertEqual(self.defaults["qa_playwright_browser"], "chromium")
        # An inexact version would never match the npm module's check and reinstall on every converge.
        # \Z, not $: a trailing newline must not pass.
        # Doubled in the Jinja string literal, so the regex receives \Z.
        self.assertIn(r"qa_playwright_version is match('^[0-9]+[.][0-9]+[.][0-9]+\\Z')", that)
        self.assertRegex(lib, r"(?m)^QA_USER=qa$")
        self.assertRegex(lib, r"(?m)^QA_CANARY=/opt/qa/canary\.sh$")
        self.assertIn("Defaults:qa ", sudoers)

    def test_probes_that_gate_an_install_run_in_check_mode(self):
        """OFF-2347: --check skips a command task, and its empty result then decides the install's `when`."""
        gates = " ".join(str(t.get("when", "")) for t in self.tasks)
        probes = [t for t in self.tasks if "ansible.builtin.command" in t and t.get("register")
                  and re.search(rf"\b{t['register']}\b", gates)]
        self.assertEqual({t["register"] for t in probes},
                         {"qa_node_check", "qa_playwright_launch", "qa_infisical_check", "qa_gh_check", "qa_linear_check"})
        for t in probes:
            with self.subTest(task=t["name"]):
                self.assertIs(t.get("check_mode"), False)
                self.assertIs(t["changed_when"], False)

    def test_linear_cli_staging_is_skipped_in_check_mode(self):
        """OFF-2347: --check creates no staging directory, so nothing may read its path."""
        install = self.task("Install linear-cli {{ qa_linear_version }} (pinned, checksum-verified)")
        _, body = install["block"]
        self.assertEqual(body["when"], "not ansible_check_mode")

    def test_linear_cli_is_staged_in_a_private_directory(self):
        """Never a fixed /tmp path: qa could pre-create it and swap the binary root installs."""
        install = self.task("Install linear-cli {{ qa_linear_version }} (pinned, checksum-verified)")
        text = yaml.safe_dump(install)
        self.assertNotIn("/tmp", text)
        stage, body = install["block"]
        self.assertEqual(stage["ansible.builtin.tempfile"]["state"], "directory")
        self.assertEqual(stage["register"], "qa_linear_stage")
        for t in body["block"]:
            for module in ("ansible.builtin.get_url", "ansible.builtin.unarchive", "ansible.builtin.copy"):
                if module in t:
                    paths = [v for k, v in t[module].items() if k in ("dest", "src")]
                    staged = [p for p in paths if "qa_linear_stage.path" in str(p)]
                    self.assertTrue(staged, t["name"])
        cleanup = body["always"][0]["ansible.builtin.file"]
        self.assertEqual((cleanup["path"], cleanup["state"]), ("{{ qa_linear_stage.path }}", "absent"))


if __name__ == "__main__":
    unittest.main()
