"""Regression checks for the shared YAML; no deployment or baseline approval.

Set BACKSTOP_TEST_APP to an installed app to also exercise its real Node CLIs
with temporary HTTP previews and a fake capture command (no browser needed).
"""

import errno
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
# BaseLoader keeps GitHub's YAML 1.2 `on` key from becoming YAML 1.1 True.
WORKFLOW = yaml.load(
    (ROOT / ".github/workflows/workflow.yml").read_text(), Loader=yaml.BaseLoader
)
VISUAL = WORKFLOW["jobs"]["backstop"]
GENERATE = yaml.load(
    (ROOT / ".github/workflows/generate-bs-images.yml").read_text(), Loader=yaml.BaseLoader
)
REFERENCE = GENERATE["jobs"]["generate_images"]
APP = os.environ.get("BACKSTOP_TEST_APP")


def step(name, job=VISUAL):
    return next(item for item in job["steps"] if item["name"] == name)


def execute(script, cwd, env):
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        cwd=cwd,
        env=dict(os.environ, **env),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=40,
    )


class WorkflowTests(unittest.TestCase):
    def test_pr_only_job_and_limits(self):
        self.assertEqual(VISUAL["if"], "github.event_name == 'pull_request'")
        self.assertNotIn("needs", VISUAL)
        self.assertEqual(VISUAL["runs-on"], "ubuntu-24.04")
        self.assertEqual(VISUAL["timeout-minutes"], "30")
        self.assertEqual(VISUAL["env"]["WAIT_ON_TIMEOUT"], "300000")
        self.assertEqual(VISUAL["env"]["PORT"], "3000")
        self.assertEqual(VISUAL["env"]["testBaseUrl"], "http://localhost:3000")
        self.assertEqual(VISUAL["permissions"], {"contents": "read", "packages": "read"})
        self.assertEqual(list(WORKFLOW["on"]["workflow_call"]["inputs"]), ["app_path"])

    def test_all_run_steps_are_valid_bash(self):
        for job in (*WORKFLOW["jobs"].values(), *GENERATE["jobs"].values()):
            for item in job["steps"]:
                if "run" in item:
                    with self.subTest(step=item["name"]):
                        result = subprocess.run(
                            ["bash", "-n"], input=item["run"], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        )
                        self.assertEqual(result.returncode, 0, result.stdout)

    def test_reference_generation_is_separate_and_capture_setup_matches(self):
        self.assertEqual(GENERATE["on"], WORKFLOW["on"])
        self.assertEqual(list(GENERATE["jobs"]), ["generate_images"])
        self.assertNotIn("needs", REFERENCE)
        self.assertNotIn("if", REFERENCE)
        for key in ("runs-on", "timeout-minutes", "permissions", "defaults", "env"):
            self.assertEqual(REFERENCE[key], VISUAL[key], key)
        # Guard against environment drift between generation and comparison.
        for index in (0, 2, 3, 4, 5):
            self.assertEqual(REFERENCE["steps"][index], VISUAL["steps"][index])
        capture = step("Start preview, run safety checks and generate references", REFERENCE)
        comparison = step("Start preview, run safety checks and compare screenshots")
        self.assertEqual(capture["run"], comparison["run"].replace("backstop test --config", "backstop reference --config"))
        self.assertNotIn("backstop reference", yaml.dump(WORKFLOW))
        self.assertNotIn("backstop approve", yaml.dump(GENERATE))

    def test_reference_artifacts_only_offer_successful_candidates(self):
        for name in ("Package Backstop reference candidates", "Upload Backstop reference candidates"):
            self.assertEqual(step(name, REFERENCE)["if"], "success() && steps.detect.outputs.enabled == 'true'")
        artifact = step("Upload Backstop reference candidates", REFERENCE)["with"]
        self.assertEqual(artifact["retention-days"], "14")
        self.assertEqual(artifact["if-no-files-found"], "error")
        self.assertIn("${{ github.run_attempt }}", artifact["name"])
        self.assertTrue(artifact["path"].endswith(".tar.gz"))
        logs = step("Upload reference generation failure logs", REFERENCE)
        self.assertEqual(logs["if"], "failure() && steps.detect.outputs.enabled == 'true'")
        self.assertEqual(logs["with"]["path"], "${{ format('{0}/backstop_data/ci', inputs.app_path) }}")

    def test_reference_archive_contains_images_and_metadata_not_test_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "apps/search"
            data = app / "backstop_data"
            for name in ("reference/nested", "ci", "regression_tests", "html-report"):
                (data / name).mkdir(parents=True)
            (data / "reference/nested/expected.png").write_bytes(b"reference")
            (data / "ci/capture-environment.json").write_text('{"checkedOutCommit":"tested-sha"}')
            (data / "regression_tests/actual.png").write_bytes(b"not-a-reference")
            result = execute(step("Package Backstop reference candidates", REFERENCE)["run"], app, {
                "RUNNER_TEMP": temp, "APP_KEY": "test", "GITHUB_STEP_SUMMARY": str(Path(temp) / "summary"),
            })
            self.assertEqual(result.returncode, 0, result.stdout)
            review = Path(temp) / "review"
            review.mkdir()
            subprocess.run(["tar", "-xzf", str(Path(temp) / "backstop-reference-test.tar.gz"), "-C", str(review)], check=True)
            self.assertEqual((review / "backstop_data/reference/nested/expected.png").read_bytes(), b"reference")
            self.assertEqual(json.loads((review / "backstop_data/ci/capture-environment.json").read_text())["checkedOutCommit"], "tested-sha")
            self.assertFalse((review / "backstop_data/regression_tests").exists())
            self.assertFalse((review / "backstop_data/html-report").exists())

    def test_detection_precedes_install_and_guards_all_work(self):
        steps = VISUAL["steps"]
        self.assertEqual(steps[1]["id"], "detect")
        for item in steps[2:]:
            with self.subTest(step=item["name"]):
                self.assertIn("steps.detect.outputs.enabled == 'true'", item["if"])
        for name in ("Package Backstop evidence", "Upload Backstop evidence"):
            self.assertIn("always()", step(name)["if"])
        artifact = step("Upload Backstop evidence")["with"]
        self.assertEqual(artifact["retention-days"], "14")
        self.assertEqual(artifact["if-no-files-found"], "error")
        self.assertTrue(artifact["path"].endswith(".tar.gz"))
        self.assertIn("${{ github.run_attempt }}", artifact["name"])

    def test_evidence_summary_prints_approval_guide_without_modifying_images(self):
        for report_available in (True, False):
            with self.subTest(report=report_available), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                app = root / "apps/search"
                data = app / "backstop_data"
                files = {
                    "reference/expected.png": b"old baseline",
                    "ci/backstop.log": b"comparison failed or setup incomplete\n",
                }
                if report_available:
                    files.update({
                        "regression_tests/run/actual.png": b"new capture",
                        "regression_tests/run/failed_diff_expected.png": b"review candidate",
                        "html-report/index.html": b'<img src="../regression_tests/run/actual.png">',
                    })
                for relative, contents in files.items():
                    path = data / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(contents)

                # The summary contains shell examples, but must never execute them.
                bin_dir = root / "bin"
                bin_dir.mkdir()
                unexpected = root / "unexpected-command"
                for command in ("npm", "npx", "git", "backstop"):
                    executable = bin_dir / command
                    executable.write_text('#!/bin/sh\nprintf "unexpected command\\n" >> "$UNEXPECTED_COMMAND_LOG"\nexit 99\n')
                    executable.chmod(0o755)
                summary = root / "summary.md"
                summary.write_text("Existing summary\n")
                result = execute(step("Package Backstop evidence")["run"], app, {
                    "RUNNER_TEMP": temp, "APP_KEY": "test", "GITHUB_STEP_SUMMARY": str(summary),
                    "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                    "UNEXPECTED_COMMAND_LOG": str(unexpected),
                })
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertFalse(unexpected.exists())

                text = summary.read_text()
                self.assertTrue(text.startswith("Existing summary\n### Backstop: review and approve image changes\n"))
                headings = (
                    "#### 1. Review the failed images",
                    "#### 2. Approve only the intended changes",
                    "#### 3. Commit and verify",
                    "#### Alternative: generate a fresh reference set",
                )
                positions = [text.index(heading) for heading in headings]
                self.assertEqual(positions, sorted(positions))
                for literal in (
                    "`backstop-results-*`", "`backstop_data/html-report/index.html`",
                    "**empty review directory outside your checkout**", "**old baseline**",
                    "**Do not approve capture errors, missing content, or unexplained differences.**",
                    "only that reviewed run", "**filenames, not scenario labels**",
                    "   ```sh\n   npx --no-install backstop approve --config=backstop.config.js --filter='<reviewed-filename-regex>'\n"
                    "   git status --short -- backstop_data/reference/\n   git diff --stat -- backstop_data/reference/\n   ```",
                    "`npm ci`", "The original failed run stays failed", "does not launch a browser",
                    "**Generate Backstop Reference Images**", "`backstop-reference-candidates-*`",
                    "Backstop does not block preview deployment.",
                ):
                    self.assertIn(literal, text)
                self.assertTrue(text.endswith("**Never approve images solely to make a check green.**\n"))

                # Packaging and printing instructions must leave every input intact.
                self.assertEqual({str(path.relative_to(data)): path.read_bytes() for path in data.rglob("*") if path.is_file()}, files)
                review = root / "review"
                review.mkdir()
                subprocess.run(["tar", "-xzf", str(root / "backstop-test.tar.gz"), "-C", str(review)], check=True)
                archived_data = review / "backstop_data"
                self.assertEqual({str(path.relative_to(archived_data)): path.read_bytes() for path in archived_data.rglob("*") if path.is_file()}, files)

    def test_paths_accept_nested_app_without_trailing_slash(self):
        for job_name in ("build", "backstop"):
            job = WORKFLOW["jobs"][job_name]
            self.assertIn("inputs.app_path", job["defaults"]["run"]["working-directory"])
            setup = next(item for item in job["steps"] if "setup-node@" in item.get("uses", ""))
            self.assertEqual(setup["with"]["node-version-file"], "${{ format('{0}/.nvmrc', inputs.app_path) }}")
        uploads = [item["with"]["path"] for item in WORKFLOW["jobs"]["build"]["steps"] if "upload-artifact@" in item.get("uses", "")]
        self.assertEqual(uploads, ["${{ format('{0}/coverage', inputs.app_path) }}", "${{ format('{0}/build', inputs.app_path) }}"])

    def test_deploy_gate_all_results_and_events(self):
        deploy = WORKFLOW["jobs"]["deploy-test"]
        self.assertEqual(deploy["needs"], ["build"])
        self.assertNotIn("needs", WORKFLOW["jobs"]["build"])
        self.assertNotIn("needs", VISUAL)
        self.assertNotIn("backstop", deploy["if"])
        expression = deploy["if"].strip().removeprefix("${{").removesuffix("}}")
        statuses = ("success", "failure", "skipped", "cancelled")
        for event, build, cancelled, repository in itertools.product(
            ("pull_request", "push"), statuses, (False, True), ("NCIOCPL/app", "someone/app")
        ):
            with self.subTest(event=event, build=build, cancelled=cancelled, repo=repository):
                condition = expression.replace("!cancelled()", repr(not cancelled))
                condition = condition.replace("startsWith(github.repository, 'NCIOCPL')", repr(repository.startswith("NCIOCPL")))
                condition = condition.replace("needs.build.result", repr(build))
                condition = condition.replace("github.event_name", repr(event)).replace("&&", " and ").replace("||", " or ")
                actual = eval(" ".join(condition.split()), {"__builtins__": {}}, {})
                expected = not cancelled and repository.startswith("NCIOCPL") and build == "success"
                self.assertEqual(actual, expected)

    def test_official_actions_use_updated_majors(self):
        expected = {
            "actions/checkout": "v7",
            "actions/setup-node": "v7",
            "actions/github-script": "v9",
            "actions/upload-artifact": "v7",
            "actions/download-artifact": "v8",
        }
        seen = set()
        for workflow in (WORKFLOW, GENERATE):
            for job in workflow["jobs"].values():
                for item in job["steps"]:
                    action, _, version = item.get("uses", "").partition("@")
                    if action.startswith("actions/"):
                        self.assertEqual(version, expected[action])
                        seen.add(action)
        self.assertEqual(seen, set(expected))

    def test_detection_in_root_and_nested_apps(self):
        for job, relative, config_kind in itertools.product((VISUAL, REFERENCE), (".", "apps/search", "apps/search/"), ("absent", "file", "directory", "broken-link")):
            with self.subTest(job=job["name"], path=relative, config=config_kind), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                app = root / relative
                app.mkdir(parents=True, exist_ok=True)
                config = app / "backstop.config.js"
                if config_kind == "file":
                    config.write_text("module.exports = {};\n")
                elif config_kind == "directory":
                    config.mkdir()
                elif config_kind == "broken-link":
                    config.symlink_to("not-a-config.js")
                output, summary = root / "output", root / "summary"
                # Detection only needs the checked-out SHA, not a real fixture repo.
                bin_dir = root / "bin"
                bin_dir.mkdir()
                git = bin_dir / "git"
                git.write_text("#!/bin/sh\nprintf 'fixture-commit\\n'\n")
                git.chmod(0o755)
                env = {
                    "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                    "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary),
                    "GITHUB_REPOSITORY": "NCIOCPL/app", "PR_HEAD_SHA": "head",
                    "GITHUB_WORKFLOW_REF": "caller-ref", "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
                }
                result = execute(step("Detect Backstop configuration", job)["run"], app, env)
                if config_kind == "absent":
                    self.assertEqual(result.returncode, 1 if job is REFERENCE else 0, result.stdout)
                    self.assertIn("enabled=false", output.read_text())
                    self.assertFalse((app / "backstop_data").exists())
                    self.assertIn("requires" if job is REFERENCE else "not configured", summary.read_text())
                else:
                    self.assertIn("enabled=true", output.read_text())
                    self.assertEqual(result.returncode == 0, config_kind == "file", result.stdout)
                    self.assertTrue((app / "backstop_data/ci/runner-environment.txt").is_file())


