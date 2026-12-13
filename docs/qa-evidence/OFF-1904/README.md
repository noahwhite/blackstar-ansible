# OFF-1904 QA evidence

Deployment review of "Keep credential values out of the QA writer wrapper's arguments and output".

- Build: blackstar-ansible `main` d210823 (merge of PR #81, reviewed head 840595c), applied by the owner's `qa-runner.yml` run.
  The deployed `/usr/local/sbin/qa-operator-write`, `/usr/local/lib/officina-qa/qa-lib.sh` and `/usr/local/sbin/qa-operator-dispatcher` are byte-identical (SHA-256) to d210823.
- Environment: `officina-qa-runner-1` (QA runner, dev tier), reached as root over Tailscale SSH.
- Fixtures: none; all five protected values were synthetic stand-ins, and no probe read or used a real QA credential.
  Only the `qa-canary` regression run used the real read-only `/qa` credentials, inside the installed root-owned wrapper, which prints status codes only.
  Each stand-in carries a marker plus double quotes, backslashes and spaces.
- Method: the unmodified deployed wrapper ran as root inside `unshare --mount --net --propagation private`, a namespace with loopback only.
  These stand-ins were bind-mounted in the namespace only: a directory over `/etc/officina-qa` holding only a stand-in writer bootstrap file, an Infisical CLI stub, an `/etc/hosts` that points `admin.dev-officina.work` at 127.0.0.1, and the system CA bundle plus a stand-in CA.
  The Infisical stub checked that it received the bootstrap values and the token in its environment, and wrote all five stand-ins to its own stderr on every call.
  A stand-in HTTPS origin on 127.0.0.1:443 served each case's status and body, and checked that the request's `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers matched the writer stand-ins.
  Every case ran under `strace -f -qq -e trace=execve -e signal=none -xx -s 1000000`, which hex-encodes every string and truncates none below 1,000,000 bytes, and every argument of every process started was decoded and searched for the stand-ins.
  A control process that put a stand-in in a child's argument and on stdout was flagged by the same check.
  The `qa-names` regression ran in a separate namespace of the same kind, with a directory over `/etc/officina-qa` holding only an `infisical.env` copied from the stand-in bootstrap file, and the same Infisical stub returning two stand-in key names; that run's `strace` also passed `-v` to decode each child's environment.
- Verified: 2026-12-13; the deployed-build check ran first, the namespace runs and the suite ran from 14:40Z to 14:44Z, and `qa-canary` ran at 16:31Z.
- Raw assertion output (stand-in values only) and a self-contained evidence page are attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | 45 of 45 cases covering grammar refusal, credential failure, 2xx responses, 4xx and 5xx responses and no completed response. None of the five stand-ins appeared in stdout, stderr or any argument of any process the wrapper started. The processes started were `bash`, `env`, `stat`, `jq`, `curl`, `python3` and the Infisical CLI. All 37 requests that reached the origin carried the writer stand-ins as headers, so the values were in use. |
| AC2 | Met | `python3 -m unittest discover -s tests -v` at d210823 ran 221 tests, OK, 1 skipped (`ALLOY_BIN` unset, pre-existing). The repository has no other guard, CI or lint configuration. |
| AC3 | Met | Each of the five values, sent exactly and JSON-escaped in 200, 403 and 500 responses, was withheld with `qa-operator-write: <command>: response body withheld`. Bodies with a JSON-escaped value under a repeated key, as an object key, in a second JSON document or deep in nesting were withheld, as were a literal value split by a NUL byte and a literal value in a non-JSON body. A body nested 100,000 levels deep, which the check cannot decode, was withheld. Clean JSON, text, multi-document and NUL-carrying bodies were printed byte for byte with NUL bytes removed. Exit statuses 0 and 4 and the `HTTP <code>` line did not change when a body was withheld. A truncated body, an empty reply and a refused connection printed no body and exited 5. |
| DoD | Met | AC1 to AC3 are met. PR #81 extends `tests/test_qa_operator_write.py`, and the suite passes at d210823. PR #81 carries a review of record on its merged head 840595c. The wrapper's header comment documents the protected values, the body check, the withheld line and the exit statuses; no runbook covers the wrapper. A staging check is not needed beyond this run: there is one QA runner and no staged copy of it. The deployed `qa-names`, which shares the changed `qa-lib.sh` login, ran against stand-ins with exit 0, key names only and empty stderr, and no `QA_BOOTSTRAP_*` variable reached any child. The installed `qa-canary`, run as `qa` through `sudo` at 16:31Z, passed every lane except Paddle (HTTP 403, tracked as OFF-1911), so no regression was found. |

## Notes

A curl error message holding a protected value was not exercised live, because curl does not quote header values in its messages.
An escaped value in a body that is not wholly JSON is the story's accepted open risk, so it was not tested as a failure.
Bash prints its own "ignored null byte" warning for a body that carries a NUL byte; it holds no value.
