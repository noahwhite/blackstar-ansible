# OFF-2011 QA evidence

Deployment review of "qa-operator-write qa-cancel-run hits nonexistent route and sends wrong field name".

- Path: deployed.
- Build: blackstar-ansible `main` 787fcc2 (PR #86 merge; reviewed head 6c2cc4e).
  The installed `/usr/local/sbin/qa-operator-write` on `officina-qa-runner-1` has SHA-256 8863868061e5162cc74cb175194ea4fd581e53832da73116d0fcbb591ade438e, the same as `roles/qa-runner/files/qa-operator-write` at 787fcc2.
- Environment: `officina-qa-runner-1` with the `qa-runner` role, writing to the dev operator API at `admin.dev-officina.work`.
- Operator contract source: officina-site `develop` 7886aff.
- Method: every live probe ran from the agent container over Tailscale SSH.
  The installed-file hash (`sha256sum`), the smoke canary (`sudo qa-canary`) and the read-only job listing (`sudo qa-run`) ran as `qa`.
  The `qa-cancel-run` and `me` commands ran as `qa-operator`, through its dispatcher login shell, as `tailscale ssh qa-operator@officina-qa-runner-1 '<command>'`.
  The unit tests ran at 787fcc2 in the agent container.
- Fixtures: the finished dev cell build job c520cd7d-8311-478a-ac05-19a809590e35 (succeeded 2026-11-30), the unknown job id 00000000-0000-0000-0000-000000002011, and the step `publish_tokens`.
- Smoke: `sudo qa-canary` was green on every lane at 05:21:56Z.
- Verified: 2026-12-17, 05:21Z to 05:25Z.
- No credential value appears in any capture.
- The sanitized raw assertion output is attached to the Linear story.

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC1 | Met | `python3 -m pytest tests/test_qa_operator_write.py tests/test_qa_operator_dispatcher.py` at 787fcc2 ran 113 tests (76 and 37), all passed, none skipped. |
| AC2 | Met | PR #86 changes only the `qa-cancel-run` row of `CONTRACT`. The other 20 rows pass `test_ac1_each_command_and_option_form_sends_its_contract_request`, which checks each row's method, path and JSON body. |
| AC3 | Met | `qa-cancel-run c520cd7d-8311-478a-ac05-19a809590e35 publish_tokens` printed `{"code":"not_qa_owned",...,"Nothing was dispatched or stored."}` with HTTP 403 and exit 4. That body comes from the QA-writer guard inside `cellCancel`, not from a route-not-found response. |
| AC4 | Met | The `CONTRACT` row asserts POST `/provisioning/jobs/job-42/cell-cancel` with body `{"step": "deploy"}`. Live, `qa-cancel-run 00000000-0000-0000-0000-000000002011 publish_tokens` printed `{"code":"not_found","message":"No provisioning job with that id."}` with HTTP 404. `cellCancel` returns that only after it accepts `body.step()` as a cell build step, so the deployed wrapper sends the field the operator reads. |
| DoD: root cause | Met | The wrapper's route suffix (`/qa-cancel-run`) and JSON key (`afterStep`) had drifted from `cellCancel`, and the test row pinned the drift. PR #86 fixes both and the row. |
| DoD: original failing case | Met | The live records in AC3 and AC4 show response bodies, never a bare 404. |
| DoD: regression protection | Met | The updated `CONTRACT` row covers the wrapper side. PR #86 and the story's implementation note state that no cross-repo contract test exists. |
| DoD: review | Met | The review of record on PR #86 covers head 6c2cc4e, reports no findings, and was posted at 03:06:29Z, before the merge at 03:06:52Z. |
| DoD: docs | Met | The deployed `qa-cancel-run` branch comment names `POST /api/admin/provisioning/jobs/{jobId}/cell-cancel` and `CellCancelRequest(step)`. |
| DoD: no regressions | Met | The routes and body fields of all ten wrapper commands match the officina-site resources and DTOs. All seven `CellStepPlan` keys match both the wrapper and the dispatcher step patterns, so there is no separate bug to file. |

## Notes

The `me` command, run as `qa-operator`, returns 403 `forbidden` for the writer token.
That is by design (OFF-2013) and this fix does not change it.
