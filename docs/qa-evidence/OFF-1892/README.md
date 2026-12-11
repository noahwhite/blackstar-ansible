# OFF-1892 QA evidence

Deployment review of "Add the QA writer wrapper behind the qa-operator dispatcher".

- Build: blackstar-ansible `main` dd866a8 (merge of PR #72, reviewed head 8576897), applied by the owner's Ansible run.
  The deployed `/usr/local/sbin/qa-operator-write`, `/usr/local/lib/officina-qa/qa-lib.sh`, `/usr/local/sbin/qa-operator-dispatcher` and `/etc/sudoers.d/officina-qa-operator` are byte-identical (SHA-256) to dd866a8.
- Environment: `officina-qa-runner-1` (QA runner, dev tier), reached as root over Tailscale SSH; every `qa-operator` check ran through `runuser`.
- Fixtures: none; no probe performed a mutation, and no QA probe read a file in `/etc/officina-qa`.
  Only the two canary runs (the `/opt/qa/canary.sh` smoke as root and the `qa-canary` regression run as `qa`) read `infisical.env`, through root-owned code, to log in to Infisical and read their lane credentials.
  Those Infisical calls and the canary's read-only lane checks are the only requests the run sent.
- Verified: 2026-12-11, 20:43Z to 20:47Z.
- Raw assertion output (sanitized: no values) is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | blackstar-ansible has no CI; its guard, `python3 -m unittest discover -s tests -v` at 8576897 (tree identical to dd866a8), ran 152 tests, OK, 1 skipped (`ALLOY_BIN` unset). The story changed four files: the wrapper, the role tasks, the dispatcher test and the new writer test module. PR #72 records the tested commit and the result. |
| AC2 | Met | The wrapper is a regular file at `/usr/local/sbin/qa-operator-write`, `root:root 0755`, not setuid, in `root:root 0755` directories. It is the exact path the `qa-operator` sudoers entry names, `visudo -cf` accepts that file, and `sudo -l -U qa-operator` lists only it. The dpkg log for the day shows only the 06:02Z unattended upgrades, before the 20:40Z converge, so no package was installed. `RoleInstallsTheWrapper` asserts the task, the path, the owner and the mode. |
| AC3 | Met | 73 refusal inputs cover every class the criterion lists. Each ran twice under `strace -f`: as root directly with a caller environment, and as `qa-operator` through `sudo` directly, bypassing the dispatcher. All 146 runs exit 1 with a `refusing:` line, run no program besides `env` and `bash`, open no AF_INET or AF_INET6 socket and open nothing in `/etc/officina-qa`. 13 valid inputs, including the 64-character slug and 253-character host boundaries, exit 3 with "accepted; no request is sent" in both modes. A self-test of the probe shows each counter detects its event. |
| DoD | Met | The writer and dispatcher tests pass in the 152-test run. PR #72 carries a review of record (Gemini 4 Neon High reviewer, Opus 5.5 adjudicator) on its merged head 8576897. Docs are not applicable beyond the role's inline comments: the runbook belongs to OFF-1893. A staging check is not needed: there is one QA runner and no staged copy of it. Through the dispatcher, valid commands reach the writer and invalid ones are refused, `qa-operator` still cannot read `/etc/officina-qa`, the `qa` account's grants and wrappers are unchanged, and `qa-canary` passed every lane, so no regression was found. |

## Notes

In the `sudo` runs, `sudo` itself makes a DNS lookup to the local resolver before it runs the wrapper.
The AC3 counters therefore exclude the `runuser` and `sudo` processes and count everything from the wrapper's exec on.
