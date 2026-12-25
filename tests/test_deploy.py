"""update.sh and the release workflow. update.sh runs against local repositories, with stand-ins for
docker, curl and sleep on PATH."""
import fnmatch
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

DOCKER = r"""#!/bin/sh
echo "$*" >> "$STATE/docker.log"
case "$*" in
  "compose build") [ ! -e "$STATE/fail_build" ] && cat release > "$STATE/built" ;;
  "compose stop") echo exited > "$STATE/status" ;;
  "compose run"*) [ ! -e "$STATE/fail_chown" ] ;;
  "compose up -d"*)
    # like Compose: a new container (restart count 0) only for a new image or when forced
    case "$*" in *--force-recreate*) rm -f "$STATE/image" ;; esac
    cmp -s "$STATE/built" "$STATE/image" || echo 0 > "$STATE/restarts"
    cp "$STATE/built" "$STATE/image" 2>/dev/null
    echo running > "$STATE/status" ;;
  inspect*RestartCount*) cat "$STATE/restarts" 2>/dev/null ;;
  inspect*) cat "$STATE/status" 2>/dev/null ;;
esac
"""
# A bot that crashes after start has been restarted by the time the script looks again, and is
# "running" at that very moment
SLEEP = """#!/bin/sh
echo "sleep $1" >> "$STATE/docker.log"
if [ -e "$STATE/crash" ]; then echo $(($(cat "$STATE/restarts") + 1)) > "$STATE/restarts"; fi
"""
CURL = """#!/bin/sh
for last; do :; done
echo "$last" >> "$STATE/curl.log"
"""


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class TestUpdateScript(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = os.path.join(tmp.name, "state")
        self.work = os.path.join(tmp.name, "server")
        stubs = os.path.join(tmp.name, "bin")
        os.makedirs(self.state)
        os.makedirs(stubs)
        for name, body in (("docker", DOCKER), ("curl", CURL), ("sleep", SLEEP)):
            path = os.path.join(stubs, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        self.env = {
            "PATH": stubs + os.pathsep + os.environ["PATH"], "HOME": tmp.name, "STATE": self.state,
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org",
        }
        origin = os.path.join(tmp.name, "origin.git")
        self.dev = os.path.join(tmp.name, "dev")
        self.git(tmp.name, "init", "-q", "--bare", origin)
        self.git(tmp.name, "clone", "-q", origin, self.dev)
        shutil.copy(os.path.join(ROOT, "update.sh"), self.dev)
        shutil.copy(os.path.join(ROOT, ".gitignore"), self.dev)
        self.release("v1.0.0")
        self.git(tmp.name, "clone", "-q", origin, self.work)
        self.git(self.work, "remote", "add", "backup", origin)
        self.write(".env", "MONITOR_URL=http://hc.example/x\n")

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def release(self, tag):
        with open(os.path.join(self.dev, "release"), "w") as f:
            f.write(tag)
        self.git(self.dev, "add", "-A")
        self.git(self.dev, "commit", "-qm", tag)
        self.git(self.dev, "tag", tag)
        self.git(self.dev, "push", "-q", "origin", "HEAD", "--tags")

    def write(self, name, text):
        with open(os.path.join(self.work, name), "w") as f:
            f.write(text)

    def flag(self, name, on=True):
        path = os.path.join(self.state, name)
        if on:
            open(path, "w").close()
        else:
            os.remove(path)

    def log(self, name):
        try:
            with open(os.path.join(self.state, name)) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def update(self, *args):
        """Runs update.sh; returns (exit code, docker commands, healthcheck URLs) of this run."""
        for name in ("docker.log", "curl.log"):
            if os.path.exists(os.path.join(self.state, name)):
                os.remove(os.path.join(self.state, name))
        run = subprocess.run(["bash", "update.sh", *args], cwd=self.work, env=self.env,
                             capture_output=True, text=True, timeout=60)
        self.output = run.stdout + run.stderr
        return run.returncode, self.log("docker.log"), self.log("curl.log")

    def test_deploys_a_new_release_once(self):
        code, docker, pings = self.update()
        self.assertEqual(code, 0, self.output)
        self.assertIn("compose up -d", docker)
        code, docker, pings = self.update()
        self.assertNotIn("compose build", docker)
        self.assertEqual(pings[-1], "http://hc.example/x")
        self.release("v1.1.0")
        code, docker, pings = self.update()
        self.assertIn("compose up -d", docker)
        self.assertEqual(self.git(self.work, "describe", "--tags"), "v1.1.0")
        self.assertEqual(self.git(self.work, "status", "--porcelain", "--ignored=no", "--untracked-files=no"), "")

    def test_failed_build_is_tried_again(self):
        self.update()
        self.release("v1.1.0")
        self.flag("fail_build")
        code, docker, pings = self.update()
        self.assertNotEqual(code, 0)
        code, docker, pings = self.update()
        self.assertNotEqual(code, 0, "the second run reported success: " + self.output)
        self.assertEqual(pings[-1], "http://hc.example/x/fail")
        self.flag("fail_build", on=False)
        code, docker, pings = self.update()
        self.assertEqual(code, 0, self.output)
        self.assertIn("compose up -d", docker)
        self.assertEqual(pings[-1], "http://hc.example/x")

    def test_bot_is_started_again_when_the_chown_step_fails(self):
        self.flag("fail_chown")
        self.release("v1.1.0")
        code, docker, pings = self.update()
        if "compose stop" not in docker:  # data/ already belongs to uid 10001 (tests run as that user)
            self.skipTest("chown step not reached")
        self.assertNotEqual(code, 0)
        self.assertIn("compose up -d", docker[docker.index("compose stop"):])
        self.assertEqual(pings[-1], "http://hc.example/x/fail")

    def test_no_success_ping_unless_the_container_runs(self):
        self.flag("crash")
        self.release("v1.1.0")
        for attempt in range(2):
            code, docker, pings = self.update()
            self.assertNotEqual(code, 0, self.output)
            # the retry replaces the container, so its count starts from zero again
            self.assertIn("compose up -d" + (" --force-recreate" if attempt else ""), docker)
            self.assertNotIn("http://hc.example/x", pings)
        self.flag("crash", on=False)
        self.assertEqual(self.update()[0], 0, self.output)
        # deployed, then stopped: reported, not restarted
        with open(os.path.join(self.state, "status"), "w") as f:
            f.write("exited\n")
        code, docker, pings = self.update()
        self.assertNotEqual(code, 0)
        self.assertFalse([line for line in docker if line.startswith("compose up")], docker)
        self.assertEqual(pings[-1], "http://hc.example/x/fail")

    def test_waits_before_it_checks_the_container(self):
        code, docker, _ = self.update()
        self.assertEqual(code, 0, self.output)
        after_start = docker[docker.index("compose up -d") + 1:]
        self.assertEqual(after_start[0], "sleep 10")
        self.assertTrue(any(line.startswith("inspect") for line in after_start[1:]), after_start)

    def test_an_old_restart_does_not_block_later_deploys(self):
        self.update()
        with open(os.path.join(self.state, "restarts"), "w") as f:
            f.write("3\n")
        code, docker, pings = self.update()  # deployed and running: nothing to do
        self.assertEqual(code, 0, self.output)
        self.assertNotIn("compose build", docker)
        code, docker, pings = self.update("-f")  # same image: only a new container starts from zero
        self.assertEqual(code, 0, self.output)
        self.assertIn("compose up -d --force-recreate", docker)
        code, docker, pings = self.update("-f")  # no restarts: the running container is left alone
        self.assertIn("compose up -d", docker)
        self.assertNotIn("compose up -d --force-recreate", docker)

    def test_env_files_are_read_not_executed(self):
        marker = os.path.join(self.state, "executed")
        self.write(".env", f"MAIL_PW=a;touch {marker}\nFORGEJO_TOKEN=$(touch {marker})\n"
                           "export MONITOR_URL=\"http://hc.example/quoted\"\nUPDATE_REF=v9.9.9\n")
        self.write(".env.local", "UPDATE_REF=v1.0.0 # stay here\r\n")
        self.release("v1.1.0")
        code, docker, pings = self.update()
        self.assertEqual(code, 0, self.output)
        self.assertFalse(os.path.exists(marker), "a value in .env was executed")
        self.assertIn("pinned by UPDATE_REF", self.output)
        self.assertEqual(pings[-1], "http://hc.example/quoted")

    def test_env_files_are_closed_to_others(self):
        self.write(".env.local", "\n")
        for name in (".env", ".env.local"):
            os.chmod(os.path.join(self.work, name), 0o644)
        self.assertEqual(self.update()[0], 0, self.output)
        for name in (".env", ".env.local"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.work, name)).st_mode), 0o600, name)