@unittest.skipUnless(APP, "Set BACKSTOP_TEST_APP to an app with installed Node dependencies")
class InstalledCliTests(unittest.TestCase):
    def test_actual_app_metadata_counts(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp)
            source = Path(APP).resolve()
            for name in ("node_modules", "backstop.config.js", "package-lock.json"):
                (app / name).symlink_to(source / name)
            (app / "backstop_data/ci").mkdir(parents=True)
            result = execute(step("Validate capture configuration and record browser environment")["run"], app, {"CAPTURE_COMMIT": "tested-sha"})
            self.assertEqual(result.returncode, 0, result.stdout)
            metadata = json.loads((app / "backstop_data/ci/capture-environment.json").read_text())
            self.assertGreater(metadata["scenarios"], 0)
            self.assertGreater(metadata["screenshots"], 0)
            if source.name == "sitewide-search-app":
                self.assertEqual((metadata["scenarios"], metadata["screenshots"]), (54, 156))

    def test_metadata_resolution_and_invalid_config(self):
        config = {
            "engine": "playwright", "engineOptions": {"browser": "chromium"},
            "scenarios": [{"viewports": [{"width": 320, "height": 800}]}],
            "paths": {"bitmaps_reference": "backstop_data/reference", "bitmaps_test": "backstop_data/regression_tests", "html_report": "backstop_data/html-report", "ci_report": "backstop_data/ci-report"},
        }
        for case in ("valid", "invalid-javascript", "empty", "wrong-engine", "wrong-path"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                app = Path(temp)
                (app / "node_modules").symlink_to(Path(APP).resolve() / "node_modules", target_is_directory=True)
                (app / "backstop_data/ci").mkdir(parents=True)
                (app / "package-lock.json").write_text("{}")
                candidate = json.loads(json.dumps(config))
                if case == "empty":
                    candidate["scenarios"] = []
                elif case == "wrong-engine":
                    candidate["engine"] = "puppeteer"
                elif case == "wrong-path":
                    candidate["paths"]["bitmaps_test"] = "elsewhere"
                contents = "module.exports = " + json.dumps(candidate) + ";"
                (app / "backstop.config.js").write_text("not valid JS!" if case == "invalid-javascript" else contents)
                result = execute(step("Validate capture configuration and record browser environment")["run"], app, {"CAPTURE_COMMIT": "tested-sha"})
                self.assertEqual(result.returncode == 0, case == "valid", result.stdout)
                if case == "valid":
                    metadata = json.loads((app / "backstop_data/ci/capture-environment.json").read_text())
                    self.assertEqual(metadata["scenarios"], 1)
                    self.assertEqual(metadata["screenshots"], 1)
                    self.assertEqual(metadata["checkedOutCommit"], "tested-sha")
                    self.assertTrue(metadata["chromium"])
                    self.assertTrue(Path((app / "backstop_data/ci/playwright-cli.txt").read_text()).is_file())

    def test_real_preview_lifecycle(self):
        # Real start-server-and-test, mock capture: verify error propagation,
        # readiness timeout, safety-test failure, logs, and process shutdown.
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", 3000))
            except OSError as error:
                if error.errno == errno.EADDRINUSE:
                    self.skipTest("Port 3000 is already in use")
                raise
        cli = Path(APP).resolve() / "node_modules/.bin/start-server-and-test"
        for command, case in itertools.product(("test", "reference"), ("success", "capture-failure", "safety-failure", "startup-failure", "readiness-timeout")):
            with self.subTest(command=command, case=case), tempfile.TemporaryDirectory() as temp:
                app = Path(temp)
                bin_dir = app / "node_modules/.bin"
                bin_dir.mkdir(parents=True)
                (app / "backstop_data/ci").mkdir(parents=True)
                (bin_dir / "start-server-and-test").symlink_to(cli)
                server = app / "server.py"
                server.write_text(
                    "import http.server, os\nfrom pathlib import Path\n"
                    "Path('preview.pid').write_text(str(os.getpid()))\n"
                    "class Handler(http.server.BaseHTTPRequestHandler):\n"
                    " def do_GET(self):\n  self.send_response(int(os.environ['MOCK_HTTP_STATUS']))\n  self.end_headers()\n"
                    "http.server.HTTPServer.allow_reuse_address = True\n"
                    "http.server.HTTPServer(('127.0.0.1', 3000), Handler).serve_forever()\n"
                )
                npm = bin_dir / "npm"
                npm.write_text("#!/bin/sh\n" + ("exit 8\n" if case == "startup-failure" else 'exec "$MOCK_PYTHON" -u server.py\n'))
                npm.chmod(0o755)
                capture = bin_dir / "backstop"
                capture.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" > capture-ran\nprintf 'capture output\\n'\nexit " + ("7" if case == "capture-failure" else "0") + "\n")
                capture.chmod(0o755)
                if case == "safety-failure":
                    tests = app / "backstop_data/tests"
                    tests.mkdir()
                    (tests / "safety.test.js").write_text("throw new Error('simulated required-font failure');\n")
                env = dict(VISUAL["env"], WAIT_ON_TIMEOUT="2000", WAIT_ON_INTERVAL="100", MOCK_HTTP_STATUS="503" if case == "readiness-timeout" else "200", MOCK_PYTHON=shutil.which("python3"))
                try:
                    capture_step = step("Start preview, run safety checks and generate references", REFERENCE) if command == "reference" else step("Start preview, run safety checks and compare screenshots")
                    result = execute(capture_step["run"], app, env)
                    self.assertEqual(result.returncode == 0, case == "success", result.stdout)
                    self.assertTrue((app / "backstop_data/ci/backstop.log").is_file())
                    self.assertTrue((app / "backstop_data/ci/preview.log").is_file())
                    self.assertEqual((app / "capture-ran").exists(), case in ("success", "capture-failure"))
                    if (app / "capture-ran").exists():
                        self.assertEqual((app / "capture-ran").read_text().strip(), f"{command} --config=backstop.config.js")
                    if (app / "preview.pid").exists():
                        pid = int((app / "preview.pid").read_text())
                        for _ in range(50):
                            try:
                                os.kill(pid, 0)
                            except ProcessLookupError:
                                break
                            time.sleep(0.1)
                        else:
                            self.fail("Preview process survived managed CLI exit")
                finally:
                    if (app / "preview.pid").exists():
                        try:
                            os.kill(int((app / "preview.pid").read_text()), signal.SIGTERM)
                        except ProcessLookupError:
                            pass

    def test_archive_preserves_report_links_after_capture_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "apps/search"
            data = app / "backstop_data"
            for name in ("reference", "regression_tests/run", "html-report", "ci"):
                (data / name).mkdir(parents=True)
            (data / "reference/expected.png").write_bytes(b"reference")
            (data / "regression_tests/run/actual.png").write_bytes(b"candidate")
            (data / "html-report/index.html").write_text('<img src="../regression_tests/run/actual.png">')
            result = execute(step("Package Backstop evidence")["run"], app, {"RUNNER_TEMP": temp, "APP_KEY": "test", "GITHUB_STEP_SUMMARY": str(Path(temp) / "summary")})
            self.assertEqual(result.returncode, 0, result.stdout)
            review = Path(temp) / "review"
            review.mkdir()
            subprocess.run(["tar", "-xzf", str(Path(temp) / "backstop-test.tar.gz"), "-C", str(review)], check=True)
            self.assertEqual((review / "backstop_data/html-report/../regression_tests/run/actual.png").read_bytes(), b"candidate")
            self.assertEqual((review / "backstop_data/reference/expected.png").read_bytes(), b"reference")


if __name__ == "__main__":
    unittest.main()
