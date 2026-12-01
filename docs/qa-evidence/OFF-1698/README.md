# OFF-1698 QA evidence

Deployment review of "Give the QA runner an unprivileged probe account with root-owned read-only wrappers".

- Build: blackstar-ansible `main` 8acfee3 (merge of PR #65, reviewed head 00c4db0), applied by the owner's Ansible run.
  All seven deployed role files on the runner are byte-identical (SHA-256) to 8acfee3, with the role's owners and modes.
- Docs: officina `develop` 4f9ca8d (squash merge of PR #3317, reviewed head 433f1fa).
- Environment: `officina-qa-runner-1` (QA runner, dev tier), reached as root over Tailscale SSH; every `qa` check ran through `runuser -u qa`.
- Fixtures: none beyond the runner's own `/qa` read-only keys; no probe performed a mutation.
- Verified: 2026-11-30, 23:13Z to 23:28Z.
- Raw assertion output (sanitized: no values, no digests) is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | `/etc/officina-qa` is `root:root 0700` and holds one file, `infisical.env` (`root:root 0600`, one link). As `qa`, `ls` and `find` of the directory and `cat`, `head -c1`, `test -r` and `stat` of each file are refused. The tailnet key holders (`tailscale-auth.service`, cloud-init user data, `tailscaled.state`) are root-only and `qa` cannot read them. |
| AC2 | Met | blackstar-ansible has no CI; its guard, `python3 -m unittest discover -s tests -v` at 8acfee3, ran 74 tests, OK, 1 skipped (`ALLOY_BIN` unset). The officina docs PR committed two Markdown files; on its head 433f1fa the tofu fmt, Terragrunt plan, hclfmt and registry validation checks passed, and manage-tenant tests did not trigger (no file in its paths). The deploy-workflow suite is disabled in CI, so QA ran it at 4f9ca8d: the four shell tests passed (35, 16, 62 and 76 cases), and `.github/tests` ran 2527 tests with one failure caused only by `yq` missing on the QA host, which passed on a rerun with `yq` v4.44.3 on `PATH`. |
| AC3 | Met | A probe started with `sudo qa-run` runs as `qa` (uid 1002, groups `qa`), in the caller's directory, with all capability sets zero and `NoNewPrivs: 1`. Its environment holds the ten listed keys present in `/qa` plus the fixed non-secret set (`HOME`, `LANG`, `LOGNAME`, `PATH`, `PLAYWRIGHT_BROWSERS_PATH`, `SHELL`, `USER`) and the shell's own (`OLDPWD`, `PWD`, `SHLVL`), and no `INFISICAL_*` or `QA_INFISICAL_*` variable. `qa-names` shows `/qa` holds exactly those ten keys; the listed `QA_GRAFANA_URL` is not seeded in `/qa`, and the docs define it as optional non-secret configuration. |
| AC4 | Met | `qa` is in no group but its own, its password is locked, and `sudo -l` lists only the four wrappers (`qa-canary` and `qa-names` with no arguments). As `qa`, every other `sudo` form (`/bin/true`, `-i`, `-s`, `-u`, `-E`, `--preserve-env`, an inline variable, `sudoedit`, extra arguments) and `su` are refused, and SSH to the runner (localhost and its tailnet address) is denied. Nothing the wrappers execute or source, no `PATH` directory and no sudoers file is writable by `qa`; the docker socket is not writable. A probe started by `qa-run` cannot use `sudo` again (`no_new_privs`). |
| AC5 | Met | `sudo qa-canary` as `qa` at 23:16:09Z: portal login 200 with a session cookie, console `me` and `operators` 200 with mutation 403, Loki, Tempo, Paddle sandbox 200, GitHub read with write denied, Linear read, exit 0. |
| AC6 | Met | A root sampler read the argv of every process (14,279 sweeps, 128 distinct command lines, including `infisical`, `jq`, `setpriv`, `sha256sum`, `sort` and `curl`) while `qa` ran every wrapper and its refusal paths three times. Across 34 output files, all ten `/qa` values, the bootstrap client id and secret and 19 Infisical access tokens occur 0 times in any argv or output; a planted marker was found in both, so the check detects a leak. Each `qa-digest` line matches the digest computed independently from the value. |
| AC7 | Met | `sudo qa-run /usr/bin/node chromium.mjs` as `qa` launched Playwright Chromium 159.0.8154.6 from `/opt/ms-playwright`, loaded `https://my.dev-officina.work/login` (200, title "Officina Portal") and closed cleanly. |
| DoD | Met | 74 blackstar-ansible tests run at 8acfee3 with 1 skipped (`ALLOY_BIN` unset), OK, including the new probe-account suite. Both PRs carry a review of record (Gemini 4 Neon High reviewer, DeepSeek V4.1 Flash adjudicator) on their final heads. `docs/qa-automation.md` and `docs/runbooks/qa-secrets-rotation.md` document the account and wrappers on `develop`. A staging check is not needed: there is one QA runner and no staged copy of it. The root canary passed every lane before the per-story checks, so no regression was found. |

## Screenshot

The login page of the dev portal, rendered by the Chromium that `qa` launched through `qa-run` (AC7).

![Chromium launched by qa](ac7-chromium.png)