class TestDockerignore(unittest.TestCase):
    def test_files_written_in_the_checkout_stay_out_of_the_image(self):
        with open(os.path.join(ROOT, ".dockerignore")) as f:
            patterns = [line.strip() for line in f if line.strip() and line[0] not in "#!"]
        for name in ("update.log", ".update.lock", ".deployed", "update.sh.bak-20260101", ".env", ".env.local"):
            self.assertTrue(any(fnmatch.fnmatchcase(name, p) for p in patterns), name)


class TestReleaseWorkflow(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, ".github", "workflows", "release.yml")) as f:
            self.text = f.read()

    def test_no_expressions_inside_scripts(self):
        indent = None
        for line in self.text.splitlines():
            if indent is not None and line.strip() and len(line) - len(line.lstrip()) <= indent:
                indent = None
            if indent is not None:
                self.assertNotIn("${{", line)
            if line.strip().startswith("run:"):
                indent = len(line) - len(line.lstrip())

    def test_third_party_code_is_pinned(self):
        for ref in re.findall(r"uses:\s*(\S+)", self.text):
            self.assertRegex(ref, r"@[0-9a-f]{40}$")
        for image in re.findall(r"image:\s*(\S+)", self.text):
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")

    def test_only_the_release_job_may_write(self):
        self.assertEqual(self.text.count("contents: write"), 1)
        self.assertIn("    permissions: {}\n", self.text.split("  notify:")[1])


if __name__ == "__main__":
    unittest.main()
