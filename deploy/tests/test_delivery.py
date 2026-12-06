"""Exercise the manager rollout with fake services and adapt the real TLS config offline."""

import json
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

from test_deployment import BASH, ROOT, bash_path

REPOSITORY = "ghcr.io/team/agenthub/backend"
OLD = REPOSITORY + "@sha256:" + "a" * 64
NEW = REPOSITORY + "@sha256:" + "b" * 64
SCRIPTS = ROOT / "deploy/scripts"

HARNESS = r'''
source "$SCRIPT/rollout.sh"
cd "$STATE_DIR"
REPLY_MODE=${REPLY_MODE:-fixed}
release_preflight() { verify_live_provider; }
docker() {
  local svc=${!#}
  case "$1 $2" in
    'service inspect')
      case "$4" in
        *Replicas*) echo "$API_REPLICAS" ;;
        *UpdateStatus*) echo "${UPDATE_STATUS:-completed}" ;;
        *ContainerSpec.Image*) cat "$svc" ;;
        *REPLY_MODE=*)
          if [[ $4 == *"REPLY_MODE=${LIVE_MODE:-$REPLY_MODE}\""* ]]; then echo match; fi ;;
        *OPENAI_MODEL=*)
          if [[ $4 == *"OPENAI_MODEL=${LIVE_MODEL:-$OPENAI_MODEL}\""* ]]; then echo match; fi ;;
        *ContainerSpec.Secrets*) printf '%s\n' "${OLD_OPENAI_SECRET:-}" ;;
        *) exit 90 ;;
      esac ;;
    'service update')
      printf '%s\n' "$*" >> trace
      [[ " $* " == *" --image $AGENTHUB_IMAGE "* && " $* " == *" --update-order start-first "* &&
         " $* " == *" --update-parallelism 1 "* && " $* " == *" --update-failure-action pause "* ]]
      printf '%s\n' "$AGENTHUB_IMAGE" > "$svc" ;;
    *) exit 91 ;;
  esac
}
health_probe() {
  local id=${!#}
  case "$*" in
    *UpdateStatus*)
      if [[ $id == test_db ]]; then echo completed
      elif [[ $(cat "$id") == "$AGENTHUB_IMAGE" ]]; then echo "${CANDIDATE_STATUS:-completed}"
      else echo "${BASELINE_STATUS:-completed}"; fi ;;
    *"service ps"*)
      echo "$id.1"
      if [[ $id != test_db && ${FAULT:-} != missing-replica ]]; then echo "$id.2"; fi ;;
    *Status.ContainerStatus*) echo "manager|running|$id" ;;
    *ContainerSpec.Image*)
      if [[ $id == test_worker.2 && ${FAULT:-} == wrong-image ]]; then echo "$AGENTHUB_IMAGE"
      else cat "${id%.*}"; fi ;;
    *State.Health*)
      if [[ $id == test_worker.2 && ${FAULT:-} == unhealthy ]] ||
         [[ $id == test_api.1 && ${FAULT:-} == timeout && $(cat test_api) == "$AGENTHUB_IMAGE" ]]; then
        echo 'running|unhealthy'
      else echo 'running|healthy'; fi ;;
    *) return 90 ;;
  esac
}
sleep() { SECONDS=$deadline; }
run_setup() { echo "setup $*" >> trace; [[ ${FAULT:-} != migration ]]; }
python3() { echo monitor >> trace; [[ ${FAULT:-} != monitor ]]; }
rollout "$ACTION" "$STATE_DIR/release"
'''


