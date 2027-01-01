"""The runner VM's weekly image cleanup, run against a stubbed docker (OFF-2340)."""

import os
import pathlib
import re
import subprocess
import tempfile
import textwrap
import unittest

TEMPLATE = pathlib.Path(__file__).parents[1] / "roles/github-runner-vm/templates/user-data.yaml.j2"

# `sha256:used` has two tags and a container. `app2:latest` moves to a new image
# after it is listed. `sha256:pinned` is held by digest in two repositories, so
# a removal by ID would be refused. An unknown call fails the test.
DOCKER = """#!/usr/bin/env bash
case "$*" in
  "ps -aq") echo c1 ;;
  "inspect -f {{.Image}} c1") echo sha256:used ;;
  "image ls -a --no-trunc --digests --format"*)
    printf '%s\\n' 'sha256:used app:1' 'sha256:used app:latest' 'sha256:old mysql:8.0' \\
      'sha256:moved app2:latest' 'sha256:pinned a/x@sha256:d' 'sha256:pinned b/x@sha256:d' \\
      'sha256:dangling sha256:dangling' ;;
  "image inspect -f {{.Id}} mysql:8.0") echo sha256:old ;;
  "image inspect -f {{.Id}} app2:latest") echo sha256:new ;;
  "image inspect -f {{.Id}} "*@*) echo sha256:pinned ;;
  "image inspect -f {{.Id}} sha256:dangling") echo sha256:dangling ;;
  "image rm "*) echo "$3" >> "$STUB_LOG.rm" ;;
  *) echo "$*" >> "$STUB_LOG.unknown"; exit 1 ;;
esac
"""


def cleanup_script():
    heredoc = re.search(r"docker-cleanup <<'EOF'\n(.*?)\n *EOF\n", TEMPLATE.read_text(), re.S)
    return re.sub(r"\{% (end)?raw \+?%\}", "", textwrap.dedent(heredoc.group(1)))


class RunnerImageCleanupTest(unittest.TestCase):
    def test_removes_only_unused_images_by_a_ref_that_still_points_to_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for name, body in {"docker": DOCKER, "journalctl": "#!/bin/sh\n"}.items():
                (root / name).write_text(body)
                (root / name).chmod(0o755)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", STUB_LOG=str(root / "log"))

            subprocess.run(["bash", "-c", cleanup_script()], env=env, check=True)

            log = root / "log.unknown"
            self.assertFalse(log.exists(), log.exists() and log.read_text())
            self.assertEqual(
                sorted((root / "log.rm").read_text().split()),
                ["a/x@sha256:d", "b/x@sha256:d", "mysql:8.0", "sha256:dangling"],
            )


if __name__ == "__main__":
    unittest.main()
