#!/usr/bin/env python3
"""OFF-1892, OFF-1895: the QA writer wrapper behind the qa-operator dispatcher.

The root-owned wrapper /usr/local/sbin/qa-operator-write is the one program the
qa-operator sudoers entry grants. The dispatcher hands it the validated command
as one argv word per command word; the wrapper scrubs its environment through
the QA wrapper library and validates the command grammar again, stricter than
the dispatcher, refusing everything outside it before any Infisical lookup and
before any request. A valid command becomes one fixed request to the dev-tier
admin origin, sent with curl (OFF-1895).

These tests run the real wrapper file, directly and through the real dispatcher's
sudo handoff, against stubs that record their host, arguments and stdin, and
check the role task that installs it. The curl stub records its arguments and
stdin, then runs the real curl against a local TLS server that stands in for
the admin origin and records each request it receives, including its TLS
server name; the stub only adds the routing and the trust anchor for that
server, so every other client setting is the wrapper's own.

Run with
    python3 -m unittest discover -s tests -v
"""
import http.server
import json
import os
import pathlib
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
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
ORIGIN_HOST = "admin.dev-officina.work"
OTHER_HOST = "other.example"
CURL = "/usr/bin/curl"
HOST = "qa-cell-01.dev.example"

# The request contract: every allowlisted command in every option form, with
# the method, the path under https://admin.dev-officina.work/api/admin and the
# JSON body (None: no body) its row of the OFF-1895 contract table lists.
CONTRACT = [
    (["me"], "GET", "/me", None),
    (["ping", "acct-42"], "POST", "/provisioning/ping", {"accountId": "acct-42"}),
    (["cell-create", "small-1", "home"], "POST", "/provisioning/cell-create",
     {"env": "dev", "jurisdiction": "home", "shape": "small-1"}),
    (["cell-create", "small-1", "home", "large"], "POST", "/provisioning/cell-create",
     {"env": "dev", "jurisdiction": "home", "shape": "small-1", "instanceSize": "large"}),
    (["cell-retry", HOST], "POST", "/provisioning/cell-retry", {"hostName": HOST, "env": "dev"}),
    (["cell-delete-failed", HOST, "--remove-backups"], "POST", "/provisioning/cell-delete-failed",
     {"hostName": HOST, "env": "dev", "removeBackups": True}),
    (["cell-delete-failed", HOST, "--keep-backups"], "POST", "/provisioning/cell-delete-failed",
     {"hostName": HOST, "env": "dev", "removeBackups": False}),
    (["cell-remove", HOST, "--remove-backups"], "POST", "/provisioning/cell-remove",
     {"hostName": HOST, "env": "dev", "removeBackups": True}),
    (["cell-remove", HOST, "--keep-backups"], "POST", "/provisioning/cell-remove",
     {"hostName": HOST, "env": "dev", "removeBackups": False}),
    (["job-resume", "job-42"], "POST", "/provisioning/jobs/job-42/resume", None),
    (["qa-cancel-run", "job-42", "deploy"], "POST", "/provisioning/jobs/job-42/cell-cancel",
     {"step": "deploy"}),
    (["tenant-deprovision", "t-77"], "POST", "/provisioning/deprovision", {"tenantId": "t-77", "env": "dev"}),
    (["deprovision-retry", "t-77"], "POST", "/provisioning/deprovision-retry", {"tenantId": "t-77", "env": "dev"}),
    # The --env forms, both values.
    (["cell-create", "small-1", "home", "--env", "dev"], "POST", "/provisioning/cell-create",
     {"env": "dev", "jurisdiction": "home", "shape": "small-1"}),
    (["cell-create", "small-1", "home", "--env", "devstage"], "POST", "/provisioning/cell-create",
     {"env": "devstage", "jurisdiction": "home", "shape": "small-1"}),
    (["cell-create", "small-1", "home", "large", "--env", "dev"], "POST", "/provisioning/cell-create",
     {"env": "dev", "jurisdiction": "home", "shape": "small-1", "instanceSize": "large"}),
    (["cell-create", "small-1", "home", "large", "--env", "devstage"], "POST", "/provisioning/cell-create",
     {"env": "devstage", "jurisdiction": "home", "shape": "small-1", "instanceSize": "large"}),
    (["tenant-deprovision", "t-77", "--env", "dev"], "POST", "/provisioning/deprovision",
     {"tenantId": "t-77", "env": "dev"}),
    (["tenant-deprovision", "t-77", "--env", "devstage"], "POST", "/provisioning/deprovision",
     {"tenantId": "t-77", "env": "devstage"}),
    (["deprovision-retry", "t-77", "--env", "dev"], "POST", "/provisioning/deprovision-retry",
     {"tenantId": "t-77", "env": "dev"}),
    (["deprovision-retry", "t-77", "--env", "devstage"], "POST", "/provisioning/deprovision-retry",
     {"tenantId": "t-77", "env": "devstage"}),
    (["cell-retry", HOST, "--env", "dev"], "POST", "/provisioning/cell-retry", {"hostName": HOST, "env": "dev"}),
    (["cell-retry", HOST, "--env", "devstage"], "POST", "/provisioning/cell-retry",
     {"hostName": HOST, "env": "devstage"}),
    # --env and the backup flag in either order.
    (["cell-delete-failed", HOST, "--remove-backups", "--env", "devstage"], "POST",
     "/provisioning/cell-delete-failed", {"hostName": HOST, "env": "devstage", "removeBackups": True}),
    (["cell-delete-failed", HOST, "--env", "devstage", "--keep-backups"], "POST",
     "/provisioning/cell-delete-failed", {"hostName": HOST, "env": "devstage", "removeBackups": False}),
    (["cell-remove", HOST, "--env", "devstage", "--remove-backups"], "POST", "/provisioning/cell-remove",
     {"hostName": HOST, "env": "devstage", "removeBackups": True}),
    (["cell-remove", HOST, "--keep-backups", "--env", "devstage"], "POST", "/provisioning/cell-remove",
     {"hostName": HOST, "env": "devstage", "removeBackups": False}),
]
# Every allowlisted command with one valid word per argument position.
COMMANDS = [words for words, *_ in CONTRACT]

# All stubs record their name and arguments. Only request stubs record stdin.
REQUEST_PROGRAMS = ("infisical", "curl", "wget", "jq", "setpriv", "sudo", "ssh", "nc")
CERT_DIR = None


