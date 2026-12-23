#!/usr/bin/env python3
"""OFF-1896 / OFF-1701: the QA runner (VM 8006) enrolls on its own auth key and tag.

The github-runner-vm role renders one cloud-init snippet per runner VM, and the
snippet writes the tailscale-auth.service enrollment unit. VM 8006
(officina-qa-runner-1) must enroll with its own auth key and advertise
tag:officina-qa-runner alone (not tag:officina-ci). The dev, prod and shared CI
pools (OFF-1956) each enroll on their own key and tag; an entry that names none
falls back to the old shared key and tag:officina-ci. A missing QA key must stop the run
before the QA snippet or the installed unit is written, never falling back to
the shared key.

The repository has no Ansible in its test environment, so these tests render the
role's templates and evaluate its task expressions with Jinja2 the way Ansible
does (trim_blocks, strict undefined, the `vars` and `template` lookups, and the
`from_yaml` and `from_json` filters, the `match` test). Run with
    python3 -m unittest discover -s tests -v
"""
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import unittest

import jinja2
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles" / "github-runner-vm"
DEFAULTS = ROLE / "defaults" / "main.yml"
MAIN_TASKS = ROLE / "tasks" / "main.yml"
QA_TASKS = ROLE / "tasks" / "qa-runner-unit.yml"
SITE = ROOT / "site.yml"

UNIT_PATH = "/etc/systemd/system/tailscale-auth.service"
SHARED_KEY = "tskey-auth-TEST-SHARED-0000"
QA_KEY = "tskey-auth-TEST-QA-1111"
QA_VMID = 8006
QA_TAGS = "tag:officina-qa-runner"
DEV_KEY = "tskey-auth-TEST-DEV-2222"
PROD_KEY = "tskey-auth-TEST-PROD-3333"
SHARED_POOL_KEY = "tskey-auth-TEST-SHAREDPOOL-4444"
# OFF-1956: vmid -> the only key and tag that runner may enroll with.
CI_POOLS = {
    8001: (SHARED_POOL_KEY, "tag:officina-ci-shared"),
    8004: (SHARED_POOL_KEY, "tag:officina-ci-shared"),
    8005: (SHARED_POOL_KEY, "tag:officina-ci-shared"),
    8009: (SHARED_POOL_KEY, "tag:officina-ci-shared"),
    8002: (DEV_KEY, "tag:officina-ci-dev"),
    8003: (DEV_KEY, "tag:officina-ci-dev"),
    8007: (PROD_KEY, "tag:officina-ci-prod"),
    8008: (PROD_KEY, "tag:officina-ci-prod"),
}

