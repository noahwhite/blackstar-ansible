# OFF-1896 QA evidence

Deployment review of "Give the QA runner its own tag and auth key path in github-runner-vm".

- Build: blackstar-ansible `main` d0ca426 (merge of PR #76, reviewed head 1589e3d).
- Environment: none deployed; the story is code only, so the target is the merge commit on `main`.
  No playbook was applied to any host; live enrollment of VM 8006 belongs to OFF-1914.
- Fixtures: none; every key was a fake stand-in passed in an extra-vars file, and the evidence names keys by label only.
- Method: `ansible-playbook site.yml` ran from a detached worktree at d0ca426 (and at the pre-change base 74762c3 for comparison) with ansible-core 2.21.7.
  Every `pve0N.home.arpa` host was a local connection.
  Fake `qm` and `pvesm` logged their arguments, and the fake `qm guest exec` captured its stdin.
  The snippets directory was redirected into a scratch run directory.
- Verified: 2026-12-12, 23:13Z to 23:17Z.
- Raw assertion output (sanitized: key labels only, no values) is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | The full runner play (R1) renders VM 8006's unit with the QA key stand-in and `--advertise-tags=tag:officina-ci,tag:officina-qa-runner`. With the QA key absent (R3) or empty (R3b), the runner play exits 2 at its precondition assert, and the in-place path does the same with the key absent (R5). None of those runs creates a snippet or calls `qm` or `pvesm`. |
| AC2 | Met | The `tailscale-auth.service` content for runners 1-7 has the same SHA-256 at d0ca426 (R1) as at 74762c3 (R2), with the shared key and `tag:officina-ci` alone. |
| AC3 | Met | No key stand-in appears in any run's output or in the `qm` or `pvesm` arguments, across 10 runs including `-vvv` and a guest-exec failure (R6). The tree at d0ca426 and every PR #76 patch hold only the `tskey-auth-TEST-*` test placeholders. |
| AC4 | Met | `--tags qa-runner-unit` (R4) writes one snippet and makes one `qm guest exec 8006 --pass-stdin 1`, with the key on stdin only; R4's task output shows the snippet and guest-exec tasks delegated to pve03. The unit sent on that stdin, which the guest script writes to `/etc/systemd/system/tailscale-auth.service`, is byte-identical to the snippet's unit; the guest script's own write and enable steps run only in the unit tests here, since no VM was touched. Pointing the path at VM 8001 (R7) is refused before anything is written. |
| DoD | Met | `python3 -m unittest discover -s tests -v` at d0ca426 ran 188 tests, OK, 1 skipped (`ALLOY_BIN` unset), including 30 new enrollment tests. PR #76 carries a review of record (Gemini 4 Neon High reviewer, Opus 5.5 adjudicator) on 1589e3d, and d0ca426 has the same tree. The role comments in defaults, tasks, the template and `site.yml` describe the per-VM key and tags. A staging check is not needed: the slice is code only and has no staged copy. No regression was found. |

## Notes

The run's recorded path is `deployed`, but nothing was deployed, so the merge commit stood in for the environment.
Runners 1-7 get new snippet bytes on the first `--tags runners` run: rendered comments change and the snippet mode moves from 0644 to 0600.
Only their unit is identical, which matches the Low finding recorded on the story about the template comment at `user-data.yaml.j2:60-61`.
