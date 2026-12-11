# OFF-1894 QA evidence

Deployment review of "Load the QA writer credential from Infisical without exposing it".

- Build: blackstar-ansible `main` 9cd1e9a (merge of PR #74, reviewed head e88bffa), applied by the owner's Ansible run.
  The deployed `/usr/local/sbin/qa-operator-write` and `/usr/local/lib/officina-qa/qa-lib.sh` are byte-identical (SHA-256) to 9cd1e9a.
- Environment: `officina-qa-runner-1` (QA runner, dev tier), reached as root over Tailscale SSH.
- Fixtures: none; every credential value was a synthetic stand-in, and no QA probe read a real credential.
  The writer bootstrap file `/etc/officina-qa/writer-infisical.env` is absent on the host, as delivered.
  Only the `qa-canary` smoke run read `infisical.env`, through root-owned code, to log in to Infisical and read its lane credentials.
- Method: the unmodified deployed wrapper ran at its installed path inside a private mount namespace.
  In that namespace, tmpfs covered `/etc/officina-qa` and `/root`, and a recording stub was bind-mounted over `/usr/bin/infisical`.
  Each run was traced with `strace -ff` (execve, connect, open, openat) over the whole process tree.
  The runs used three modes: root directly, through the `qa-operator` dispatcher, and `sudo` as `qa-operator` directly.
  After the namespace exited, the host had no leftover mounts, the same `/etc/officina-qa` entries and an unchanged Infisical CLI hash.
- Verified: 2026-12-11, 22:38Z to 22:45Z.
- Raw assertion output (sanitized: stand-in names only, no values) is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | 37 runs exit 1, with "Infisical login failed" or "reading the writer credentials failed" and no program besides the wrapper's own tools. The stub runs cover a failed login, an empty token, a failed lookup, valid JSON followed by a non-zero exit, and missing, empty, null, numeric and duplicate keys. They also cover a non-array, two documents, an empty body, and NUL, CR, LF, TAB, 0x01, 0x1B, 0x1F and 0x7F in each secret, and the root stub runs open no AF_INET or AF_INET6 socket. The real CLI against an unresolvable host also exits 1, and its only connects are DNS lookups to the local resolver. |
| AC2 | Met | 6 runs (3 root, 2 dispatcher, 1 `sudo`) each make one login and one lookup with the exact expected arguments. The bootstrap ID and secret, then the token, reach the CLI only through its environment. Each exits 3 with "accepted; no request is sent" and runs nothing beyond `bash`, `env`, `stat`, `infisical` and `jq`. The root runs open no AF_INET or AF_INET6 socket. |
| AC3 | Met | 42 runs exit 1 and never run Infisical. The non-regular cases are an absent file (also the live host, through the dispatcher), mode 000, mode 200, a symlink, a directory, a FIFO and a character device. The malformed cases are CR, a non-assignment, an invalid name, an unclosed quote, `$`, `\` or a backtick in double quotes, an unquoted `~`, text after the value, `#` without a blank, and each of the six keys missing, empty or quoted-empty. The wrapper never opens a non-regular or mode-000 file, and the FIFO did not block. |
| AC4 | Met | No stand-in value appears in any program's arguments, the wrapper's stdout or its stderr, across all 85 runs and the host run. The failing stubs print stand-ins on their own stdout and stderr, so the wrapper also discards child output. A self-test shows each detector registers its event. |
| DoD | Met | `python3 -m unittest discover -s tests -v` at 9cd1e9a ran 158 tests, OK, 1 skipped (`ALLOY_BIN` unset), including the 40 writer tests. PR #74 carries a review of record (Gemini 4 Neon High reviewer, Opus 5.5 adjudicator) on its merged head e88bffa. Docs are not applicable beyond the wrapper's header comment: the runbook belongs to OFF-1893. A staging check is not needed: there is one QA runner and no staged copy of it. `qa-canary` passed every lane, and the dispatcher still reaches the writer, so no regression was found. |

## Notes

In the dispatcher and `sudo` runs, `sudo` itself makes a DNS lookup to the local resolver before it runs the wrapper.
The no-socket assertion therefore applies to root runs only.
The stub-mode dispatcher and `sudo` runs each show one socket, the same count as a `sudo` run the wrapper refuses for grammar before it reads anything.
Live proof with a real writer credential belongs to OFF-1702.