UNIT = """\
[Unit]
Description=(Re-)authenticate Tailscale on every boot (OFF-904)
After=tailscaled.service network-online.target
Wants=tailscaled.service network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/tailscale up --authkey="{key}" --ssh --hostname="{name}" --advertise-tags="{tags}"
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""


def defaults():
    return yaml.safe_load(DEFAULTS.read_text())


def context(shared=SHARED_KEY, qa=QA_KEY, dev=DEV_KEY, prod=PROD_KEY, shared_pool=SHARED_POOL_KEY):
    """Role defaults overlaid with the --extra-vars an operator passes."""
    ctx = defaults()
    ctx["officina_ci_tailscale_authkey"] = shared
    ctx["officina_qa_runner_tailscale_authkey"] = qa
    ctx["officina_ci_dev_tailscale_authkey"] = dev
    ctx["officina_ci_prod_tailscale_authkey"] = prod
    ctx["officina_ci_shared_tailscale_authkey"] = shared_pool
    return ctx


@jinja2.pass_context
def _lookup(ctx, kind, name, **kwargs):
    if kind == "ansible.builtin.vars":
        value = ctx.resolve_or_missing(name)
        if value is jinja2.runtime.missing:
            if "default" in kwargs:
                return kwargs["default"]
            raise KeyError(f"lookup('vars'): {name} is undefined")
        return value
    if kind == "ansible.builtin.template":
        return ctx.environment.get_template(name).render(ctx.get_all())
    raise ValueError(f"unsupported lookup {kind}")


def environment():
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(ROLE / "templates")),
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        keep_trailing_newline=True,
    )
    env.globals["lookup"] = _lookup
    env.filters["from_yaml"] = yaml.safe_load
    env.filters["from_json"] = json.loads
    env.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
    return env


def render_snippet(ctx, vm):
    return environment().get_template("user-data.yaml.j2").render(ctx, item=vm)


def unit_of(snippet):
    files = yaml.safe_load(snippet)["write_files"]
    units = [f["content"] for f in files if f["path"] == UNIT_PATH]
    assert len(units) == 1, units
    return units[0]


def template_value(value, ctx):
    """Render a task field the way Ansible templates a string argument."""
    return environment().from_string(value).render(ctx)


def condition(expr, ctx):
    """Evaluate a bare Ansible conditional (assert `that`, `when`)."""
    return bool(environment().compile_expression(expr)(**ctx))


def conditions(value):
    """An Ansible `when` / `changed_when` is a string or a list (ANDed in order)."""
    return value if isinstance(value, list) else [value]


def holds_all(value, ctx):
    """Evaluate a `when` list the way Ansible does: in order, stopping at the first false."""
    return all(condition(c, ctx) for c in conditions(value))


# Values an operator could pass by mistake: each must be refused like an empty key.
BAD_KEYS = {
    "empty": "",
    "whitespace": "   ",
    "trailing newline": QA_KEY + "\n",
    "inner newline": QA_KEY + "\nExecStartPre=/bin/true",
    "inner space": QA_KEY + " x",
    "quote": QA_KEY + '"',
    "backslash": QA_KEY + "\\",
    "percent": QA_KEY + "%h",
    "not a tailscale key": "not-a-key",
    "null": None,
}


def native(value, ctx):
    """Evaluate a "{{ expr }}" task field to its native value (e.g. a loop list)."""
    text = value.strip()
    assert text.startswith("{{") and text.endswith("}}"), value
    return environment().compile_expression(text[2:-2])(**ctx)


def task_index(tasks, predicate, what):
    hits = [i for i, t in enumerate(tasks) if predicate(t)]
    if not hits:
        raise AssertionError(f"no task {what}")
    return hits


def renders_snippet(task):
    tpl = task.get("ansible.builtin.template")
    return bool(tpl) and tpl.get("src") == "user-data.yaml.j2"


def vm(vmid):
    return next(v for v in defaults()["runner_vms"] if v["vmid"] == vmid)


def vm_without_own_key(vmid):
    return {k: v for k, v in vm(vmid).items() if k not in ("tailscale_authkey_var", "tailscale_tags")}


class PerVmEnrollmentUnitTest(unittest.TestCase):
    def test_qa_runner_unit_uses_its_own_key_and_qa_tag_only(self):
        qa = vm(QA_VMID)
        snippet = render_snippet(context(), qa)
        unit = unit_of(snippet)
        self.assertEqual(
            unit,
            UNIT.format(key=QA_KEY, name="officina-qa-runner-1", tags=QA_TAGS),
        )
        self.assertNotIn("tag:officina-ci", unit, "the QA runner unit must not advertise tag:officina-ci")
        self.assertNotIn(SHARED_KEY, snippet, "the QA snippet must not carry the shared key")

    def test_ci_pool_units_use_their_own_key_and_tag_only(self):
        keys = {SHARED_KEY, QA_KEY, DEV_KEY, PROD_KEY, SHARED_POOL_KEY}
        self.assertEqual({v["vmid"] for v in defaults()["runner_vms"]}, {QA_VMID, *CI_POOLS})
        for vmid, (key, tag) in CI_POOLS.items():
            with self.subTest(vm=vmid):
                snippet = render_snippet(context(), vm(vmid))
                self.assertEqual(
                    unit_of(snippet), UNIT.format(key=key, name=vm(vmid)["name"], tags=tag)
                )
                for other in keys - {key}:
                    self.assertNotIn(other, snippet)

    def test_a_runner_without_its_own_key_falls_back_to_the_old_shared_key_and_tag(self):
        snippet = render_snippet(context(), vm_without_own_key(8001))
        self.assertEqual(
            unit_of(snippet),
            UNIT.format(key=SHARED_KEY, name="officina-runner-1", tags="tag:officina-ci"),
        )

    def test_missing_qa_key_never_falls_back_to_the_shared_key(self):
        snippet = render_snippet(context(qa=""), vm(QA_VMID))
        self.assertNotIn(SHARED_KEY, snippet)
        self.assertIn('--authkey=""', unit_of(snippet))

    def test_committed_defaults_hold_no_key_value(self):
        d = defaults()
        self.assertEqual(d["officina_ci_tailscale_authkey"], "")
        self.assertEqual(d["officina_qa_runner_tailscale_authkey"], "")
        self.assertEqual(d["officina_ci_dev_tailscale_authkey"], "")
        self.assertEqual(d["officina_ci_prod_tailscale_authkey"], "")
        self.assertEqual(d["officina_ci_shared_tailscale_authkey"], "")
        self.assertNotIn("tskey-", DEFAULTS.read_text())

    def test_runner_vm_entries_name_the_key_variable_not_its_value(self):
        # Loop items reach task output (labels aside, -v prints them), so a
        # runner_vms entry may carry the NAME of its key variable, never a key.
        for entry in defaults()["runner_vms"]:
            with self.subTest(vm=entry["name"]):
                for field, value in entry.items():
                    self.assertNotIn("{{", str(value), f"{field} must not template a value in")
                    self.assertNotIn("tskey-", str(value))
        self.assertEqual(
            vm(QA_VMID)["tailscale_authkey_var"], "officina_qa_runner_tailscale_authkey"
        )


class MainPlayKeyPreconditionTest(unittest.TestCase):
    """The full runner play renders every snippet, VM 8006's included."""

    @classmethod
    def setUpClass(cls):
        cls.tasks = yaml.safe_load(MAIN_TASKS.read_text())

    def dedicated_key_asserts(self):
        return [
            t
            for t in self.tasks
            if "ansible.builtin.assert" in t and "tailscale_authkey_var" in str(t["ansible.builtin.assert"])
        ]

    def refused(self, task, ctx):
        """The vmids whose dedicated key the assert refuses."""
        return [
            it["vmid"]
            for it in native(task["loop"], ctx)
            if not all(condition(c, {**ctx, "item": it}) for c in task["ansible.builtin.assert"]["that"])
        ]

    def test_dedicated_key_assert_runs_before_any_snippet_is_written(self):
        asserts = task_index(self.tasks, lambda t: t in self.dedicated_key_asserts(), "asserting dedicated keys")
        renders = task_index(self.tasks, renders_snippet, "rendering the snippet")
        self.assertLess(max(asserts), min(renders))

    def test_dedicated_key_assert_fails_without_a_dedicated_key(self):
        (task,) = self.dedicated_key_asserts()
        self.assertEqual(self.refused(task, context(qa="")), [QA_VMID])
        self.assertEqual(self.refused(task, context(dev="")), [8002, 8003])
        self.assertEqual(self.refused(task, context(prod="")), [8007, 8008])
        self.assertEqual(self.refused(task, context(shared_pool="")), [8001, 8009, 8004, 8005])
        self.assertEqual(self.refused(task, context()), [])

    def test_dedicated_key_assert_refuses_malformed_keys(self):
        (task,) = self.dedicated_key_asserts()
        for label, bad in BAD_KEYS.items():
            with self.subTest(key=label):
                self.assertEqual(self.refused(task, context(qa=bad)), [QA_VMID])

    def test_dedicated_key_assert_refuses_an_entry_naming_the_shared_key(self):
        (task,) = self.dedicated_key_asserts()
        ctx = context()
        entry = dict(vm(QA_VMID), tailscale_authkey_var="officina_ci_tailscale_authkey")
        ctx["runner_vms"] = [entry if v["vmid"] == QA_VMID else v for v in ctx["runner_vms"]]
        self.assertEqual(self.refused(task, ctx), [QA_VMID])

    def test_dedicated_key_assert_refuses_an_undefined_key_variable(self):
        (task,) = self.dedicated_key_asserts()
        ctx = context()
        del ctx["officina_qa_runner_tailscale_authkey"]
        self.assertEqual(self.refused(task, ctx), [QA_VMID])

    def shared_key_assert(self):
        (task,) = [
            t
            for t in self.tasks
            if "ansible.builtin.assert" in t
            and "officina_ci_tailscale_authkey" in str(t["ansible.builtin.assert"]["that"])
            and t not in self.dedicated_key_asserts()
        ]
        return task

    def test_old_shared_key_is_required_only_when_a_runner_uses_it(self):
        when = self.shared_key_assert()["when"]
        ctx = context()
        self.assertFalse(holds_all(when, ctx))
        ctx["runner_vms"] = [vm_without_own_key(8001), vm(QA_VMID)]
        self.assertTrue(holds_all(when, ctx))

    def test_shared_key_assert_refuses_malformed_keys(self):
        task = self.shared_key_assert()
        holds = lambda ctx: all(condition(c, ctx) for c in task["ansible.builtin.assert"]["that"])
        self.assertTrue(holds(context()))
        for label, bad in BAD_KEYS.items():
            with self.subTest(key=label):
                self.assertFalse(holds(context(shared=bad)))

    def test_dedicated_key_assert_loop_label_hides_the_item(self):
        (task,) = self.dedicated_key_asserts()
        self.assertEqual(task["loop_control"]["label"], "{{ item.name }}")

    def test_snippet_render_is_no_log_and_owner_only(self):
        for i in task_index(self.tasks, renders_snippet, "rendering the snippet"):
            self.assertIs(self.tasks[i].get("no_log"), True)
            # The snippet embeds a reusable auth key; only root (qm) reads it.
            self.assertEqual(self.tasks[i]["ansible.builtin.template"]["mode"], "0600")