def setUpModule():
    # One self-signed certificate for the stand-in origin, valid for both names
    # a redirect test uses; the curl stub trusts it, nothing else does.
    global CERT_DIR
    CERT_DIR = pathlib.Path(tempfile.mkdtemp())
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-keyout", str(CERT_DIR / "key.pem"), "-out", str(CERT_DIR / "cert.pem"),
         "-subj", f"/CN={ORIGIN_HOST}", "-addext", f"subjectAltName=DNS:{ORIGIN_HOST},DNS:{OTHER_HOST}"],
        check=True, capture_output=True, timeout=60,
    )


def tearDownModule():
    shutil.rmtree(CERT_DIR, ignore_errors=True)


class RecordingServer:
    """An HTTP server that records every request and answers with self.response.

    With tls=True it serves the stand-in origin's certificate and records the
    TLS server name of each connection in self.server_names."""

    def __init__(self, tls=True):
        self.requests = []
        self.server_names = []
        self.response = (200, {}, b'{"fixture":"ok"}\n')
        # With truncate set, the response announces more body than it sends
        # and the connection closes after the payload.
        self.truncate = False
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle_one(self):
                length = int(self.headers.get("Content-Length", "0"))
                fixture.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "headers": self.headers,
                    "body": self.rfile.read(length) if length else b"",
                })
                status, headers, payload = fixture.response
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload) + (100 if fixture.truncate else 0)))
                self.end_headers()
                self.wfile.write(payload)
                self.close_connection = fixture.truncate

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_CONNECT = handle_one

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(CERT_DIR / "cert.pem", CERT_DIR / "key.pem")
            context.sni_callback = lambda sock, name, ctx: self.server_names.append(name)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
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
                "printf 'stdin='; /usr/bin/cat; printf '\\n'; } >> "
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
        # The wrapper's fixed PATH holds only the stub directory, so a program
        # looked up by name either runs through a recording stub or is not
        # found, which run_writer fails on.
        lib = replace_once(lib, "export PATH=/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin ", f"export PATH={self.bin} ")
        # The wrapper's fixed HOME=/root, moved into the temp tree so a test can
        # plant the client rc and netrc files root's home would hold.
        self.root_home = self.tmp / "root"
        self.root_home.mkdir()
        lib = replace_once(lib, " HOME=/root ", f" HOME={self.root_home} ")
        (self.tmp / "infisical.env").write_text("QA_INFISICAL_CLIENT_SECRET=never-read\n")
        self.lib = self.tmp / "qa-lib.sh"
        self.lib.write_text(lib)
        self.writer = self.tmp / NAME
        self.bootstrap = self.tmp / "writer-infisical.env"
        self.bootstrap.write_text(BOOTSTRAP)
        self.bootstrap.chmod(0o600)
        text = replace_constant(WRITER.read_text(), "QA_LIB", str(self.lib))
        text = replace_constant(text, "QA_CURL", str(self.bin / "curl"))
        text = replace_constant(text, "QA_PYTHON", str(self.bin / "python3"))
        self.writer.write_text(text.replace("/etc/officina-qa/writer-infisical.env", str(self.bootstrap)))
        self.writer.chmod(0o755)
        # The stand-in admin origin, and the client stub in front of the real
        # curl: it records its arguments and stdin, then adds only the routing
        # of both names to the stand-in and (unless no-cacert exists) trust in
        # its certificate, so the wrapper's own settings decide everything else.
        self.origin = RecordingServer()
        self.addCleanup(self.origin.close)
        self.curl_stdin = self.tmp / "curl.stdin"
        self._stub("curl", f"""#!/bin/bash
{{ printf 'host=curl'; printf '\\x1f%s' "$@"; printf '\\n'; }} >> {self.requests}
/usr/bin/cat > {self.curl_stdin}
trust=(--cacert {CERT_DIR / "cert.pem"})
[ ! -e {self.tmp}/no-cacert ] || trust=()
exec {CURL} "$@" --connect-to {ORIGIN_HOST}:443:127.0.0.1:{self.origin.port} \\
  --connect-to {OTHER_HOST}:443:127.0.0.1:{self.origin.port} "${{trust[@]}}" < {self.curl_stdin}
""")
        self.response = self.tmp / "response.json"
        self.values = dict(zip(WRITER_KEYS, PROTECTED[-2:]))
        self.write_response(self.values)
        # Keep the argv record, but pass jq its original stdin untouched.
        self._stub("jq", "#!/bin/bash\n"
                   f"printf 'host=jq\\x1f%s\\n' \"$*\" >> {self.requests}\n"
                   'exec /usr/bin/jq "$@"\n')
        self._stub("python3", "#!/bin/bash\n"
                   f"printf 'host=python3\\x1f%s\\n' \"$*\" >> {self.requests}\n"
                   'exec /usr/bin/python3 "$@"\n')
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
    /usr/bin/cat {self.response} ;;
  *) exit 92 ;;
