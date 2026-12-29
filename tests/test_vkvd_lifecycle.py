"""Test restart-smoke failure detection without interrupting a real workspace."""
import configparser
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/smoke-sysbox-dind.sh"

# A small Docker boundary fake. The smoke script itself runs unmodified, so
# tests exercise its assertions, stop/start sequencing, and EXIT cleanup.
DOCKER = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

root = Path(os.environ["FAKE_DOCKER_ROOT"])
state_path = root / "state.json"
state = json.loads(state_path.read_text()) if state_path.exists() else {}
args = sys.argv[1:]
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\n")

def done(output="", code=0):
    state_path.write_text(json.dumps(state))
    if output:
        print(output)
    sys.exit(code)

if args[0] == "info":
    done('{"sysbox-runc":{}}')
if args[0] == "inspect":
    done("137 false" if os.environ.get("FAILURE") == "outer-kill" else "0 false")
assert args[0] == "compose", args
args = args[1:]
assert os.environ["VKVD_CONTAINER_RUNTIME"] == "sysbox-runc"
if args[0] in ["kill", "stop"]:
    assert state.get("workload"), "must stop with an existing active workload"
    state["stops"] = state.get("stops", 0) + 1
    state["graceful"] = args[0] == "stop"
    done()
if args[0] in ["up", "start"]:
    done()
if args[0] == "ps":
    done("outer-id")
if args[0] == "logs":
    failure = os.environ.get("FAILURE")
    done("no shutdown completion" if failure == "missing-shutdown" else
         "Daemon shutdown complete\nkilling dockerd with SIGKILL" if failure == "supervisor-kill" else
         "Daemon shutdown complete")
assert args[0] == "exec", args
args = args[1:]
assert args.pop(0) == "-T"
if args[0] == "--user":
    assert args[1] == "vkuser"
    args = args[2:]
assert args.pop(0) == "code-vibe"
if args[0] in ["sh", "touch", "test", "/usr/local/bin/vkvd-healthcheck.sh"]:
    done(code=1 if args[0] == "test" and os.environ.get("FAILURE") == "stale-run" else 0)
if args[0] == "timeout":
    args = args[2:]
assert args[:2] == ["docker", "--host=unix:///var/run/docker.sock"], args
args = args[2:]
if args[0] == "run":
    if "--name" in args:
        state["workload"] = args[args.index("--name") + 1]
        done("workload-id")
    if args[-1] == "/data/marker":
        done("corrupt" if os.environ.get("FAILURE") == "lost-data" else state["marker"])
    if "printf" in " ".join(args):
        state["marker"] = args[-1]
    done()
if args[0] == "inspect":
    done("true" if args[2] == "{{.State.Running}}" else
         "different-id" if os.environ.get("FAILURE") == "lost-container" else "workload-id")
if args[0] == "exec":
    if args[-1] == "/data/graceful-stop":
        done(code=1 if os.environ.get("FAILURE") == "missing-term" else 0)
    done()
if args[0] in ["volume", "rm", "info"]:
    done()
raise AssertionError(args)
'''


class LifecycleSmokeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        docker = self.root / "docker"
        docker.write_text(DOCKER)
        docker.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
                        FAKE_DOCKER_ROOT=str(self.root), VKVD_RESTART_CYCLES="3")

    def run_smoke(self, **env):
        result = subprocess.run(["bash", str(SCRIPT)], env=dict(self.env, **env),
                                capture_output=True, text=True, timeout=20)
        calls_path = self.root / "calls.jsonl"
        calls = [json.loads(line) for line in calls_path.read_text().splitlines()] if calls_path.exists() else []
        return result, calls

    def assert_cleanup(self, calls):
        self.assertTrue(any("rm" in call and "-f" in call for call in calls))
        self.assertTrue(any("volume" in call and "rm" in call for call in calls))

    def test_active_workload_survives_abrupt_and_graceful_cycles(self):
        result, calls = self.run_smoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum(call[:2] == ["compose", "kill"] for call in calls), 2)
        self.assertEqual(sum(call[:2] == ["compose", "stop"] for call in calls), 1)
        self.assertEqual(sum(call[-1] == "/usr/local/bin/vkvd-healthcheck.sh" for call in calls), 4)
        self.assert_cleanup(calls)

    def test_recovery_and_shutdown_failures_are_rejected_and_cleaned_up(self):
        for failure in ["outer-kill", "missing-shutdown", "supervisor-kill",
                        "missing-term", "lost-container", "lost-data", "stale-run"]:
            with self.subTest(failure=failure):
                result, calls = self.run_smoke(FAILURE=failure)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assert_cleanup(calls)
                (self.root / "calls.jsonl").unlink()
                (self.root / "state.json").unlink()

    def test_invalid_settings_do_not_touch_docker(self):
        for env in [{"VKVD_RESTART_CYCLES": "invalid"}, {"VKVD_DOCKER_TIMEOUT_SECONDS": "0"}]:
            with self.subTest(env=env):
                result, calls = self.run_smoke(**env)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])

    def test_stock_shutdown_budget_fits_both_compose_grace_periods(self):
        repo = SCRIPT.parents[1]
        config = configparser.RawConfigParser()
        config.read(repo / "supervisord.vkvd.conf")
        entrypoint = (repo / "docker-entrypoint.sh").read_text()
        dockerd_config = re.search(r'''cat > "\$conf_file" <<'EOF'\n(.*?)\nEOF''',
                                   entrypoint, re.DOTALL).group(1)
        config.read_string(dockerd_config)
        # Supervisor shuts down separate program groups sequentially, including
        # generated bundled plugin services (whose stopwaitsecs default is 10).
        budget = sum(config.getint(section, "stopwaitsecs", fallback=10)
                     for section in config.sections() if section.startswith("program:"))
        plugins = json.loads((repo / "plugins/builtin.plugins.json").read_text())["plugins"]
        budget += sum(len(plugin.get("services", [])) * 10 for plugin in plugins)
        for name in ["docker-compose.yaml", "docker-compose.qa.yaml"]:
            with self.subTest(compose=name):
                minutes = int(re.search(r"stop_grace_period: (\d+)m",
                                        (repo / name).read_text()).group(1))
                self.assertGreaterEqual(minutes * 60, budget + 30)


if __name__ == "__main__":
    unittest.main()