class RolloutTests(unittest.TestCase):
    def test_rollout_uses_configured_ingress_subnet_for_api_only(self):
        result = self.invoke(FORWARDED_ALLOW_IPS="127.0.0.1,10.42.0.0/24", BOOTSTRAP_USERNAME="shared-grader")
        self.assertEqual(result.returncode, 0, result.stderr)
        updates = [line for line in self.trace.read_text().splitlines() if line.startswith("service update")]
        self.assertIn("FORWARDED_ALLOW_IPS=127.0.0.1,10.42.0.0/24", updates[0])
        self.assertNotIn("FORWARDED_ALLOW_IPS", updates[1])
        self.assertIn("BOOTSTRAP_USERNAME=shared-grader", updates[0])

    def test_existing_manager_config_must_match_actual_custom_ingress_before_rollout(self):
        command = r'''
source "$SCRIPT/rollout.sh"
docker() {
  [[ "$1 $2 $3" == 'network inspect ingress' ]] || exit 90
  printf '%s\n' "$INGRESS_CONFIG"
}
source() {
  if [[ $1 == /etc/agenthub-delivery/config ]]; then builtin source "$DELIVERY_CONFIG"
  else builtin source "$@"; fi
}
configure() { STACK=test; API_REPLICAS=2; WORKER_REPLICAS=2; IMAGE_MODE=registry; STORAGE_MODE=volume; }
rollout() {
  update_args=()
  provider_update_args api test_api
  printf '%s\n' "${update_args[@]}"
}
delivery_main deploy
'''
        config = self.directory / "delivery-config"
        for setting in ("", "127.0.0.1,10.0.0.0/24", "*", "127.0.0.1,10.42.0.0/24"):
            with self.subTest(setting=setting):
                config.write_text(f"FORWARDED_ALLOW_IPS='{setting}'\nBOOTSTRAP_USERNAME=shared-grader\n")
                result = subprocess.run([BASH, "-c", command], capture_output=True, text=True, timeout=5,
                    env=dict(os.environ, SCRIPT=bash_path(SCRIPTS), DELIVERY_CONFIG=bash_path(config),
                             IMAGE_REPOSITORY=REPOSITORY, REPLY_MODE="fixed",
                             SSH_ORIGINAL_COMMAND="deploy sha256:" + "b" * 64,
                             DEPLOY_LOCK_PATH=bash_path(self.directory / "lock"),
                             INGRESS_CONFIG='[{"Subnet":"10.42.0.0/24"}]'))
                if setting == "127.0.0.1,10.42.0.0/24":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("FORWARDED_ALLOW_IPS=" + setting, result.stdout)
                    self.assertIn("BOOTSTRAP_USERNAME=shared-grader", result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Manager", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_ingress_discovery_rejects_missing_invalid_or_unbounded_networks(self):
        command = 'source "$SCRIPT/common.sh"; docker() { printf "%s" "$INGRESS_CONFIG"; }; ingress_proxy_trust'
        for config in ("[]", "invalid", '[{}]', '[{"Subnet":"0.0.0.0/0"}]', '[{"Subnet":"bad"}]'):
            with self.subTest(config=config):
                result = subprocess.run([BASH, "-c", command], capture_output=True, text=True, timeout=5,
                    env=dict(os.environ, SCRIPT=bash_path(SCRIPTS), INGRESS_CONFIG=config))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_openai_rollout_preserves_worker_mount_and_model_through_rollback(self):
        settings = dict(REPLY_MODE="openai", OPENAI_MODEL="gpt-5.4-mini", OPENAI_API_KEY_SECRET="test-openai-v2",
                        OLD_OPENAI_SECRET="test-openai-v2")
        result = self.invoke(**settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        updates = [line for line in self.trace.read_text().splitlines() if line.startswith("service update")]
        self.assertIn("REPLY_MODE=openai", updates[0])
        self.assertNotIn("--secret-add", updates[0])
        self.assertIn("SESSION_COOKIE_SECURE=true", updates[0])
        self.assertIn("FORWARDED_ALLOW_IPS=127.0.0.1,10.0.0.0/24", updates[0])
        self.assertNotIn("--secret-rm", updates[1])
        self.assertNotIn("--secret-add", updates[1])
        self.assertIn("OPENAI_MODEL=gpt-5.4-mini", updates[1])
        self.assertIn("cat /run/secrets/openai_api_key", updates[1])
        result = self.invoke("rollback", OLD, **settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        worker_update = self.trace.read_text().splitlines()[-2]
        self.assertIn("OPENAI_MODEL=gpt-5.4-mini", worker_update)
        self.assertNotIn("--secret-rm", worker_update)
        self.assertNotIn("--secret-add", worker_update)

    def test_same_image_still_applies_provider_configuration_without_running_migrations(self):
        result = self.invoke(image=OLD, REPLY_MODE="openai", OPENAI_MODEL="gpt-5.4-mini",
                             OPENAI_API_KEY_SECRET="test-openai", OLD_OPENAI_SECRET="test-openai")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("setup ", self.trace.read_text())
        self.assertEqual(self.trace.read_text().count("REPLY_MODE=openai"), 2)
        self.assertFalse(self.record.exists())

    def test_provider_drift_blocks_delivery_before_migration(self):
        cases = [
            dict(REPLY_MODE="fixed", LIVE_MODE="openai"),
            dict(REPLY_MODE="openai", OPENAI_MODEL="wrong", LIVE_MODEL="live-model"),
            dict(REPLY_MODE="openai", OPENAI_MODEL="live-model",
                 OPENAI_API_KEY_SECRET="wrong", OLD_OPENAI_SECRET="live-secret"),
        ]
        for settings in cases:
            with self.subTest(settings=settings):
                result = self.invoke(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("differs from the running", result.stderr)
                self.assertFalse(self.record.exists())
                self.assertEqual(self.trace.read_text(), "")

    def test_fixed_fallback_removes_model_secret_and_does_not_read_it(self):
        result = self.invoke(REPLY_MODE="fixed", OLD_OPENAI_SECRET="test-openai")
        self.assertEqual(result.returncode, 0, result.stderr)
        update = next(line for line in self.trace.read_text().splitlines() if line.endswith("test_worker"))
        self.assertIn("--secret-rm test-openai", update)
        self.assertNotIn("--secret-add", update)
        self.assertNotIn("cat /run/secrets/openai_api_key", update)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        for role in ("api", "worker"):
            (self.directory / ("test_" + role)).write_text(OLD + "\n")
        self.record = self.directory / "release"
        self.trace = self.directory / "trace"
        self.trace.touch()

    def invoke(self, action="deploy", image=NEW, **settings):
        env = dict(os.environ, SCRIPT=bash_path(SCRIPTS), STATE_DIR=bash_path(self.directory),
                   IMAGE_REPOSITORY=REPOSITORY, AGENTHUB_IMAGE=image, ACTION=action, STACK="test",
                   API_REPLICAS="2", WORKER_REPLICAS="2", DB_NODE="manager", API_PUBLISHED_PORT="18000",
                   SCRIPT_DIR=bash_path(SCRIPTS), MANAGER_ID="manager", DEPLOY_TIMEOUT="30", **settings)
        return subprocess.run([BASH, "-c", HARNESS], env=env, capture_output=True, text=True, timeout=15)

    def test_migration_then_ordered_rollout_and_approved_rollback(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.trace.read_text().splitlines()
        self.assertEqual(len(log), 4)
        self.assertEqual("setup " + NEW, log[0])
        self.assertTrue(log[1].endswith("test_api"))
        self.assertTrue(log[2].endswith("test_worker"))
        self.assertEqual(log[3], "monitor")
        self.assertEqual(self.record.read_text().split(), ["deployed", OLD, NEW])
        self.assertNotEqual(self.invoke("rollback", NEW).returncode, 0)
        self.assertEqual(self.trace.read_text().splitlines(), log)
        result = self.invoke("rollback", OLD)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.record.read_text().split(), ["reverted", OLD, NEW])
        self.assertEqual(self.trace.read_text().count("setup "), 1)
        self.assertEqual((self.directory / "test_worker").read_text().strip(), OLD)

    def test_interrupted_rollout_blocks_redeploy_and_recovers_only_apps(self):
        self.assertNotEqual(self.invoke(FAULT="timeout").returncode, 0)
        self.assertEqual(self.record.read_text().split(), ["pending", OLD, NEW])
        self.assertEqual((self.directory / "test_worker").read_text().strip(), OLD)
        log = self.trace.read_text()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.trace.read_text(), log)
        result = self.invoke("rollback", OLD, UPDATE_STATUS="paused")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(" --force ", self.trace.read_text())
        self.assertEqual(self.trace.read_text().count("setup "), 1)

    def test_failed_migration_leaves_applications_on_previous_digest(self):
        self.assertNotEqual(self.invoke(FAULT="migration").returncode, 0)
        self.assertEqual(self.record.read_text().split(), ["migrating", OLD, NEW])
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertNotEqual(self.invoke("rollback", OLD).returncode, 0)
        self.assertEqual(self.trace.read_text().count("setup "), 1)
        self.assertNotIn("service update", self.trace.read_text())

    def test_completed_rollback_allows_a_healthy_baseline(self):
        result = self.invoke(BASELINE_STATUS="rollback_completed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.record.read_text().split(), ["deployed", OLD, NEW])

    def test_completed_rollback_still_requires_all_healthy_replicas_on_the_baseline_digest(self):
        for fault, diagnostic in (("unhealthy", "running|unhealthy"), ("wrong-image", "approved image"),
                                  ("missing-replica", "1 desired tasks, expected 2")):
            with self.subTest(fault=fault):
                result = self.invoke(BASELINE_STATUS="rollback_completed", FAULT=fault)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(diagnostic, result.stderr)
                self.assertEqual(self.trace.read_text(), "")

    def test_paused_failed_and_unfinished_baseline_updates_block_migration(self):
        for status in ("paused", "failed", "rollback_started", "rollback_paused", "rollback_failed"):
            with self.subTest(status=status):
                result = self.invoke(BASELINE_STATUS=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"Update failed for test_api ({status})", result.stderr)
                self.assertEqual(self.trace.read_text(), "")

    def test_completed_rollback_fails_the_candidate_gate(self):
        result = self.invoke(CANDIDATE_STATUS="rollback_completed")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Update failed for test_api (rollback_completed)", result.stderr)
        self.assertEqual(self.record.read_text().split(), ["pending", OLD, NEW])
        self.assertEqual((self.directory / "test_worker").read_text().strip(), OLD)

    def test_setup_requires_success_from_the_requested_image(self):
        script = r'''
set -euo pipefail
source "$SCRIPT/common.sh"
docker() {
  case "$*" in
    *Spec.Mode.Replicated*) echo 0 ;;
    *RestartPolicy.Condition*) echo none ;;
    "service ps"*) echo old; if [[ -e "$TRACE" ]]; then echo new; fi ;;
    "service update"*) [[ " $* " == *" --image $CANDIDATE --with-registry-auth "* ]]; echo started > "$TRACE" ;;
    *Status.State*) echo complete ;;
    *Spec.ContainerSpec.Image*) echo "$ACTUAL" ;;
    *ExitCode*) echo 0 ;;
    "service scale"*) echo disarmed >> "$TRACE" ;;
    *) exit 90 ;;
  esac
}
probe_before_deadline() { shift; "$@"; }
wait_stopped() { :; }
run_setup "$CANDIDATE"
'''
        for actual in (OLD, NEW):
            trace = self.directory / actual[-8:]
            result = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=5,
                                    env=dict(os.environ, SCRIPT=bash_path(SCRIPTS), STACK="test", DEPLOY_TIMEOUT="20",
                                             ACTUAL=actual, CANDIDATE=NEW, TRACE=bash_path(trace)))
            self.assertEqual(result.returncode == 0, actual == NEW, result.stderr)
            self.assertEqual("disarmed" in trace.read_text(), actual == NEW)

    def test_failed_final_monitor_preserves_recovery_record(self):
        self.assertNotEqual(self.invoke(FAULT="monitor").returncode, 0)
        self.assertTrue(self.record.read_text().startswith("pending "))

    def test_healthy_old_task_cannot_satisfy_new_digest_gate(self):
        script = r'''
source "$SCRIPT/common.sh"
health_probe() {
  case "$*" in
    *UpdateStatus*) echo completed ;;
    *"service ps"*) echo task-id ;;
    *ContainerSpec.Image*) echo "$ACTUAL" ;;
    *Status.ContainerStatus*) echo 'manager|running|container-id' ;;
    *State.Health*) echo 'running|healthy' ;;
    *) return 90 ;;
  esac
}
service_healthy test_api 1 30 '' "$CANDIDATE"
'''
        for actual in (OLD, NEW):
            result = subprocess.run([BASH, "-c", script], capture_output=True, timeout=5,
                                    env=dict(os.environ, SCRIPT=bash_path(SCRIPTS), MANAGER_ID="manager",
                                             CANDIDATE=NEW, ACTUAL=actual))
            self.assertEqual(result.returncode == 0, actual == NEW)

    def test_rollback_rejects_drift_and_missing_record(self):
        self.assertNotEqual(self.invoke("rollback", OLD).returncode, 0)
        self.record.write_text(f"pending {OLD} {NEW}\n")
        (self.directory / "test_worker").write_text(NEW.replace("b" * 64, "c" * 64))
        self.assertNotEqual(self.invoke("rollback", OLD).returncode, 0)
        self.assertEqual(self.trace.read_text(), "")

    def test_forced_command_rejects_unrecognized_requests_before_reading_config(self):
        for request in ["", "deploy latest", "rollback sha256:123", "deploy " + NEW, "deploy sha256:" + "a"*64 + " extra"]:
            result = subprocess.run([BASH, bash_path(SCRIPTS / "rollout.sh")],
                                    env=dict(os.environ, SSH_ORIGINAL_COMMAND=request),
                                    capture_output=True, text=True, timeout=5)
            self.assertIn("Expected deploy or rollback", result.stderr)
            self.assertNotEqual(result.returncode, 0)


    def test_forced_ssh_keys_are_scoped_to_one_operation(self):
        startup = self.directory / "startup.sh"
        startup.write_text(
            'source() { if [[ $1 == /etc/agenthub-delivery/config ]]; then echo authorized; exit 0; fi; '
            'builtin source "$@"; }\n', newline="\n",
        )
        for operation in ("deploy", "rollback"):
            env = dict(os.environ, SSH_ORIGINAL_COMMAND=f"{operation} sha256:" + "a" * 64,
                       BASH_ENV=bash_path(startup))
            result = subprocess.run([BASH, bash_path(SCRIPTS / "rollout.sh"), operation],
                                    env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "authorized")
            for arguments in ([], ["rollback" if operation == "deploy" else "deploy"], [operation, "extra"]):
                result = subprocess.run([BASH, bash_path(SCRIPTS / "rollout.sh"), *arguments],
                                        env=env, capture_output=True, text=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("not permitted by this delivery key", result.stderr)


class VolumeTests(unittest.TestCase):
    def check(self, uuid="expected", options="rw,relatime", percent=79):
        cmd = r'''
findmnt() { if [[ $3 == UUID ]]; then echo "$ACTUAL_UUID"; else echo "$OPTIONS"; fi; }
df() { printf 'header\n/dev/test 100 79 21 %s%% /mnt/db\n' "$PERCENT"; }
source "$SCRIPT/check_volume.sh"
'''
        return subprocess.run([BASH, "-c", cmd], capture_output=True, timeout=5, env=dict(
            os.environ, SCRIPT=bash_path(SCRIPTS), POSTGRES_VOLUME_MOUNT="/mnt/db",
            POSTGRES_VOLUME_UUID="expected", ACTUAL_UUID=uuid, OPTIONS=options, PERCENT=str(percent)))

    def test_capacity_mount_identity_and_read_only_alerts(self):
        self.assertEqual(self.check().returncode, 0)
        for options in [dict(uuid=""), dict(uuid="wrong"), dict(options="ro"), dict(percent=80)]:
            with self.subTest(options=options):
                self.assertNotEqual(self.check(**options).returncode, 0)


class WorkflowTests(unittest.TestCase):
    def test_required_pr_status_cannot_skip_checks_or_publish_after_failure(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf8")
        release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf8")
        job = ci.split("\n  containers-and-tests:\n", 1)[1]
        settings, steps = job.split("    steps:\n", 1)
        # Branch protection requires this job ID as its check name.
        # 分支保护以此任务 ID 作为必需检查名。
        self.assertNotRegex(settings, r"(?m)^    (name|if):")
        required_steps = steps.split("      - name: Export the tested runtime image", 1)[0]
        self.assertNotRegex(settings + required_steps, r"(?m)^\s*(if|continue-on-error):")
        for command in ("python -m unittest discover -s deploy/tests", "node --test",
                        "ruff check . && ruff format --check .", "docker compose run --rm test",
                        "docker compose exec -T api python -m app.smoke"):
            self.assertIn(command, required_steps)
        # With no status override, Actions requires successful completion of both dependencies.
        # 没有状态覆盖时，Actions 要求这两个依赖都成功后才能执行发布。
        publish = release.split("\n  publish:\n", 1)[1].split("    steps:", 1)[0]
        self.assertIn("needs: [verify-reviewed-merge, required-checks]", publish)
        self.assertNotRegex(publish, r"(?m)^    (if|continue-on-error):")
        # Keep the folded delivery condition a boolean expression, including when publication fails.
        # 保持多行部署条件为布尔表达式，发布失败时也不能变成非空字符串。
        deliver = release.split("\n  deliver:\n", 1)[1]
        condition = deliver.split("    if: >-\n", 1)[1].split("\n    environment:", 1)[0]
        self.assertTrue(condition.strip().startswith("!cancelled() &&"))
        self.assertNotIn("${{", condition)

    def test_pr_runs_only_ci_and_main_publishes_after_one_ci(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf8")
        release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf8")
        self.assertIn("\n  pull_request:\n", ci)
        self.assertNotIn("\n  push:", ci)
        self.assertNotIn("packages: write", ci)
        self.assertNotIn("environment: production", ci)
        self.assertNotIn("pull_request", release)
        self.assertIn("\n  push:\n    branches: [main]", release)
        self.assertEqual(release.count("uses: ./.github/workflows/ci.yml"), 1)
        self.assertNotIn("unittest discover", release)
        publish = release.split("\n  publish:\n")[1].split("\n  deliver:\n")[0]
        self.assertIn("needs: [verify-reviewed-merge, required-checks]", publish)
        self.assertIn("run: python3 .github/scripts/verify_release_pr.py", release)
        self.assertIn("FROM agenthub-ci-backend:dev", publish)
        self.assertIn("github.event_name == 'push' || inputs.operation == 'deploy'", release)
        self.assertIn("OPERATION: ${{ inputs.operation || 'deploy' }}", release)
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.operation == 'rollback'", release)
        self.assertNotIn("cancel-in-progress: true", release)
        self.assertIn("group: agenthub-production\n      queue: max\n      cancel-in-progress: false", release)
        self.assertLess(release.index("Verify independent rollback approval"), release.index("Request the approved manager operation"))

    def test_superseded_or_unverifiable_main_revision_stops_before_ssh(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf8")
        step = workflow.split("      - name: Check that the approved deployment is still current\n")[1]
        self.assertIn("if: inputs.operation != 'rollback'", step.split("run: |", 1)[0])
        script = textwrap.dedent(step.split("        run: |\n")[1].split("      - name:", 1)[0])
        for current, status, accepted in [("abc", "0", True), ("def", "0", False), ("abc", "1", False)]:
            env = dict(os.environ, GITHUB_REPOSITORY="team/agenthub", GITHUB_SHA="abc", CURRENT=current, STATUS=status)
            fake = 'gh() { echo "$CURRENT"; return "$STATUS"; }\n'
            result = subprocess.run([BASH, "-c", fake + script], env=env, capture_output=True, timeout=5)
            self.assertEqual(result.returncode == 0, accepted)

    def test_only_manual_rollback_uses_independent_environment_approval(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf8")
        step = workflow.split("      - name: Verify independent rollback approval\n", 1)[1]
        self.assertTrue(step.startswith("        if: github.event_name == 'workflow_dispatch' && inputs.operation == 'rollback'\n"))
        script = textwrap.dedent(step.split("        run: |\n", 1)[1].split("      - name:", 1)[0])
        fake = r'''
gh() {
  [[ "$*" == "api repos/team/agenthub/actions/runs/9/approvals" ]] || return 2
  printf '%s\n' "$REVIEWS"
  return "$API_STATUS"
}
python3() { "$TEST_PYTHON" "$@"; }
'''
        valid = {"state": "approved", "user": {"id": 8, "type": "User"}, "environments": [{"name": "production"}]}
        for label, reviews, attempt, status, accepted in (
            ("approved", [valid], "1", "0", True),
            ("no reviews", [], "1", "0", False),
            ("self approval", [dict(valid, user={"id": 7, "type": "User"})], "1", "0", False),
            ("missing reviewer", [dict(valid, user={})], "1", "0", False),
            ("bot reviewer", [dict(valid, user={"id": 8, "type": "Bot"})], "1", "0", False),
            ("wrong environment", [dict(valid, environments=[{"name": "staging"}])], "1", "0", False),
            ("rejected", [dict(valid, state="rejected")], "1", "0", False),
            ("rerun", [valid], "2", "0", False),
            ("API failure", [valid], "1", "1", False),
        ):
            with self.subTest(label=label):
                env = dict(os.environ, GITHUB_RUN_ATTEMPT=attempt, GITHUB_REPOSITORY="team/agenthub",
                           GITHUB_RUN_ID="9", GITHUB_ACTOR_ID="7", TEST_PYTHON=sys.executable,
                           REVIEWS=json.dumps(reviews), API_STATUS=status)
                result = subprocess.run([BASH, "-c", fake + script], env=env, capture_output=True, timeout=10)
                self.assertEqual(result.returncode == 0, accepted, result.stderr)

    def test_ssh_request_uses_only_the_digest_approved_for_the_operation(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf8")
        job = workflow.split("\n  deliver:\n", 1)[1]
        for gate in ["environment: ${{ inputs.operation == 'rollback' && 'production' || 'production-auto' }}",
                     "github.ref == 'refs/heads/main'",
                     "needs.publish.result == 'success'", "StrictHostKeyChecking=yes"]:
            self.assertIn(gate, job)
        step = job.split("      - name: Request the approved manager operation\n", 1)[1]
        script = textwrap.dedent(step.split("        run: |\n", 1)[1])
        fake = 'ssh() { printf "%s\\n" "${!#}"; }\n'
        with tempfile.TemporaryDirectory() as tmp:
            for action, published, rollback, expected in [
                ("deploy", NEW, OLD, NEW), ("rollback", NEW, OLD, OLD),
                ("deploy", "", OLD, ""), ("rollback", NEW, "", ""), ("other", NEW, OLD, ""),
            ]:
                env = dict(os.environ, OPERATION=action, TARGET="delivery@manager", RUNNER_TEMP=bash_path(tmp),
                           PUBLISHED_DIGEST=published.partition("@")[2], ROLLBACK_DIGEST=rollback.partition("@")[2],
                           HOST_KEY="fixture", IDENTITY="fixture")
                result = subprocess.run([BASH, "-c", fake + script], env=env, capture_output=True, text=True, timeout=5)
                with self.subTest(action=action, expected=expected):
                    if expected:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.strip(), action + " " + expected.split("@")[1])
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                    self.assertEqual(list(Path(tmp).iterdir()), [])


@unittest.skipUnless(shutil.which("caddy"), "Install Caddy to run configuration adaptation")
class HttpsTests(unittest.TestCase):
    def adapt(self, domain, port):
        return subprocess.run(["caddy", "adapt", "--config", str(ROOT / "deploy/caddy/Caddyfile")],
                              env=dict(os.environ, AGENTHUB_DOMAIN=domain, API_PUBLISHED_PORT=port),
                              capture_output=True, text=True, timeout=10)

    def test_public_host_automatic_https_and_unbuffered_sse(self):
        result = self.adapt("agenthub.example.org", "18001")
        self.assertEqual(result.returncode, 0, result.stderr)
        server, = json.loads(result.stdout)["apps"]["http"]["servers"].values()
        self.assertEqual(server["listen"], [":443"])
        self.assertNotIn("automatic_https", server)
        route, = server["routes"]
        self.assertEqual(route["match"], [{"host": ["agenthub.example.org"]}])
        handlers = route["handle"][0]["routes"][0]["handle"]
        proxy, = (h for h in handlers if h["handler"] == "reverse_proxy")
        self.assertEqual(proxy["upstreams"], [{"dial": "127.0.0.1:18001"}])
        self.assertNotIn("response_buffers", proxy)
        self.assertIn("Strict-Transport-Security", str(handlers))

    def test_empty_or_plain_http_site_fails_closed(self):
        for domain in ("", "http://agenthub.example.org"):
            with self.subTest(domain=domain):
                self.assertNotEqual(self.adapt(domain, "18000").returncode, 0)

    def test_redirect_and_event_arrival_before_upstream_closes(self):
        release = threading.Event()
        forwarded = []

        class Stream(BaseHTTPRequestHandler):
            def do_GET(self):
                forwarded.append(self.headers.get("X-Forwarded-For"))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b"data: ready\n\n")
                self.wfile.flush()
                release.wait(8)

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Stream) as upstream:
            threading.Thread(target=upstream.serve_forever, daemon=True).start()
            with socket.socket() as plain, socket.socket() as secure:
                for listener in (plain, secure):
                    listener.bind(("127.0.0.1", 0))
                http_port, https_port = plain.getsockname()[1], secure.getsockname()[1]
            directory = Path(tmp)
            options = (
                "{\n admin off\n persist_config off\n local_certs\n skip_install_trust\n"
                f' default_bind 127.0.0.1\n storage file_system "{directory.as_posix()}/pki"\n'
                f" http_port {http_port}\n https_port {https_port}\n}}\n"
            )
            config = directory / "Caddyfile"
            config.write_text(options + (ROOT / "deploy/caddy/Caddyfile").read_text(), encoding="utf8")
            env = dict(os.environ, AGENTHUB_DOMAIN="localhost", API_PUBLISHED_PORT=str(upstream.server_port),
                       APPDATA=tmp, XDG_DATA_HOME=tmp, XDG_CONFIG_HOME=tmp)
            proc = subprocess.Popen(["caddy", "run", "--config", str(config)], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                ca = directory / "pki/pki/authorities/local/root.crt"
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    self.assertIsNone(proc.poll(), "Caddy exited before serving the test site")
                    if ca.exists():
                        try:
                            context = ssl.create_default_context(cafile=str(ca))
                            with socket.create_connection(("127.0.0.1", https_port), timeout=0.5) as sock:
                                with context.wrap_socket(sock, server_hostname="localhost"):
                                    break
                        except OSError:
                            pass
                    time.sleep(0.05)
                conn = HTTPConnection("localhost", http_port, timeout=3)
                try:
                    conn.request("GET", "/events")
                    response = conn.getresponse()
                    self.assertEqual(response.status, 308)
                    self.assertEqual(response.getheader("Location"), "https://localhost/events")
                finally:
                    conn.close()
                conn = HTTPSConnection("localhost", https_port, timeout=3, context=ssl.create_default_context(cafile=str(ca)))
                try:
                    conn.request("GET", "/events", headers={"X-Forwarded-For": "198.51.100.99"})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(forwarded, ["127.0.0.1"])
                    self.assertEqual(response.getheader("Strict-Transport-Security"), "max-age=31536000")
                    self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
                    self.assertEqual(response.readline(), b"data: ready\n")
                    self.assertEqual(response.readline(), b"\n")
                finally:
                    conn.close()
            finally:
                release.set()
                proc.terminate()
                proc.wait(timeout=10)
                upstream.shutdown()