esac
[[ ! -e {self.tmp}/fail-$1 ]]
""")
        self._stub("stat", "#!/bin/bash\n"
                   f"{{ printf 'host=stat'; printf '\\x1f%s' \"$@\"; printf '\\n'; }} >> {self.requests}\n"
                   'exec /usr/bin/stat "$@"\n')

    def write_response(self, values):
        self.response.write_text(json.dumps([
            {"secretKey": key, "secretValue": value} for key, value in values.items()
        ]))

    def _stub(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def run_writer(self, *args, env=None, unstubbed_ok=False):
        base = {"PATH": os.environ["PATH"]}
        base.update(env or {})
        res = subprocess.run(
            [str(self.writer), *args],
            input="stdin-probe\n",
            capture_output=True,
            text=True,
            env=base,
            cwd=self.tmp,
            timeout=60,
        )
        if not unstubbed_ok:
            self.assertNotIn("command not found", res.stderr, "the wrapper ran a program without a recording stub")
        return res

    def request_log(self):
        return self.requests.read_text()

    def curl_calls(self):
        return [line.split("\x1f")[1:] for line in self.request_log().splitlines() if line.startswith("host=curl\x1f")]

    def assert_private(self, res):
        # The writer values reach curl only on its stdin, never its arguments.
        for value in PROTECTED:
            for channel in (res.stdout, res.stderr, self.request_log(), *res.args):
                self.assertNotIn(value, channel)
        self.assertNotRegex(self.request_log(), r"host=(?!infisical\x1f|jq\x1f|python3\x1f|stat\x1f|curl\x1f)")

    def assert_no_request(self):
        self.assertEqual(self.curl_calls(), [])
        self.assertEqual(self.origin.requests, [])

    def assert_refused_result(self, res, args):
        self.assertFalse(self.login_marker.exists(), "grammar refusal reached bootstrap parsing")
        self.assertEqual(res.returncode, 1, f"wrapper did not refuse {args!r}: {res.stderr!r}")
        self.assertEqual(res.stdout, "", f"wrapper printed to stdout for {args!r}")
        self.assertTrue(
            res.stderr.startswith(f"{NAME}: refusing: ") and len(res.stderr.splitlines()) == 1,
            f"stderr is not one refusal line for {args!r}: {res.stderr!r}",
        )
        self.assertEqual(self.request_log(), "", f"a request program ran for {args!r}")
        self.assertEqual(self.origin.requests, [], f"a request reached the origin for {args!r}")

    def assert_refused(self, *args, env=None):
        """Non-zero, one refusal line, and no stub ran: no lookup, no request."""
        self.login_marker.unlink(missing_ok=True)
        self.requests.write_text("")
        self.origin.requests.clear()
        res = self.run_writer(*args, env=env)
        self.assert_refused_result(res, args)
        return res

    def assert_one_request_to_the_origin(self):
        """Exactly one curl run and one request, sent to the fixed origin."""
        self.assertEqual(len(self.curl_calls()), 1, self.request_log())
        self.assertEqual(len(self.origin.requests), 1, [r["path"] for r in self.origin.requests])
        self.assertEqual(self.origin.server_names, [ORIGIN_HOST])
        request = self.origin.requests[0]
        self.assertEqual(request["headers"].get_all("Host"), [ORIGIN_HOST])
        return request

    def assert_accepted_result(self, res, words):
        self.assertTrue(self.login_marker.exists())
        self.assert_private(res)
        self.assertIn("host=infisical\x1flogin ", self.request_log())
        self.assertIn("host=infisical\x1fsecrets --projectId=officina --env=dev --path=/qa-operator-write "
                      "--domain=https://example.invalid/api",
                      self.request_log())
        self.assertNotIn("refusing", res.stderr, f"wrapper refused {words!r}")
        self.assertEqual(res.returncode, 0, f"{words!r}: {res.stderr!r}")
        self.assertEqual(res.stderr, "")
        self.assertEqual(res.stdout, self.origin.response[2].decode())
        return self.assert_one_request_to_the_origin()

    def assert_accepted(self, *words, env=None):
        self.requests.write_text("")
        self.origin.requests.clear()
        self.origin.server_names.clear()
        res = self.run_writer(*words, env=env)
        return self.assert_accepted_result(res, words)

    def assert_contract_request(self, request, words, values=None):
        """The request matches the contract row for words, with the writer values as headers."""
        (method, path, body), = [row[1:] for row in CONTRACT if row[0] == list(words)]
        values = values or self.values
        headers = request["headers"]
        self.assertEqual(request["method"], method, words)
        self.assertEqual(request["path"], "/api/admin" + path, words)
        self.assertEqual(headers.get_all("CF-Access-Client-Id"), [values[WRITER_KEYS[0]]], words)
        self.assertEqual(headers.get_all("CF-Access-Client-Secret"), [values[WRITER_KEYS[1]]], words)
        self.assertIsNone(headers.get("Authorization"), words)
        if body is None:
            self.assertEqual(request["body"], b"", words)
            self.assertIsNone(headers.get("Content-Type"), words)
            # A bodyless POST states its zero length (RFC 9110 section 8.6); a GET sends none.
            self.assertEqual(headers.get_all("Content-Length"),
                             ["0"] if method == "POST" else None, words)
        else:
            self.assertEqual(json.loads(request["body"]), body, words)
            self.assertEqual(headers.get_all("Content-Type"), ["application/json"], words)


class WriterCredentials(WriterCase):
    def assert_failed(self, calls):
        self.requests.write_text("")
        self.origin.requests.clear()
        self.origin.server_names.clear()
        res = self.run_writer("me")
        self.assert_private(res)
        self.assert_no_request()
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
            # curl drops a header whose value is all spaces, and the server trims
            # leading and trailing spaces, so such values are refused too.
            for value in ("", None, " ", "   ", " x", "x ", "  x  ", "a\0b", "a\r", "a\n", "a\tb", "\x01a", "a\x1f", "a\x7f"):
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
                if name == "curl":
                    self.assertEqual(self.request_log(), "host=curl\x1fhttps://example.invalid\x1fa b\n")
                    self.assertEqual(self.curl_stdin.read_text(), "body")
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

    def test_ac1_each_command_and_option_form_sends_its_contract_request(self):
        for words in COMMANDS:
            with self.subTest(words=words):
                self.assert_contract_request(self.assert_accepted(*words), words)
                # The writer values reach curl as configuration on its stdin,
                # which the wrapper builds; its arguments are fixed.
                (args,) = self.curl_calls()
                self.assertEqual(args[:3], ["--disable", "--config", "-"])
                for value in self.values.values():
                    self.assertIn(value, self.curl_stdin.read_text())

    def test_secret_characters_reach_the_client_intact(self):
        # Quotes, backslashes, spaces and curl's config escape letters in the
        # writer values are sent as the exact header values, not read as
        # configuration.
        values = {
            WRITER_KEYS[0]: 'id "quoted" \\back\\slash\\ \\"both\\" \\n\\t end',
            WRITER_KEYS[1]: "se'cr\"et \\\\ url = https://other.example/ \"\\",
        }
        self.write_response(values)
        for words in (["me"], ["cell-remove", HOST, "--keep-backups"]):
            with self.subTest(words=words):
                request = self.assert_accepted(*words)
                self.assert_contract_request(request, words, values)

    def test_allowlist_boundaries(self):
        # <shape> <jurisdiction> [size] <step>: [a-z0-9][a-z0-9_-]{0,63}
        self.assert_accepted("cell-create", "a" * 64, "b_c-9", "0")
        self.assert_accepted("qa-cancel-run", "J", "s_" + "x" * 62)
        # <host>: [a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?
        self.assert_accepted("cell-retry", "a")
        self.assert_accepted("cell-retry", "a.b.c-d.example-1.internal")
        self.assert_accepted("cell-retry", "a" * 253)
        # <jobId> <tenantId> <accountId>: [A-Za-z0-9][A-Za-z0-9-]{0,63}
        self.assert_accepted("job-resume", "J" + "-" * 63)
        self.assert_accepted("tenant-deprovision", "T-9z" + "a" * 60)
        self.assert_accepted("ping", "a")
        self.assert_accepted("ping", "3f2b8c1e-5d4a-4c7b-9e1f-0a2b3c4d5e6f")
        self.assert_accepted("ping", "A" + "-" * 63)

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


class WriterFixedOrigin(WriterCase):
    """OFF-1895 AC2: every request goes only to https://admin.dev-officina.work."""

    def run_once(self, *words, env=None):
        self.requests.write_text("")
        self.origin.requests.clear()
        self.origin.server_names.clear()
        return self.run_writer(*words, env=env)

    def test_ac2_a_redirect_to_the_same_or_another_origin_is_not_followed(self):
        for location in (f"https://{ORIGIN_HOST}/api/admin/elsewhere", f"https://{OTHER_HOST}/api/admin/me",
                         "/api/admin/relative"):
            for status in (301, 302, 303, 307, 308):
                with self.subTest(status=status, location=location):
                    self.origin.response = (status, {"Location": location}, b"moved\n")
                    res = self.run_once("job-resume", "job-42")
                    self.assertEqual(res.returncode, 4, res.stderr)
                    self.assertEqual(len(self.origin.requests), 1, [r["path"] for r in self.origin.requests])
                    self.assertEqual(self.origin.requests[0]["path"], "/api/admin/provisioning/jobs/job-42/resume")
                    self.assertEqual(self.origin.server_names, [ORIGIN_HOST])

    def test_ac2_caller_proxy_rc_netrc_and_tls_settings_are_ignored(self):
        proxy = RecordingServer(tls=False)
        self.addCleanup(proxy.close)
        proxy_url = f"http://127.0.0.1:{proxy.port}"
        cert = CERT_DIR / "cert.pem"
        # A client rc file that would add a header, a second URL, a proxy,
        # netrc use and a trust anchor, at every place curl looks for one.
        rc = (f'header = "X-From-Rc: 1"\nurl = "https://{OTHER_HOST}/from-rc"\nproxy = "{proxy_url}"\n'
              f'netrc\ncacert = "{cert}"\ninsecure\n')
        netrc = f"machine {ORIGIN_HOST} login rc-user password rc-password\n"
        caller = self.tmp / "caller"
        (caller / "xdg" / "curl").mkdir(parents=True)
        for path in (self.root_home / ".curlrc", caller / ".curlrc", caller / "xdg" / ".curlrc",
                     caller / "xdg" / "curlrc", caller / "xdg" / "curl" / "curlrc"):
            path.write_text(rc)
        for path in (self.root_home / ".netrc", caller / ".netrc", caller / "netrc"):
            path.write_text(netrc)
        env = {"HOME": str(caller), "CURL_HOME": str(caller), "XDG_CONFIG_HOME": str(caller / "xdg"),
               "NETRC": str(caller / "netrc"), "CURL_CA_BUNDLE": str(cert), "SSL_CERT_FILE": str(cert),
               "SSL_CERT_DIR": str(CERT_DIR), "CURL_SSL_BACKEND": "gnutls",
               "OPENSSL_CONF": str(caller / "openssl.cnf"), "NO_PROXY": "", "no_proxy": ""}
        for name in ("http_proxy", "https_proxy", "all_proxy"):
            env[name] = env[name.upper()] = proxy_url
        request = self.assert_accepted("me", env=env)
        self.assert_contract_request(request, ["me"])
        self.assertIsNone(request["headers"].get("X-From-Rc"))
        self.assertEqual(proxy.requests, [])

        # Without the stub's trust anchor the stand-in's certificate is not
        # trusted: the CA settings in the caller's environment and the rc files
        # above do not make curl trust it, so the request fails before any
        # HTTP request is sent.
        (self.tmp / "no-cacert").touch()
        res = self.run_once("me", env=env)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "")
        self.assertEqual(self.origin.requests, [])
        self.assertEqual(proxy.requests, [])

    def test_ac2_each_caller_trust_setting_alone_is_ignored(self):
        # Each variable would make curl trust the stand-in's certificate on its
        # own, so each is tried alone without the stub's trust anchor.
        cert = CERT_DIR / "cert.pem"
        hashed = self.tmp / "hashed-certs"
        hashed.mkdir()
        subject_hash = subprocess.run(["openssl", "x509", "-hash", "-noout", "-in", str(cert)],
                                      capture_output=True, text=True, check=True).stdout.strip()
        (hashed / f"{subject_hash}.0").symlink_to(cert)
        (self.tmp / "no-cacert").touch()
        for name, value in (("CURL_CA_BUNDLE", cert), ("SSL_CERT_FILE", cert), ("SSL_CERT_DIR", hashed)):
            with self.subTest(name=name):
                res = self.run_once("me", env={name: str(value)})
                self.assertEqual(res.returncode, 5, res.stderr)
                self.assertEqual(self.origin.requests, [])
                # It failed on the origin's certificate, not before connecting.
                self.assertEqual(len(self.curl_calls()), 1)
                self.assertEqual(self.origin.server_names, [ORIGIN_HOST])
                self.assertIn("curl: (60)", res.stderr)

    def test_ac2_a_caller_tls_key_log_is_not_written(self):
        keylog = self.tmp / "keylog"
        request = self.assert_accepted("me", env={"SSLKEYLOGFILE": str(keylog)})
        self.assert_contract_request(request, ["me"])
        self.assertFalse(keylog.exists())

    def test_ac2_caller_arguments_cannot_name_another_destination(self):
        # A word naming another host, URL or option is refused before any
        # request; every accepted form is checked against the origin above.
        for args in (["me", f"https://{OTHER_HOST}"], ["cell-retry", OTHER_HOST + "/x"],
                     ["job-resume", "job-42", "--url", OTHER_HOST], ["cell-retry", "evil.example:443"]):
            with self.subTest(args=args):
                self.assert_refused(*args)


