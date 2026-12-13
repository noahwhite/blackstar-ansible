# OFF-1895 QA evidence

Deployment review of "Send allowlisted QA writer requests only to the fixed dev-tier admin origin".

- Build: blackstar-ansible `main` fe22061 (merge of PR #78, reviewed head 67398c8), applied by the owner's `qa-runner.yml` run.
  The deployed `/usr/local/sbin/qa-operator-write`, `/usr/local/sbin/qa-operator-dispatcher`, `/usr/local/lib/officina-qa/qa-lib.sh` and `/etc/sudoers.d/officina-qa-operator` are byte-identical (SHA-256) to fe22061.
- Environment: `officina-qa-runner-1` (QA runner, dev tier), reached as root over Tailscale SSH; every `qa-operator` run went through `runuser`.
- Fixtures: none; every writer credential value was a synthetic stand-in, and no writer probe read a real credential.
  The stand-in writer ID and secret carry double quotes, backslashes, runs of spaces and `#;=`.
  The writer bootstrap file `/etc/officina-qa/writer-infisical.env` is absent on the host, as delivered (OFF-1702).
  Only the `qa-canary` regression run read `infisical.env`, through root-owned code, to log in to Infisical and read its read-only lane credentials.
- Method: the unmodified deployed wrapper, dispatcher, library, sudoers entry and `/usr/bin/curl` 8.5.0 ran inside `unshare --mount --net --propagation private`, a namespace with loopback only.
  These stand-ins were bind-mounted in the namespace only: an Infisical CLI stub, the writer bootstrap file, an `/etc/hosts` that points `admin.dev-officina.work` and `evil.example` at 127.0.0.1, the system CA bundle plus a stand-in CA, and a `/root` holding hostile `.curlrc`, `.config/curlrc` and `.netrc` files.
  A recording HTTPS stand-in origin on 127.0.0.1:443 logged each request's method, target, headers, body and TLS server name (SNI), and a TCP trap on 127.0.0.1:3128 logged any proxy connection.
  The cases ran in three modes: through the `qa-operator` dispatcher, as `sudo` from `qa-operator` directly, and as root.
  The expected requests come from the story's request contract table.
- Verified: 2026-12-13, 04:20Z to 04:25Z.
- Raw assertion output (stand-in values only), the guard output and a self-contained evidence page are attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | 40 of 40 cases: the 20 command and option forms, each through the dispatcher and through `sudo` directly. Each sent exactly one request with the contract method, path and JSON body. `Content-Type: application/json` appeared exactly when a body was sent, `me` and `job-resume` sent no body, and the bodyless `job-resume` POST carried `Content-Length: 0`. `CF-Access-Client-Id` and `CF-Access-Client-Secret` each appeared once and matched the stand-ins byte for byte. |
| AC2 | Met | 67 of 67 cases. Every request carried SNI and `Host` `admin.dev-officina.work` in origin form. 301, 302, 303, 307 and 308 responses pointing to the same origin or to `evil.example` caused no second request. Upper- and lower-case caller proxy variables, `CURL_HOME`, `XDG_CONFIG_HOME`, `NETRC`, `HOME`, `CURL_CA_BUNDLE`, `SSL_CERT_FILE`, `SSL_CERT_DIR` and `SSLKEYLOGFILE`, plus the hostile `/root` files, changed nothing: no proxy connection, no `Authorization` header, no curlrc header and no key log. An origin presenting a rogue-CA certificate was refused with exit 5, even with caller CA overrides and an `insecure` line in the hostile curlrc. 34 hostile argument forms, such as `--url`, `-x`, `--config`, `host:port`, URL, path, query and fragment words and `--env prod`, exit 1 with no request. A host-shaped `cell-retry evil.example` went to the fixed origin, with `evil.example` only as `hostName` in the body. |
| AC3 | Met | 57 of 57 cases. 200, 201, 202, 204, 206 and 299 exit 0 and print the response body. 300 to 308, 400, 401, 403, 404, 405, 409, 422, 429, 500, 502, 503 and 504 exit 4. An empty reply, a truncated body, an untrusted certificate and a refused connection exit 5. |
| AC4 | Met | `python3 -m unittest discover -s tests -v` at fe22061 ran 198 tests, OK, 1 skipped (`ALLOY_BIN` unset, pre-existing). The story names this suite as the only repository guard, and the repository has no CI or lint configuration. |
| DoD | Met | AC1 to AC4 are met. PR #78 changes `tests/test_qa_operator_write.py`, and its 50 tests pass at fe22061. PR #78 carries a review of record on 2e6a319 and a delta review of record on its merged head 67398c8. The wrapper's header comment documents the fixed origin, the curl configuration, redirects and exit codes; the runbook is not in this slice. A staging check is not needed beyond this run: there is one QA runner and no staged copy of it. The dispatcher is unchanged, and `qa-canary` passed every lane except Paddle (HTTP 403, tracked as OFF-1911), so no regression was found. |

## Notes

The 164 namespace cases are 40 for AC1, 67 for AC2 and 57 for AC3.
On the real host, outside the namespace, the dispatcher and direct `sudo` handoffs both exit 1 with "cannot read the writer credential file" and send no request, because the writer credential is not yet delivered.
A live request with a real writer credential belongs to OFF-1702, and keeping credentials out of output belongs to OFF-1904.
`sudo` printed "unable to resolve host" inside the namespace because the namespace has no DNS; the wrapper does not print it.
