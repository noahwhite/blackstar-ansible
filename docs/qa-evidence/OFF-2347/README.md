# OFF-2347 QA evidence

Deployment review of "[Bug] qa-runner --check run fails at the linear-cli download".

- Path: deployed.
- Build: `noahwhite/blackstar-ansible` `main` `dcbed49c24c8e41cb8d273433f61c2c6f4ec970d` (PR #95 https://github.com/noahwhite/blackstar-ansible/pull/95 merge commit; reviewed head `bd77acb9d4fddb968b54f21faa440d13413c0e8d`).
- Environment: `officina-qa-runner-1` with the `qa-runner` role.
- Method: the owner ran both root Ansible plays (`--check --diff` and converge) from `blacksun` against `officina-qa-runner-1` at `dcbed49c24c8e41cb8d273433f61c2c6f4ec970d`.
  Live non-root checks (`sudo qa-canary` and provisioned tool versions) ran from the agent container as `ssh qa@officina-qa-runner-1`.
  Unit tests ran against the `dcbed49c24c8e41cb8d273433f61c2c6f4ec970d` tree in the agent container.
- Fixtures: none (standing provisioned QA runner host).
- Smoke: `sudo qa-canary` passed on all 6 lanes (PORTAL, CONSOLE, BACKEND, PADDLE, GITHUB, LINEAR) at `2027-01-01T13:13:37Z`.
- Verified: 2027-01-01, 13:13Z to 13:15Z.
- No credential value appears in any capture.
- The sanitized raw assertion output is attached to OFF-2347 (`OFF-2347 QA assertion output (2027-01-01)`).

## Verdicts

| Item | Verdict | Evidence |
| -- | -- | -- |
| AC 1 (`--check --diff` completes with `failed=0`) | Met | Owner's root `/usr/bin/ansible-playbook -i inventories/qa/hosts.yml qa-runner.yml --check --diff` at `dcbed49c24c8e41cb8d273433f61c2c6f4ec970d` previewed the full play through the final task with `ok=29 changed=0 unreachable=0 failed=0 skipped=17 rescued=0 ignored=0`. |
| AC 2 (no interpreter discovery warning) | Met | Full `--check --diff` output at `dcbed49c24c8e41cb8d273433f61c2c6f4ec970d` contains 0 `WARNING`, `interpreter`, or `discovered` matches; `inventories/qa/hosts.yml` pins `ansible_python_interpreter: /usr/bin/python3`, and `/usr/bin/python3` resolves to `Python 3.12.3` on `officina-qa-runner-1`. |
| AC 3 (converge without `--check` completes with `failed=0`) | Met | Owner's root `/usr/bin/ansible-playbook -i inventories/qa/hosts.yml qa-runner.yml` completed `ok=31 changed=0 unreachable=0 failed=0 skipped=15 rescued=0 ignored=0`, matching live tool versions on `officina-qa-runner-1` (`node v22.23.2`, `linear 2.6.0`, `gh 2.100.0`, `infisical 0.43.129`) and a green 6-lane `sudo qa-canary`. |
| DoD: Root cause identified | Met | PR #95 (https://github.com/noahwhite/blackstar-ansible/pull/95) sets `check_mode: false` on all five install-gating read-only probes (`qa_node_check`, `qa_infisical_check`, `qa_gh_check`, `qa_dpkg_arch`, `qa_linear_check`), guards the `linear-cli` staging block with `when: not ansible_check_mode`, and pins `/usr/bin/python3` in `inventories/qa/hosts.yml`. |
| DoD: Fix verified against original failing case | Met | The original failing command (`--check --diff` against `officina-qa-runner-1`, which failed at `e5a70a5` with `failed=2` and an interpreter discovery warning) passed at `dcbed49c24c8e41cb8d273433f61c2c6f4ec970d` with `failed=0` and 0 warnings. |
| DoD: Regression protection added | Met | PR #95 adds `test_probes_that_gate_an_install_run_in_check_mode` and `test_linear_cli_staging_is_skipped_in_check_mode` in `tests/test_qa_runner_probe_account.py`; `python3 -m unittest tests.test_qa_runner_probe_account -v` ran 53 tests, all OK. |
| DoD: Independently reviewed per Review Policy | Met | PR #95 review of record (https://github.com/noahwhite/blackstar-ansible/pull/95#pullrequestreview-6583468634) covers head `bd77acb9d4fddb968b54f21faa440d13413c0e8d`, state `COMMENTED`, submitted 2027-01-01T13:03:13Z before merge at 13:03:31Z, with 0 findings from the independent reviewer and clean adjudication. |
| DoD: Docs/comments updated | Met | `roles/qa-runner/tasks/main.yml` adds a header comment explaining `check_mode: false` on read-only install-gating probes and an inline comment explaining why the `linear-cli` staging block is skipped in check mode. |
| DoD: No new regressions | Met | Full suite `python3 -m unittest discover -s tests` ran 230 tests, OK (1 pre-existing skip for `ALLOY_BIN`), converge reported `changed=0 failed=0`, and all 6 `sudo qa-canary` lanes passed live. |