class WriterExitStatus(WriterCase):
    """OFF-1895 AC3: exit status zero exactly when the request completes with a 2xx response."""

    def run_with(self, status, payload=b'{"status":"fixture"}\n', headers=None):
        self.requests.write_text("")
        self.origin.requests.clear()
        self.origin.response = (status, headers or {}, payload)
        return self.run_writer("cell-retry", HOST)

    def test_ac3_zero_on_every_2xx_with_the_body_on_stdout(self):
        for status in (200, 201, 202, 204, 299):
            with self.subTest(status=status):
                payload = b"" if status == 204 else b'{"status":"done"}\n'
                res = self.run_with(status, payload)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, payload.decode())
                self.assertEqual(res.stderr, "")
                self.assertEqual(len(self.origin.requests), 1)

    def test_ac3_non_zero_on_every_other_response_with_the_body_on_stdout(self):
        for status in (300, 301, 302, 304, 305, 307, 308, 400, 401, 403, 404, 409, 429, 500, 502, 503):
            with self.subTest(status=status):
                payload = b"" if status == 304 else b'{"error":"fixture"}\n'
                res = self.run_with(status, payload)
                self.assertEqual(res.returncode, 4, res.stderr)
                self.assertEqual(res.stdout, payload.decode())
                self.assertEqual(res.stderr, f"{NAME}: cell-retry: HTTP {status}\n")
                self.assertEqual(len(self.origin.requests), 1)

    def test_ac3_non_zero_when_no_response_completes(self):
        # The stand-in closes: the connection is refused and nothing is printed.
        self.origin.close()
        self.requests.write_text("")
        res = self.run_writer("cell-retry", HOST)
        self.assertEqual(res.returncode, 5)
        self.assertEqual(res.stdout, "")
        self.assertTrue(res.stderr.endswith(f"{NAME}: cell-retry: the request did not complete\n"), res.stderr)
        self.assertEqual(len(self.curl_calls()), 1)


