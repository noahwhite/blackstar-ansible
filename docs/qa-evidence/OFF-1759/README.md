# OFF-1759 QA evidence

Deployment review of "Give the QA runner a dispatcher-only writer account".

- Build: blackstar-ansible `main` b26710e (merge of PR #70, reviewed head b880fe5), applied by the owner's Ansible run.
  The deployed `/usr/local/sbin/qa-operator-dispatcher`, `/etc/sudoers.d/officina-qa-operator` and the unchanged `/etc/sudoers.d/officina-qa` are byte-identical (SHA-256) to b26710e, with the role's owners and modes.
- Environment: `officina-qa-runner-1` (QA runner, dev tier), reached as root over Tailscale SSH; every `qa-operator` check ran through `runuser`, `su` or a pty login as that account.
- Fixtures: none; no probe performed a mutation, and no QA check read a file in `/etc/officina-qa`.
  Only the `qa-canary` regression run read `infisical.env`, through its root-owned wrapper, to log in to Infisical.
- Verified: 2026-12-11, 14:02Z to 14:08Z.
- Raw assertion output (sanitized: no values) is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | blackstar-ansible has no CI; its guard, `python3 -m unittest discover -s tests -v` at b26710e, ran 118 tests, OK, 1 skipped (`ALLOY_BIN` unset). The story committed five files: the role defaults, the dispatcher, the sudoers entry, the role tasks and the new test module. |
| AC2 | Met | The login shell of `qa-operator` is the dispatcher and its password is locked. `runuser -l`, a pty login through `script` and `su -` each print the dispatcher's usage line and exit 1; the shell commands on their stdin never run. Fourteen invalid invocations (among them no arguments, `-i`, `-l`, `-s`, `-lc me`, `-c me extra` and `--login`) and a login-style `argv[0]` exit 1. `BASH_ENV`, `ENV`, an exported function and `SHELLOPTS=xtrace` have no effect. Under `strace`, no program runs besides `runuser` and the dispatcher. |
| AC3 | Met | `/etc/officina-qa` is `root:root 0700`. As `qa-operator`, on the directory itself, `ls`, `ls -la`, `find`, `test -r`, `test -w`, `test -x` and `cd` are refused. On paths inside it, `cat`, `head -c1` and `stat` of `infisical.env`, `test -r` and `test -w` of it, and `cat` of `writer-infisical.env` (absent until OFF-1702) are refused, and creating an entry with `touch`, `mkdir` or `ln -s` is refused. `sudo -n ls` of the directory is refused, and no probe entry was left in it. |
| AC4 | Met | 149 inputs covering every class the criterion lists each exit 1 with a dispatcher refusal. Under `strace`, all 149 execute no program besides `runuser` and the dispatcher, and no sentinel file appears. An allowlisted command, as a control, does reach `env -i` and `sudo`. |
| AC5 | Met | `qa-operator` is in its own group only and in no `sudo`, `docker`, `adm`, `lxd`, `wheel`, `disk` or `shadow` group. Its one sudoers entry runs `/usr/local/sbin/qa-operator-write` as root with `env_reset, !setenv, !env_keep`, no `SETENV` and no wildcard; the file is `root:root 0440` and `visudo -cf` accepts it. `sudo -l` lists only that grant, and every other `sudo`, `sudoedit` and `su` form is refused. The dispatcher, its directories, the sudoers files, `sudo`, `env`, `bash`, the loader, NSS, PAM and shell configuration are not writable by `qa-operator`. |
| DoD | Met | The 37 new dispatcher tests pass at b26710e within the 118-test suite. PR #70 carries a review of record (Gemini 4 Neon High reviewer, Opus 5.5 adjudicator) on its merged head b880fe5. Docs are not applicable: the runbook belongs to OFF-1893. A staging check is not needed: there is one QA runner and no staged copy of it. The `qa` account is unchanged and `qa-canary` as `qa` passed every lane after the probes, so no regression was found. |

## Notes

The writer wrapper `/usr/local/sbin/qa-operator-write` belongs to OFF-1892 and is not yet installed, so an allowlisted command currently ends at `sudo: /usr/local/sbin/qa-operator-write: command not found`.
Every login prints `cannot change directory to /home/qa-operator` on stderr because the account has no home directory; this is cosmetic.
