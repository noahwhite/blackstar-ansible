# OFF-1701 QA evidence

Deployment review of "Remove agent root access to the QA runner".

- Build: blackstar-ansible `main` 129b657, the merge of PR #83 (reviewed head b28ea62).
- Environment: `officina-qa-runner-1` (VM 8006) on the officina tailnet, booted 2026-12-15 16:12:21Z after the owner's single-tag re-enrollment.
- Method: every probe ran from the agent container node `claude-dev` (`tag:claude-dev`) through `tailscale ssh`, unless a row names the owner's run.
- Fixtures: none; the SSH identities used were `root`, `qa` and `qa-operator`.
- Credentials: only the `qa-canary` run used real credentials, the read-only `/qa` lane keys, which the root-owned wrapper fetches at run time and does not print.
- Verified: 2026-12-15, 16:21Z to 16:25Z.
- The sanitized raw assertion output is attached to the Linear story; it holds no credential.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | The owner's `qa-runner.yml` run as root from blacksun after the reboot ended ok=31 changed=0 unreachable=0 failed=0 skipped=15. |
| AC2 | Met | `sudo -n /usr/local/sbin/qa-canary` as `qa` at 16:22:12Z printed: portal login 200 with a session cookie; console `me` 200 (machine, read-only), `operators` 200 and mutation 403; Loki labels 200, Loki dev query 200 (68 series) and Tempo echo 200; Paddle sandbox `event_types` 200 (58 types); GitHub read ok and write denied; Linear read ok. |
| AC3 | Met | `tailscale ssh root@officina-qa-runner-1 id -u` and a session with no command both exited 255 with "tailnet policy does not permit you to SSH as user "root"" and printed nothing on stdout. |
| AC4 | Met | `id -u` as `root` printed 0 and exited 0 on `officina-runner-1` to `officina-runner-8`, each tagged `tag:officina-ci` only. |
| AC5 | Met | `python3 -m unittest discover -s tests` at 129b657 ran 221 tests, OK, with 1 skipped because `ALLOY_BIN` is unset. The repository has no CI or lint configuration, so this suite is its only guard. |
| AC6 | Met | The guest's own `Self.Tags` and its tailnet peer record both read `tag:officina-qa-runner` only. The enrollment unit started at 16:12:27Z and ended active, with result success and exit status 0. |
| DoD: all AC met | Met | AC1 to AC6. |
| DoD: tests | Met | See AC5; the enrollment tests now pin the single QA tag on VM 8006. |
| DoD: review | Met | PR #83 carries a review of record on b28ea62, whose tree matches the merge. |
| DoD: docs | Met | The merge updates the root-access comments in the QA inventory, the playbook, the user-data template and the role defaults, the enrollment tag set described in `site.yml`, and the Infisical reachability comment in the qa-runner tasks. |
| DoD: staging | Not needed | The homelab QA runner has no staging tier. |
| DoD: no regressions | Met | The canary passed every lane, see AC2, and the CI runners keep root and their tag. `qa` logs in, and `qa-operator` reaches its dispatcher, which refuses `id` as designed. |

## Notes

AC1 rests on the owner's recorded run, which the criterion names; the agent container has no Ansible and no root path to the guest.
The installed `tailscale-auth.service` is mode 600 and owned by root, so `qa` could not compare it with the template.
The post-reboot tag set and the unit's successful run stand in for that comparison.
`officina-runner-8` (VM 8009) is not in the `runner_vms` list at 129b657; it comes from commit 417f46b on the unmerged branch `feat/runner-8-pve05`.
The Paddle sandbox lane returned 200 in this run, where OFF-1914 recorded a 403; OFF-1911, which tracks that 403, is still open.
