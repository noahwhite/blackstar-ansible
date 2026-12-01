# OFF-1796 QA evidence

Deployment review of "Playwright cannot launch its default browser on the dev QA runner".

- Build: blackstar-ansible `main` a970b0c (merge of PR #67, reviewed head 347a565), converged on the runner from that commit.
  The baseline converge ended with changed=0 and failed=0, and recorded Playwright 1.65.1.
- Environment: `officina-qa-runner-1` (QA runner, dev tier), reached as root over Tailscale SSH; every `qa` check ran through `runuser -u qa -- sudo qa-run`.
- Fixtures: the existing probe `/opt/qa/build-sha2.mjs`; no probe performed a mutation outside the runner.
- Verified: 2026-12-01, 21:20Z to 21:31Z.
- Raw converge and probe output is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | `node build-sha2.mjs` from `/opt/qa` as `qa` through `qa-run` printed `FOOTER NOT_FOUND` and exited 0. The probe saw `PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright`. |
| AC2 | Met | QA set `libasound.so.2` to mode 0600, so root still launched Chromium and `qa` could not. The converge then failed at `Verify that Chromium launches as qa` (`libasound.so.2: cannot open shared object file`), PLAY RECAP failed=1. With the mode restored to 0644, the `qa` probe exited 0 and the next converge ended with changed=0. |
| AC3 | Met | A converge with `qa_playwright_version=1.64.0` changed the npm install, the browser install and the cache mode (changed=3). The cache then held `chromium-1248` and `chromium_headless_shell-1248`, matching `browsers.json` revision 1248, and the `qa` probe exited 0. A converge back at the default installed 1255 and removed 1248, with no manual step. |
| AC4 | Met | In a fresh root login shell (`env -i HOME=/root bash -lc`, and `su - root`), `node build-sha2.mjs` from `/opt/qa` saw `PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright` and exited 0. |
| AC5 | Met | In the root login shell and as `qa`, `browsers.json` lists `chromium` 1255 and `chromium-headless-shell` 1255, and `/opt/ms-playwright` holds `chromium-1255` and `chromium_headless_shell-1255`. The default executable path is under `/opt/ms-playwright`. |
| DoD: no regressions | Met | Three same-version converges ended with changed=0: the baseline, the one after the AC2 restore, and a second converge after the AC3 return to the default. The installer removes builds that no registered Playwright uses, and `defaults/main.yml` and `tasks/main.yml` document that retention. `qa-lib.sh` is not in the diff, and `qa-run` still exports `/opt/ms-playwright`. |
| DoD: original failing case | Pending owner ruling | In a root login shell the probe exits 0, with no manual install or cache deletion. A non-login root command, `tailscale ssh root@officina-qa-runner-1 'cd /opt/qa && node build-sha2.mjs'`, sees no `PLAYWRIGHT_BROWSERS_PATH` and exits 1 with the original `Executable doesn't exist at /root/.cache/ms-playwright/...` error. Whether the original failing case is the login shell the story scopes or the non-login shell QA uses is for the product owner to rule. |
| DoD: independently reviewed | Met | PR #67 carries a review of record on 347a565, the merged head (Gemini 4 Neon High reviewer, DeepSeek V4.1 Flash adjudicator, four rounds, every finding adjudicated). |
| DoD: docs and comments | Met | The manual-deletion note in `roles/qa-runner/defaults/main.yml` is replaced by the installer-retention note. The cache path did not change, so no `qa-lib.sh` note was due. |
| DoD: root cause | Met | The story's root-cause comment names `/root/.cache/ms-playwright` as the home of build 1243, root's login shell as the shell that lacked the variable, and the qa-runner role as the owner of `/opt/qa/package.json`. |
| DoD: regression protection | Met | `python3 -m unittest discover -s tests` ran 81 tests at a970b0c, OK with 1 skipped, against 74 at the pre-merge base. `tests/test_qa_runner_probe_account.py` covers the version pin, the browser install following the version, and the launch check as `qa`. |