class WriterPing(WriterCase):
    """OFF-2013: ping answers verbatim pong with exit 0 on 200 and exits 4 on API refusals."""

    FIXTURE_ACCOUNT = "3f2b8c1e-5d4a-4c7b-9e1f-0a2b3c4d5e6f"

    def test_ping_prints_pong_and_exits_0_for_registered_fixture(self):
        self.origin.response = (200, {"Content-Type": "text/plain"}, b"pong")
        self.requests.write_text("")
        self.origin.requests.clear()
        self.origin.server_names.clear()
        res = self.run_writer("ping", self.FIXTURE_ACCOUNT)
        self.assert_private(res)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, "pong")
        self.assertEqual(res.stderr, "")
        request = self.assert_one_request_to_the_origin()
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/api/admin/provisioning/ping")
        self.assertEqual(json.loads(request["body"]), {"accountId": self.FIXTURE_ACCOUNT})
        self.assertEqual(request["headers"].get_all("Content-Type"), ["application/json"])

    def test_ping_exits_4_when_operator_api_refuses_or_fails_audit(self):
        cases = (
            (self.FIXTURE_ACCOUNT, 403, b'{"code":"not_qa_fixture","message":"unregistered"}'),
            (self.FIXTURE_ACCOUNT, 403, b'{"code":"dev_tier_only","message":"not dev"}'),
            (self.FIXTURE_ACCOUNT, 403, b'{"code":"forbidden","message":"denied"}'),
            (self.FIXTURE_ACCOUNT, 500, b'{"code":"audit_failed","message":"audit failed"}'),
            # API grammar is 1-36 chars; wrapper grammar accepts up to 64, so 37-64 gets API 400 -> exit 4.
            ("a" * 37, 400, b'{"code":"invalid_request","message":"accountId too long"}'),
            ("a" * 64, 400, b'{"code":"invalid_request","message":"accountId too long"}'),
        )
        for account_id, status, payload in cases:
            with self.subTest(account_id_len=len(account_id), status=status):
                self.requests.write_text("")
                self.origin.requests.clear()
                self.origin.server_names.clear()
                self.origin.response = (status, {"Content-Type": "application/json"}, payload)
                res = self.run_writer("ping", account_id)
                self.assert_private(res)
                self.assertEqual(res.returncode, 4, res.stderr)
                self.assertEqual(res.stdout, payload.decode())
                self.assertEqual(res.stderr, f"{NAME}: ping: HTTP {status}\n")
                request = self.assert_one_request_to_the_origin()
                self.assertEqual(request["method"], "POST")
                self.assertEqual(request["path"], "/api/admin/provisioning/ping")
                self.assertEqual(json.loads(request["body"]), {"accountId": account_id})


