# OFF-1894 QA evidence

Deployment review of "Load the QA writer credential from Infisical without exposing it".

- Build: blackstar-ansible `main` 9cd1e9a (merge of PR #74, reviewed head e88bffa), applied by the owner's Ansible run.
  The deployed `/usr/local/sbin/qa-operator-write` and `/usr/local/lib/officina-qa/qa-lib.sh` are byte-identical (SHA-256) to 9cd1e9a.
- Environment: `officina-qa-runner-1` (QA runner, dev tier), reached as root over Tailscale SSH; every `qa` and `qa-operator` run went through `runuser`.
- Fixtures: none; every credential value was a synthetic stand-in, and no QA probe read a real credential.
  The writer bootstrap file `/etc/officina-qa/writer-infisical.env` is absent on the host, as delivered.
  Only the `qa-canary` smoke run read `infisical.env`, through root-owned code, to log in to Infisical and read its lane credentials.
- Method: the unmodified deployed wrapper ran at its installed path inside a private mount namespace, with tmpfs over `/etc/officina-qa` and `/root`.
  For the stub runs, a recording stub was bind-mounted over `/usr/bin/infisical`; for the real-CLI runs, the stub was unmounted.
  Each run was traced with `strace -ff` (execve, connect, open, openat) over the whole process tree.
  The runs used three modes: root directly, through the `qa-operator` dispatcher, and `sudo` as `qa-operator` directly.
  After the namespace exited, the host had no leftover mounts, the same `/etc/officina-qa` entries and an unchanged Infisical CLI hash.
- Verified: 2026-12-11, 22:38Z to 22:45Z.
- Raw assertion output (sanitized: stand-in names only, no values), including the canary output, is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | 37 runs exit 1, with "Infisical login failed" or "reading the writer credentials failed", and run no program outside the allowlist in Notes. The stub runs cover a failed login, an empty token, a failed lookup, valid JSON followed by a non-zero exit, and missing, empty, null, numeric and duplicate keys. They also cover a non-array, two documents, an empty body, and NUL, CR, LF, TAB, 0x01, 0x1B, 0x1F and 0x7F in each secret, and the root stub runs make no AF_INET or AF_INET6 connect. The real CLI against an unresolvable host also exits 1, and its only connects are DNS lookups to the local resolver. |
| AC2 | Met | 6 runs (3 root, 2 dispatcher, 1 `sudo`) each make one login and one lookup with the exact expected arguments. The bootstrap ID and secret, then the token, reach the CLI only through its environment. Each exits 3 with "accepted; no request is sent" and runs no program outside the allowlist in Notes. The root runs make no AF_INET or AF_INET6 connect. |
| AC3 | Met | 42 runs exit 1, never run Infisical and run no program outside the allowlist in Notes. The 36 root runs and the real-CLI absent run make no AF_INET or AF_INET6 connect. The absent case includes the live host, through the dispatcher. The unreadable cases are mode 000 and mode 200, and the non-regular cases are a symlink, a directory, a FIFO and a character device. The malformed cases are CR, a non-assignment, an invalid name, an unclosed quote, `$`, `\` or a backtick in double quotes, an unquoted `~`, text after the value, `#` without a blank, and each of the six keys missing, empty or quoted-empty. The wrapper never opens an unreadable or non-regular file, and the FIFO did not block. |
| AC4 | Met | No stand-in value appears in any program's arguments, the wrapper's stdout or its stderr, across the 85 namespace runs and the host run. The failing stubs print stand-ins on their own stdout and stderr, so the wrapper also discards child output. A self-test shows each detector registers its event. |
| DoD | Met | `python3 -m unittest discover -s tests -v` at 9cd1e9a ran 158 tests, OK, 1 skipped (`ALLOY_BIN` unset), including the 40 writer tests. PR #74 carries a review of record (Gemini 4 Neon High reviewer, Opus 5.5 adjudicator) on its merged head e88bffa. Docs are not applicable beyond the wrapper's header comment: the runbook belongs to OFF-1893. A staging check is not needed: there is one QA runner and no staged copy of it. `qa-canary` passed every lane, and the dispatcher still reaches the writer, so no regression was found. |

## Notes

The 85 namespace runs are 37 for AC1, 6 for AC2, 41 for AC3 and one `sudo` grammar-refusal baseline; the host run is the 42nd AC3 run.
The program allowlist is the wrapper, `env`, `bash`, `stat`, `infisical` and `jq`, plus the entry chain that runs before the wrapper: `runuser`, `sudo` and the dispatcher in dispatcher mode, and `runuser` and `sudo` in `sudo` mode.
The trace records `connect`, not `socket`, so the network claims are about connect calls; every request needs one.
In the dispatcher and `sudo` runs, `sudo` itself makes a DNS lookup to the local resolver before it runs the wrapper.
The no-connect assertion therefore applies to root runs only.
The stub-mode dispatcher and `sudo` runs each show one connect, the same count as the baseline, which the wrapper refuses for grammar before it reads anything.
Live proof with a real writer credential belongs to OFF-1702.
