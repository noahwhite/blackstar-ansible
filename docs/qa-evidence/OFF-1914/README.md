# OFF-1914 QA evidence

Deployment review of "Enroll the QA runner on its own tailnet tag and verify agent access".

- Build: blackstar-ansible `main` 5d3b7d2.
  The installed `tailscale-auth.service` on the guest, with its ExecStart line left out, has the same SHA-256 prefix (a45b31839eaa8429) as the unit the role template renders at 5d3b7d2.
  Its `--hostname` and `--advertise-tags` arguments match the VM 8006 entry in `roles/github-runner-vm/defaults/main.yml`.
- Environment: `officina-qa-runner-1` (VM 8006) on the officina tailnet.
- Method: every probe ran from the agent container node `claude-dev` (`tag:claude-dev`) as `ssh -T` sessions served by the guest's Tailscale SSH, unless a row names the owner's run.
- Fixtures: none; the SSH identities used were `qa`, `qa-operator` and `root`.
- Smoke: `/opt/qa/canary.sh` ran as `root` without the `qa-canary` wrapper and exited 0.
  In that mode it reads `/etc/officina-qa/infisical.env` and fetches the `/qa` lane credentials from Infisical at run time; it printed none of them.
  The portal, console, backend, GitHub and Linear lanes were green.
  The Paddle lane's 403 predates the rollout, is tracked as OFF-1911, and is outside this story's criteria.
- Verified: 2026-12-13, 05:12Z to 05:20Z.
- No auth key value appears in any capture: every capture was scanned for the key prefix followed by key characters, with 0 matches.
- The sanitized raw assertion output is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | The eight other live runners, `officina-runner-1` to `officina-runner-8`, keep their recorded node ids and carry `tag:officina-ci` only. Every one was created before 2026-12-13, none booted on 2026-12-13, and each one's enrollment unit predates the rollout. The owner's install run changed only the VM 8006 snippet and unit tasks, on pve03. |
| AC2 | Met | The owner's `qa-runner.yml` run after the enrollment and reboot ended ok=31 changed=0 unreachable=0 failed=0 skipped=15. |
| AC3 | Met | The guest journal shows a logout at 05:00:41Z, after which the restarted enrollment unit registered a new node key by auth key, with no interactive login URL, requesting both tags. The shared key is pre-tagged `tag:officina-ci` only (`roles/github-runner-vm/defaults/main.yml:60`), so it cannot register a node that requests `tag:officina-qa-runner`. The rollout record on the story also reports an in-guest comparison, printing neither value, showing that the installed key differs from the shared key. The installed unit carries one auth key and the QA runner's own tag set. |
| AC4 | Met | `ssh -T root@officina-qa-runner-1 id -u` printed 0 and exited 0 while the node carried both tags. |
| AC5 | Met | The guest booted at 05:01:34Z. The enrollment unit started at 05:01:41Z, re-registered the same node key and ended active, with result success and exit status 0. The unit advertises both tags, and the first label of the node's tailnet DNS name is `officina-qa-runner-1`. |
| AC6 | Met | `id` as `qa-operator` printed `qa-operator-dispatcher: refusing: unknown command id` on stderr and exited 1. A session with no command printed the dispatcher's usage line on stderr and exited 1. The sudo journal has no entries since the probes started. |
| AC7 | Met | The node's tailnet record and its own `Self.Tags` are both exactly `tag:officina-ci` and `tag:officina-qa-runner`. |
| AC8 | Met | `ssh -T qa@officina-qa-runner-1 id -un` printed `qa` and exited 0. |
| AC9 | Met | The story's text and comments hold the key prefix only as bare words, with no key characters after it. Every QA capture has 0 matches. |
| AC10 | Met | The owner's run without the key failed at "Assert the QA runner has its own tailscale auth key, supplied" on pve05, with changed=0 on every host. In `roles/github-runner-vm/tasks/qa-runner-unit.yml` that assertion runs before any write. |
| DoD: all AC met | Met | AC1 to AC10. |
| DoD: tests | Met | `python3 -m unittest discover -s tests` at 5d3b7d2 ran 198 tests, OK, with 1 skipped because `ALLOY_BIN` is unset. |
| DoD: review | Correct by design | The rollout needed no implementation change, so the story has no implementation PR. The deployed code carries reviews of record on its final heads: PR #76 on 1589e3d and PR #78 on 67398c8. |
| DoD: docs | Not applicable | `site.yml` and the role defaults already document the in-place path and its key variable. The key's store entry is recorded on the story. |
| DoD: staging | Not needed | The homelab QA runner has no staging tier. |
| DoD: no regressions | Met | The other runners are unchanged, and the canary is green apart from the pre-existing OFF-1911. The regenerated SSH host keys are a known side effect, described in the Notes. |

## Notes

AC2 and AC10 rest on the owner's recorded runs, which those criteria name; the agent container has no Ansible.
`officina-runner-8` (VM 8009) is not in the `runner_vms` list at 5d3b7d2; it comes from commit 417f46b on the unmerged branch `feat/runner-8-pve05`.
The reboot ran cloud-init as a new instance, which regenerated the guest's SSH host keys, so a stale `known_hosts` entry fails host-key verification.
`tailscale ssh` and the tailnet's recorded host keys both work, and the owner's `qa-runner.yml` run after the reboot reached the host.
The story's recorded risk about how the enrollment unit carries its key stays open and is tracked on the story.