class WriterKeepsCredentialsPrivate(WriterCase):
    """OFF-1904: no protected value in output or arguments; a body holding one is withheld.

    Every protected value here carries a quote or a backslash, so its JSON-escaped
    form differs from its text, and none matches a wrapper message."""

    BOOT_ID = 'boot"id\\7'
    BOOT_SECRET = 'boot\\"sec'
    TOKEN = 'tok"en\\9'
    WRITER = {WRITER_KEYS[0]: 'wid "x" \\y', WRITER_KEYS[1]: 'wsec\\\\ "z'}

    def setUp(self):
        super().setUp()
        self.bootstrap.write_text(BOOTSTRAP.replace("'fixture-id'", f"'{self.BOOT_ID}'")
                                  .replace('"fixture-secret"', f"'{self.BOOT_SECRET}'"))
        self.values = dict(self.WRITER)
        self.write_response(self.values)
        self.protected = (self.BOOT_ID, self.BOOT_SECRET, self.TOKEN, *self.values.values())
        every = " ".join(self.protected)
        self._stub("infisical", f"""#!/bin/bash
printf 'host=infisical\\x1f%s\\n' "$*" >> {self.requests}
printf '%s\\n' '{every}' >&2
case "$1" in
  login)
    [[ $INFISICAL_UNIVERSAL_AUTH_CLIENT_ID == '{self.BOOT_ID}' &&
       $INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET == '{self.BOOT_SECRET}' ]] || exit 90
    printf '%s\\n' '{self.TOKEN}' ;;
  secrets)
    [[ $INFISICAL_TOKEN == '{self.TOKEN}' ]] || exit 91
    /usr/bin/cat {self.response} ;;
  *) exit 92 ;;
esac
[[ ! -e {self.tmp}/fail-$1 ]]
""")

    def run_with(self, status, payload, truncate=False, unstubbed_ok=False):
        self.requests.write_text("")
        self.origin.requests.clear()
        self.origin.response = (status, {}, payload)
        self.origin.truncate = truncate
        return self.run_writer("cell-retry", HOST, unstubbed_ok=unstubbed_ok)

    def assert_no_leak(self, res):
        for value in self.protected:
            for name, channel in (("stdout", res.stdout), ("stderr", res.stderr),
                                  ("arguments", self.request_log()), ("wrapper arguments", " ".join(res.args))):
                self.assertNotIn(value, channel, f"{value!r} in {name}")

    def assert_withheld(self, res, status, nul=False):
        self.assert_no_leak(res)
        self.assertEqual(res.stdout, "")
        stderr = res.stderr
        if nul:
            # Bash's own note that command substitution dropped the NUL, as before OFF-1904.
            warning, stderr = stderr.split("\n", 1)
            self.assertRegex(warning, r": warning: command substitution: ignored null byte in input$")
        withheld = f"{NAME}: cell-retry: response body withheld\n"
        if 200 <= status < 300:
            self.assertEqual((res.returncode, stderr), (0, withheld))
        else:
            self.assertEqual((res.returncode, stderr), (4, withheld + f"{NAME}: cell-retry: HTTP {status}\n"))
        self.assertEqual(len(self.origin.requests), 1)

    def assert_printed(self, res, text):
        self.assert_no_leak(res)
        self.assertEqual((res.returncode, res.stdout), (0, text), res.stderr)
        self.assertNotIn("withheld", res.stderr)

    @staticmethod
    def escaped(value):
        return json.dumps(value)[1:-1]

    def test_ac1_a_program_without_a_recording_stub_cannot_run(self):
        # Positive control: a child looked up by name and given a writer value
        # as an argument is not found, so it cannot run unrecorded.
        text = self.writer.read_text()
        self.writer.write_text(replace_once(text, "\nqa_login keep\n",
                                            '\nqa_login keep\ngrep -q -- "$QA_BOOTSTRAP_SECRET" /dev/null\n'))
        res = self.run_with(200, b"{}", unstubbed_ok=True)
        self.assertIn("grep: command not found", res.stderr)
        with self.assertRaisesRegex(AssertionError, "without a recording stub"):
            self.run_with(200, b"{}")

    def test_ac1_every_program_named_by_path_is_a_stubbed_constant(self):
        # A child named by absolute path bypasses PATH. Every line naming a
        # program directory, quoted or not, must be one of these: a constant
        # the harness replaces with a recording stub, the startup re-exec
        # (only the wrapper's own arguments), or the fixed PATH and the QA
        # user's shell, which the writer never reaches.
        allowed = {
            "QA_CURL=/usr/bin/curl", "QA_PYTHON=/usr/bin/python3", "QA_INFISICAL=/usr/bin/infisical",
            "QA_SETPRIV=/usr/bin/setpriv", "QA_JQ=/usr/bin/jq",
            'exec /usr/bin/env -i /bin/bash -p -- "$0" "$@"',
            "export PATH=/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8",
            'export HOME="$QA_HOME" USER="$QA_USER" LOGNAME="$QA_USER" SHELL=/bin/bash \\',
            'PATH=/usr/local/bin:/usr/bin:/bin PLAYWRIGHT_BROWSERS_PATH="$QA_PLAYWRIGHT_BROWSERS_PATH"',
            "--inh-caps=-all --bounding-set=-all -- /bin/bash --noprofile --norc -c "
            "'cd -- \"$1\" || exit 1; shift; exec -- \"$@\"' \\",
        }
        for path in (WRITER, LIB):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                code = line.strip()
                if number == 1 or code.startswith("#") or not re.search(r"/(usr/(local/)?)?s?bin/", code):
                    continue
                with self.subTest(file=path.name, line=code):
                    self.assertIn(code, allowed)

    def test_ac1_no_protected_value_on_a_grammar_refusal(self):
        self.assert_no_leak(self.assert_refused("cell-retry", HOST, "extra"))

    def test_ac1_no_protected_value_on_a_credential_failure(self):
        # The Infisical stub writes every protected value to its stderr.
        for command in ("login", "secrets"):
            with self.subTest(command=command):
                failure = self.tmp / f"fail-{command}"
                failure.touch()
                res = self.run_with(200, b"{}")
                failure.unlink()
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assert_no_leak(res)
                self.assertEqual(self.origin.requests, [])

    def test_ac1_ac3_an_echoed_value_is_withheld_on_2xx_and_on_error(self):
        for value in self.protected:
            for form in ("text", "json-escaped"):
                payload = (f"echo {value} end" if form == "text"
                           else json.dumps({"echo": value})).encode()
                if form == "json-escaped":
                    self.assertNotIn(value.encode(), payload)
                for status in (200, 500):
                    with self.subTest(value=value, form=form, status=status):
                        self.assert_withheld(self.run_with(status, payload), status)

    def test_ac1_ac3_a_dropped_connection_after_both_writer_values_prints_no_body(self):
        payload = " ".join(self.values.values()).encode()
        res = self.run_with(200, payload, truncate=True)
        self.assert_no_leak(res)
        self.assertEqual((res.returncode, res.stdout), (5, ""))
        self.assertTrue(res.stderr.endswith(f"{NAME}: cell-retry: the request did not complete\n"), res.stderr)
        self.assertIn("curl: (18)", res.stderr)

    def test_ac1_curl_stderr_never_carries_a_protected_value(self):
        stub = self.bin / "curl"
        every = " ".join(self.protected)
        stub.write_text(stub.read_text().replace("exec ", f"printf '%s\\n' '{every}' >&2\nexec ", 1))
        self.assert_printed(self.run_with(200, b'{"ok":1}'), '{"ok":1}')
        # A failed request keeps curl's clean diagnostic.
        (self.tmp / "no-cacert").touch()
        res = self.run_with(200, b"{}")
        self.assert_no_leak(res)
        self.assertEqual(res.returncode, 5)
        self.assertIn("curl: (60)", res.stderr)

    def failing_client(self, message):
        """A client that fails with exit 7 and writes a full trailer, mark included, holding message."""
        self._stub("curl", f"""#!/bin/bash
{{ printf 'host=curl'; printf '\\x1f%s' "$@"; printf '\\n'; }} >> {self.requests}
/usr/bin/cat > /dev/null
for a; do [ "$p" = --write-out ] && w=$a; p=$a; done
w=${{w#'\\n'}}
printf '%s\\n%s %s %s\\n000' 'partial' "${{w%% *}}" 7 '{message}'
exit 7
""")

    def test_ac1_a_curl_error_message_holding_a_protected_value_is_not_printed(self):
        self.failing_client("refused")
        res = self.run_with(200, b"{}")
        self.assertEqual(res.stderr, f"curl: (7) refused\n{NAME}: cell-retry: the request did not complete\n")
        self.failing_client(f"failed near {self.values[WRITER_KEYS[1]]}")
        res = self.run_with(200, b"{}")
        self.assert_no_leak(res)
        self.assertEqual((res.returncode, res.stdout, res.stderr),
                         (5, "", f"{NAME}: cell-retry: the request did not complete\n"))

    def test_ac1_a_protected_value_spanning_the_printed_curl_error_is_not_printed(self):
        # The value matches only once the code is framed as "(7)".
        self.values[WRITER_KEYS[1]] = "(7) refused"
        self.write_response(self.values)
        self.protected = (*self.protected[:-1], self.values[WRITER_KEYS[1]])
        self.failing_client("refused")
        res = self.run_with(200, b"{}")
        self.assert_no_leak(res)
        self.assertEqual((res.returncode, res.stdout, res.stderr),
                         (5, "", f"{NAME}: cell-retry: the request did not complete\n"))

    def test_ac3_a_client_killed_before_its_trailer_prints_no_body_line(self):
        # Body bytes end in a line shaped like a trailer whose code matches the
        # killed status (128 + 9); no trailer follows.
        self._stub("curl", f"""#!/bin/bash
{{ printf 'host=curl'; printf '\\x1f%s' "$@"; printf '\\n'; }} >> {self.requests}
/usr/bin/cat > /dev/null
printf '%s\\n%s\\n%s' 'partial' '137 body-fragment' '200'
kill -KILL $$
""")
        res = self.run_with(200, b"{}")
        self.assert_no_leak(res)
        self.assertEqual((res.returncode, res.stdout, res.stderr),
                         (5, "", f"{NAME}: cell-retry: the request did not complete\n"))

    def test_ac3_a_body_without_a_protected_value_is_printed_json_or_not(self):
        for payload in ('{"status":"done","a":["x"]}\n', "plain text, not JSON\n", '{"a":1} {"b":"two"}', ""):
            with self.subTest(payload=payload):
                self.assert_printed(self.run_with(200, payload.encode()), payload)
        res = self.run_with(500, b'{"error":"fixture"}')
        self.assertEqual((res.returncode, res.stdout), (4, '{"error":"fixture"}'))
        self.assertEqual(res.stderr, f"{NAME}: cell-retry: HTTP 500\n")

    def test_ac3_a_nul_byte_is_dropped_from_a_printed_body(self):
        res = self.run_with(200, b'{"a":"b"}\x00 tail')
        self.assert_printed(res, '{"a":"b"} tail')

    def test_ac3_withholds_an_escaped_value_under_a_repeated_key(self):
        value = self.values[WRITER_KEYS[1]]
        payload = '{"k":"first","k":"%s","k":"last"}' % self.escaped(value)
        self.assert_withheld(self.run_with(200, payload.encode()), 200)

    def test_ac3_withholds_an_escaped_value_in_an_object_key(self):
        payload = '{"%s":1}' % self.escaped(self.TOKEN)
        self.assert_withheld(self.run_with(200, payload.encode()), 200)

    def test_ac3_withholds_a_value_split_by_a_nul_byte(self):
        value = self.values[WRITER_KEYS[0]].encode()
        self.assert_withheld(self.run_with(200, b"x " + value[:3] + b"\x00" + value[3:] + b" y"), 200, nul=True)

    def test_ac3_withholds_a_value_in_a_body_that_is_not_json(self):
        self.assert_withheld(self.run_with(403, f"denied: {self.BOOT_SECRET} <html>".encode()), 403)

    def test_ac3_withholds_an_escaped_value_in_a_later_json_document(self):
        payload = '{"a":1}\n["ok","%s"]\n' % self.escaped(self.BOOT_ID)
        self.assert_withheld(self.run_with(200, payload.encode()), 200)

    def test_ac3_withholds_the_body_when_the_check_cannot_run(self):
        # The body decoder fails; the request itself still completes.
        stub = self.bin / "python3"
        stub.write_text(stub.read_text().replace("exec ", "exit 3\nexec ", 1))
        for status in (200, 500):
            with self.subTest(status=status):
                self.assert_withheld(self.run_with(status, b'{"status":"clean"}'), status)
        # Nesting too deep for the decoder to parse.
        stub.write_text(stub.read_text().replace("exit 3\n", "", 1))
        deep = b"[" * 100000 + b"1" + b"]" * 100000
        self.assert_withheld(self.run_with(200, deep), 200)

    def test_ac3_withholds_an_escaped_value_beside_a_lone_surrogate_escape(self):
        # Grammar-valid JSON: the lone surrogate escape must not end the check.
        value = self.escaped(self.values[WRITER_KEYS[1]])
        for payload in ('["%s","\\ud800"]' % value, '["\\ud800","%s"]' % value):
            with self.subTest(payload=payload):
                self.assert_withheld(self.run_with(200, payload.encode()), 200)

    def test_ac3_a_body_outside_the_strict_json_grammar_gets_the_text_check_only(self):
        # Leading zeros, NaN and Infinity are not JSON, so an escaped value is not decoded.
        value = self.escaped(self.values[WRITER_KEYS[1]])
        for extra in ("01", "NaN", "Infinity", "-Infinity"):
            payload = '["%s",%s]' % (value, extra)
            with self.subTest(extra=extra):
                self.assert_printed(self.run_with(200, payload.encode()), payload)
        # A JSON document followed by text that is not JSON: the whole text is not JSON.
        for payload in ('["%s"] trailing words' % value, '["%s"]\n01' % value):
            with self.subTest(payload=payload):
                self.assert_printed(self.run_with(200, payload.encode()), payload)

    def test_ac3_withholds_an_escaped_value_in_a_document_right_after_a_number(self):
        value = self.escaped(self.values[WRITER_KEYS[1]])
        for payload in ('1{"k":"%s"}' % value, '1"%s"' % value, '1["%s"]' % value):
            with self.subTest(payload=payload):
                self.assert_withheld(self.run_with(200, payload.encode()), 200)

    def test_ac3_withholds_an_escaped_value_beside_a_very_long_number(self):
        # Valid JSON however many digits a number has.
        value = self.escaped(self.values[WRITER_KEYS[1]])
        for number in ("9" * 5000, "0." + "9" * 5000, "1e" + "9" * 5000):
            with self.subTest(digits=len(number)):
                payload = '["%s",%s]' % (value, number)
                self.assert_withheld(self.run_with(200, payload.encode()), 200)

    def test_ac3_each_object_key_is_checked_once(self):
        # A long key over many leaves; checking the key again per leaf grows quadratically.
        payload = json.dumps({"k" * 40000: list(range(4000))})
        start = time.monotonic()
        self.assert_printed(self.run_with(200, payload.encode()), payload)
        self.assertLess(time.monotonic() - start, 15)