def installs_unit(task):
    cmd = task.get("ansible.builtin.command")
    return isinstance(cmd, dict) and "guest" in cmd.get("argv", []) and "stdin" in cmd


class QaRunnerInPlaceUnitPathTest(unittest.TestCase):
    """tasks/qa-runner-unit.yml installs VM 8006's unit on the existing VM."""

    @classmethod
    def setUpClass(cls):
        cls.tasks = yaml.safe_load(QA_TASKS.read_text())

    def selection(self, ctx):
        (task,) = [t for t in self.tasks if "ansible.builtin.set_fact" in t]
        ((name, value),) = task["ansible.builtin.set_fact"].items()
        return name, native(value, ctx)

    def preconditions(self):
        return [t for t in self.tasks if "ansible.builtin.assert" in t]

    def holds(self, ctx):
        name, selected = self.selection(ctx)
        ctx = {**ctx, name: selected}
        return all(
            condition(c, ctx)
            for t in self.preconditions()
            for c in t["ansible.builtin.assert"]["that"]
        )

    def test_selects_only_vm_8006(self):
        _, selected = self.selection(context())
        self.assertEqual(selected, [vm(QA_VMID)])

    def test_every_write_loops_over_the_selection_only(self):
        name, _ = self.selection(context())
        writes = [t for t in self.tasks if renders_snippet(t) or installs_unit(t)]
        self.assertEqual(len(writes), 2, "one snippet render and one unit install")
        for task in writes:
            self.assertEqual(task["loop"], "{{ " + name + " }}")
            self.assertEqual(task["delegate_to"], "{{ item.node }}")
            self.assertIs(task.get("no_log"), True, task["name"])

    def test_preconditions_run_before_any_write(self):
        checks = task_index(self.tasks, lambda t: "ansible.builtin.assert" in t, "asserting")
        writes = task_index(self.tasks, lambda t: renders_snippet(t) or installs_unit(t), "writing")
        selects = task_index(self.tasks, lambda t: "ansible.builtin.set_fact" in t, "selecting")
        self.assertLess(max(selects), min(checks))
        self.assertLess(max(checks), min(writes))

    def test_preconditions_refuse_a_missing_qa_key(self):
        self.assertTrue(self.holds(context()))
        self.assertFalse(self.holds(context(qa="")))
        # The shared key is neither needed nor a substitute on this path.
        self.assertTrue(self.holds(context(shared="")))
        self.assertFalse(self.holds(context(shared=SHARED_KEY, qa="")))

    def test_preconditions_refuse_malformed_qa_keys(self):
        for label, bad in BAD_KEYS.items():
            with self.subTest(key=label):
                self.assertFalse(self.holds(context(qa=bad)))

    def test_preconditions_refuse_an_undefined_key_variable(self):
        ctx = context()
        del ctx["officina_qa_runner_tailscale_authkey"]
        self.assertFalse(self.holds(ctx))

    def test_preconditions_refuse_a_shared_key_runner(self):
        ctx = context()
        ctx["runner_vm_qa_vmid"] = 8001
        ctx["runner_vms"] = [vm_without_own_key(8001)]
        self.assertFalse(self.holds(ctx), "the path must not install a unit on a shared-key runner")

    def test_path_accepts_a_shared_pool_runner_with_only_that_pools_key(self):
        for vmid in (8001, 8004, 8005, 8009):
            with self.subTest(vm=vmid):
                ctx = context(shared="", qa="", dev="", prod="")
                ctx["runner_vm_qa_vmid"] = vmid
                self.assertEqual(self.selection(ctx)[1], [vm(vmid)])
                self.assertTrue(self.holds(ctx))
                ctx["officina_ci_shared_tailscale_authkey"] = ""
                self.assertFalse(self.holds(ctx))

    def test_preconditions_refuse_an_entry_naming_the_shared_key(self):
        ctx = context()
        entry = dict(vm(QA_VMID), tailscale_authkey_var="officina_ci_tailscale_authkey")
        ctx["runner_vms"] = [entry if v["vmid"] == QA_VMID else v for v in ctx["runner_vms"]]
        self.assertFalse(self.holds(ctx), "the QA path must never install the shared key")

    def test_snippet_is_owner_only_and_its_directory_is_ensured_first(self):
        (render,) = task_index(self.tasks, renders_snippet, "rendering the snippet")
        self.assertEqual(self.tasks[render]["ansible.builtin.template"]["mode"], "0600")
        dirs = task_index(
            self.tasks,
            lambda t: t.get("ansible.builtin.file", {}).get("state") == "directory",
            "ensuring the snippets directory",
        )
        self.assertLess(max(dirs), render)
        for i in dirs:
            self.assertEqual(self.tasks[i]["ansible.builtin.file"]["path"], "{{ runner_vm_snippets_path }}")
            self.assertEqual(self.tasks[i]["delegate_to"], "{{ item.node }}")
            self.assertEqual(self.tasks[i]["loop"], self.tasks[render]["loop"])

    def test_installed_unit_is_the_snippet_unit_with_the_qa_key(self):
        (task,) = [t for t in self.tasks if installs_unit(t)]
        cmd = task["ansible.builtin.command"]
        ctx = {**context(), "item": vm(QA_VMID)}
        stdin = template_value(cmd["stdin"], ctx)
        expected = UNIT.format(key=QA_KEY, name="officina-qa-runner-1", tags=QA_TAGS)
        self.assertEqual(stdin, expected)
        self.assertEqual(stdin, unit_of(render_snippet(context(), vm(QA_VMID))))
        self.assertIs(cmd.get("stdin_add_newline"), False)
        argv = [template_value(str(a), ctx) for a in cmd["argv"]]
        self.assertEqual(argv[:4], ["qm", "guest", "exec", str(QA_VMID)])
        self.assertIn("--pass-stdin", argv)
        # The key travels on stdin only, never in argv.
        self.assertNotIn(QA_KEY, " ".join(argv))

    def test_guest_script_writes_the_unit_owner_only_and_enables_it(self):
        (task,) = [t for t in self.tasks if installs_unit(t)]
        argv = task["ansible.builtin.command"]["argv"]
        script = template_value(argv[-1], {**context(), "item": vm(QA_VMID)})
        self.assertIn("umask 077", script)
        self.assertIn(UNIT_PATH, script)
        self.assertIn("systemctl daemon-reload", script)
        self.assertIn("systemctl enable tailscale-auth.service", script)
        # Re-enabling a disabled unit is a change, as is a new unit file.
        self.assertIn("systemctl is-enabled --quiet tailscale-auth.service", script)

    def run_guest_script(self, root, stdin, enabled):
        """Run the guest script against a temp unit path with a fake systemctl."""
        (task,) = [t for t in self.tasks if installs_unit(t)]
        script = template_value(task["ansible.builtin.command"]["argv"][-1], {**context(), "item": vm(QA_VMID)})
        unit = root / "tailscale-auth.service"
        self.assertIn(UNIT_PATH, script)
        script = script.replace(UNIT_PATH, str(unit))
        bindir = root / "bin"
        bindir.mkdir(exist_ok=True)
        state = root / "enabled"
        if enabled:
            state.touch()
        elif state.exists():
            state.unlink()
        fake = bindir / "systemctl"
        fake.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{root}/calls"\n'
            f'case "$1" in is-enabled) [ -e "{state}" ];; enable) touch "{state}";; esac\n'
        )
        fake.chmod(0o755)
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
        result = subprocess.run(
            ["/bin/sh", "-c", script], input=stdin, env=env, capture_output=True, text=True, check=True
        )
        return result.stdout.strip(), unit

    def test_guest_script_reports_and_enforces_the_unit_state(self):
        content = UNIT.format(key=QA_KEY, name="officina-qa-runner-1", tags=QA_TAGS)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            out, unit = self.run_guest_script(root, content, enabled=False)
            self.assertEqual(out, "changed")
            self.assertEqual(unit.read_text(), content)
            self.assertEqual(stat.S_IMODE(unit.stat().st_mode), 0o600)
            self.assertFalse((root / "tailscale-auth.service.new").exists())
            # Same content, enabled: nothing to do.
            out, _ = self.run_guest_script(root, content, enabled=True)
            self.assertEqual(out, "unchanged")
            # Same content, disabled: re-enabling is a change.
            out, _ = self.run_guest_script(root, content, enabled=False)
            self.assertEqual(out, "changed")
            # Same content with a loose mode: the mode is tightened.
            unit.chmod(0o644)
            out, _ = self.run_guest_script(root, content, enabled=True)
            self.assertEqual(out, "unchanged")
            self.assertEqual(stat.S_IMODE(unit.stat().st_mode), 0o600)
            # New content replaces the unit.
            out, _ = self.run_guest_script(root, content.replace(QA_KEY, QA_KEY + "x"), enabled=True)
            self.assertEqual(out, "changed")
            self.assertIn(QA_KEY + "x", unit.read_text())

    def install_task(self):
        (task,) = [t for t in self.tasks if installs_unit(t)]
        return task

    def fail_task(self):
        (task,) = [t for t in self.tasks if "ansible.builtin.fail" in t]
        return task

    @staticmethod
    def guest(out="changed\n", exitcode=0):
        """A `qm guest exec` result as the command module registers it."""
        status = {"exited": 1, "exitcode": exitcode, "out-data": out}
        return {"rc": 0, "stdout": json.dumps(status), "stderr": "", "changed": True}

    def changed(self, result):
        expr = self.install_task()["changed_when"]
        return holds_all(expr, {**context(), "runner_vm_qa_unit": result})

    def fails(self, result, check_mode=False):
        task = self.fail_task()
        ctx = {**context(), "ansible_check_mode": check_mode, "runner_vm_qa_unit": {"results": [result]}}
        for name, value in task.get("vars", {}).items():
            ctx[name] = native(value, ctx)
        return holds_all(task["when"], ctx)

    def test_changed_when_reports_the_guest_script_status(self):
        self.assertTrue(self.changed(self.guest("changed\n")))
        self.assertFalse(self.changed(self.guest("unchanged\n")))
        self.assertFalse(self.changed({"rc": 1, "stdout": "", "stderr": "boom"}))

    def test_fail_task_fails_on_every_unsuccessful_install(self):
        self.assertFalse(self.fails(self.guest()))
        self.assertFalse(self.fails(self.guest("unchanged\n")))
        self.assertTrue(self.fails({"rc": 2, "stdout": "", "stderr": "", "msg": "No such file"}))
        self.assertTrue(self.fails(self.guest(exitcode=1)))
        # qm guest exec timed out: the guest status has no exit code.
        self.assertTrue(self.fails({"rc": 0, "stdout": json.dumps({"exited": 0}), "stderr": ""}))

    def test_fail_task_is_skipped_in_check_mode(self):
        # In check mode the command module does not run qm: no rc, empty stdout.
        skipped = {"skipped": True, "changed": False, "stdout": "", "msg": "Command would have run"}
        self.assertFalse(self.fails(skipped, check_mode=True))

    def test_fail_message_carries_the_module_msg(self):
        self.assertIn("runner_vm_qa_install.msg", self.fail_task()["ansible.builtin.fail"]["msg"])


class SitePlaybookTest(unittest.TestCase):
    def test_qa_runner_unit_play_is_opt_in_and_imports_the_path(self):
        plays = yaml.safe_load(SITE.read_text())
        (play,) = [
            p
            for p in plays
            if any(
                t.get("ansible.builtin.import_role", {}).get("tasks_from") == "qa-runner-unit"
                for t in p.get("tasks", [])
            )
        ]
        self.assertIn("never", play["tags"])
        self.assertIn("qa-runner-unit", play["tags"])
        self.assertNotIn("runners", play["tags"])
        self.assertEqual(play["hosts"], "pve05.home.arpa")
        # Every task delegates to the VM's node and uses no facts.
        self.assertIs(play.get("gather_facts"), False)


if __name__ == "__main__":
    unittest.main()