class WriterRefuses(WriterCase):
    """AC3: input outside the grammar exits non-zero before any lookup or request."""

    def test_zero_arguments(self):
        self.assert_refused()

    def test_empty_arguments(self):
        for args in (
            [""],
            ["me", ""],
            ["ping", ""],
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
            ["ping"],
            ["ping", "acct-42", "extra"],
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
            ["ping", "-acct"],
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
            ["cell-retry", "h", "--env", "dev", "--env", "dev"],
            ["cell-delete-failed", "h", "--env", "dev", "--keep-backups", "--env", "devstage"],
            ["cell-remove", "h", "--keep-backups", "--env", "dev", "--keep-backups"],
            ["cell-remove", "h", "--keep-backups", "--keep-backups"],
            ["cell-delete-failed", "h", "--remove-backups", "--remove-backups"],
            # conflicting
            ["cell-remove", "h", "--keep-backups", "--remove-backups"],
            ["cell-delete-failed", "h", "--remove-backups", "--keep-backups"],
            ["cell-delete-failed", "h", "--remove-backups", "--env", "dev", "--keep-backups"],
            # a flag before the positionals, or a positional after a flag
            ["cell-create", "--env", "dev", "small-1", "home"],
            ["cell-create", "small-1", "--env", "dev", "home"],
            ["cell-create", "small-1", "home", "--env", "dev", "large"],
            ["cell-remove", "--keep-backups", "h"],
            ["cell-retry", "h", "--env", "dev", "extra"],
            ["cell-remove", "h", "--env", "dev", "--keep-backups", "extra"],
            ["tenant-deprovision", "--env", "dev", "t"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_env_on_a_command_that_does_not_take_it(self):
        for args in (
            ["me", "--env", "dev"],
            ["ping", "acct-42", "--env", "dev"],
            ["job-resume", "j", "--env", "dev"],
            ["qa-cancel-run", "j", "deploy", "--env", "devstage"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_backup_flags_on_a_command_that_does_not_take_them(self):
        for args in (
            ["me", "--keep-backups"],
            ["ping", "acct-42", "--keep-backups"],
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
                            ["deprovision-retry", "t"], ["cell-retry", "h"],
                            ["cell-delete-failed", "h", "--keep-backups"],
                            ["cell-remove", "h", "--remove-backups"]):
                with self.subTest(command=command[0], value=value):
                    self.assert_refused(*command, "--env", value)

    def test_env_without_its_value(self):
        for args in (
            ["cell-create", "small-1", "home", "--env"],
            ["cell-create", "small-1", "home", "large", "--env"],
            ["tenant-deprovision", "t", "--env"],
            ["deprovision-retry", "t", "--env"],
            ["cell-retry", "h", "--env"],
            ["cell-delete-failed", "h", "--keep-backups", "--env"],
            ["cell-remove", "h", "--env", "--keep-backups"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_env_value_written_as_one_word(self):
        for args in (
            ["cell-create", "small-1", "home", "--env=dev"],
            ["tenant-deprovision", "t", "--env=devstage"],
            ["deprovision-retry", "t", "--env=dev"],
            ["cell-retry", "h", "--env=dev"],
            ["cell-delete-failed", "h", "--keep-backups", "--env=dev"],
            ["cell-remove", "h", "--env=dev", "--keep-backups"],
            ["cell-create", "small-1", "home", "--env", "=dev"],
        ):
            with self.subTest(args=args):
                self.assert_refused(*args)

    def test_missing_backup_flag(self):
        self.assert_refused("cell-delete-failed", "qa-cell-01.dev.example")
        self.assert_refused("cell-remove", "qa-cell-01.dev.example")
        self.assert_refused("cell-delete-failed", "qa-cell-01.dev.example", "--env", "devstage")
        self.assert_refused("cell-remove", "qa-cell-01.dev.example", "--env", "devstage")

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
            lambda c: ["ping", "acct" + c + "42"],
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
            ["ping", ".."],
            ["/usr/bin/id"],
            ["../etc/passwd"],
            ["cell-retry", "../etc/passwd"],
            ["job-resume", "a/b"],
            ["ping", "a/b"],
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
            # <jobId> <tenantId> <accountId>: [A-Za-z0-9][A-Za-z0-9-]{0,63}
            ["ping", "acct_42"],
            ["ping", "acct.42"],
            ["ping", "a" * 65],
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
        self.origin.requests.clear()
        self.origin.server_names.clear()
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
                self.assert_contract_request(self.assert_accepted_result(res, words), words)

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
                        "cell-create small-1 home --env=dev", "",
                        "ping", "ping acct-42 extra", "ping acct_42", "ping -acct"):
            with self.subTest(command=command):
                res = self.run_dispatcher(command)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(self.handoff_calls(), [])
                self.assertEqual(self.request_log(), "")
                self.assertEqual(self.origin.requests, [])

    def test_ping_through_dispatcher_prints_pong_and_exits_4_on_api_refusal(self):
        account_id = "3f2b8c1e-5d4a-4c7b-9e1f-0a2b3c4d5e6f"
        self.origin.response = (200, {"Content-Type": "text/plain"}, b"pong")
        res = self.run_dispatcher(f"ping {account_id}")
        self.assertEqual(
            self.handoff_calls(),
            [["--non-interactive", "-u", "root", "--", str(self.writer), "ping", account_id]],
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, "pong")
        self.assertEqual(res.stderr, "")
        self.assertEqual(json.loads(self.origin.requests[0]["body"]), {"accountId": account_id})

        for bad_id, status, payload in (
            (account_id, 403, b'{"code":"not_qa_fixture"}'),
            ("a" * 37, 400, b'{"code":"invalid_request"}'),
            ("a" * 64, 400, b'{"code":"invalid_request"}'),
        ):
            with self.subTest(bad_id_len=len(bad_id), status=status):
                self.origin.response = (status, {"Content-Type": "application/json"}, payload)
                res = self.run_dispatcher(f"ping {bad_id}")
                self.assertEqual(
                    self.handoff_calls(),
                    [["--non-interactive", "-u", "root", "--", str(self.writer), "ping", bad_id]],
                )
                self.assertEqual(res.returncode, 4, res.stderr)
                self.assertEqual(res.stdout, payload.decode())
                self.assertEqual(res.stderr, f"{NAME}: ping: HTTP {status}\n")
                self.assertEqual(json.loads(self.origin.requests[0]["body"]), {"accountId": bad_id})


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
