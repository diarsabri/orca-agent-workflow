"""Exercise native verification discovery and outcome handling without Xcode."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, os.environ.get("ORCA_AGENT_WORKFLOW_RUNTIME") or str(ROOT / "src"))
from orca_agent_workflow import native

DESTINATION = "platform=iOS Simulator,id=01234567-89AB-CDEF-0123-456789ABCDEF"
SUCCESS = {
    "totalTestCount": 2, "passedTests": 1, "failedTests": 0, "skippedTests": 1,
    "devicesAndConfigurations": [{"device": {"modelName": "Fixture iPhone"}}],
}


class NativeCheckTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.root = self.base / "checkout"
        self.project = self.root / "App.xcodeproj"
        self.project.mkdir(parents=True)
        self.results = self.base / "results"
        self.results.mkdir()
        self.args = argparse.Namespace(
            container="App.xcodeproj", scheme="App", destination=DESTINATION, requires=[], timeout=42,
        )

    def test_preview_lists_native_metadata_without_running_commands(self):
        schemes = self.project / "xcshareddata/xcschemes"
        schemes.mkdir(parents=True)
        (schemes / "App.xcscheme").write_text(
            '<Scheme><TestAction><Testables><TestableReference>'
            '<BuildableReference BlueprintName="AppTests" />'
            '</TestableReference></Testables><TestPlans>'
            '<TestPlanReference reference="container:AppTests.xctestplan" />'
            '</TestPlans></TestAction></Scheme>', encoding="utf-8",
        )
        (schemes / "Invalid.xcscheme").write_text("<invalid", encoding="utf-8")
        lock = self.project / "project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
        lock.parent.mkdir(parents=True)
        lock.touch()
        with patch.object(native.subprocess, "run") as run:
            report = native.preview(self.root)
            self.assertIsNone(native.preview(self.base))
            run.assert_not_called()
        self.assertEqual(report["containers"], ["App.xcodeproj"])
        self.assertEqual(report["shared_schemes"][0], {
            "container": "App.xcodeproj", "scheme": "App", "test_targets": ["AppTests"],
            "test_plans": ["container:AppTests.xctestplan"],
        })
        self.assertIn("problem", report["shared_schemes"][1])
        self.assertEqual(report["dependency_locks"], [lock.relative_to(self.root).as_posix()])

    def test_destination_requires_a_simulator_id(self):
        self.assertTrue(native.simulator_destination(DESTINATION))
        for value in ("platform=iOS,id=01234567-89AB-CDEF-0123-456789ABCDEF",
                      "platform=iOS Simulator,name=Fixture", "platform=iOS Simulator,id=invalid"):
            with self.subTest(value=value):
                self.assertFalse(native.simulator_destination(value))

    def test_invalid_paths_and_dirty_checkout_stop_before_xcode(self):
        scenarios = (
            ("../App.xcodeproj", [], b"", "traversal"),
            ("Absent.xcodeproj", [], b"", "existing .xcodeproj"),
            ("App.xcodeproj", ["../Vendor"], b"", "traversal"),
            ("App.xcodeproj", ["Vendor/Missing.xcframework"], b"", "Missing required"),
            ("App.xcodeproj", [], b" M App.swift\n", "clean, committed"),
        )
        for container, requires, status, error in scenarios:
            with (
                self.subTest(error=error),
                patch.object(native.sys, "platform", "darwin"),
                patch.object(native.task_scope, "git_bytes", side_effect=[b"fixture-revision", status]),
                patch.object(native, "checked_output") as xcode,
            ):
                self.args.container, self.args.requires = container, requires
                with self.assertRaisesRegex(ValueError, error):
                    native.run(self.root, self.args, {})
                xcode.assert_not_called()

    def test_result_counts_and_build_failures(self):
        scenarios = (
            ("pass", SUCCESS, 0, None),
            ("no bundle", None, 70, "no result bundle"),
            ("zero tests", dict(SUCCESS, totalTestCount=0, passedTests=0), 0, "zero tests"),
            ("invalid counts", dict(SUCCESS, passedTests="1"), 0, "valid test counts"),
            ("failure", dict(SUCCESS, passedTests=0, failedTests=1), 0, "test or build failures"),
            ("nonzero exit", SUCCESS, 65, "test or build failures"),
        )
        for case, summary, exit_code, error in scenarios:
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=self.results) as directory:
                output = Path(directory)
                if summary is not None:
                    (output / "Tests.xcresult").mkdir()
                with (
                    patch.object(native.sys, "platform", "darwin"),
                    patch.object(native.task_scope, "git_bytes", side_effect=[b"fixture-revision", b""] * 2),
                    patch.object(native.tempfile, "mkdtemp", return_value=str(output)),
                    patch.object(native, "checked_output", side_effect=["Xcode fixture", json.dumps(summary)]),
                    patch.object(native.subprocess, "run", return_value=subprocess.CompletedProcess([], exit_code)) as run,
                ):
                    report = {}
                    if error:
                        with self.assertRaisesRegex(ValueError, error):
                            native.run(self.root, self.args, report)
                    else:
                        native.run(self.root, self.args, report)
                        self.assertEqual(report["passedTests"], 1)
                        self.assertEqual(report["skippedTests"], 1)
                        self.assertEqual(report["devices"], [{"modelName": "Fixture iPhone"}])
                    command = run.call_args.args[0]
                    self.assertEqual(command, [
                        "/usr/bin/xcodebuild", "-project", str(self.project), "-scheme", "App",
                        "-destination", DESTINATION, "-derivedDataPath", str(output / "DerivedData"),
                        "-resultBundlePath", str(output / "Tests.xcresult"),
                        "-disableAutomaticPackageResolution", "-parallel-testing-enabled", "NO",
                        "CODE_SIGN_IDENTITY=-", "test",
                    ])
                    self.assertEqual(report["revision"], "fixture-revision")

    def test_destination_supports_macos_and_qualifiers_while_rejecting_injection(self):
        valid = (
            "platform=macOS",
            "platform=macOS,arch=arm64",
            "platform=macOS,arch=x86_64",
            "platform=macOS,OS=15.2",
            "platform=macOS,arch=arm64,OS=15.2.1",
            DESTINATION + ",OS=18.2",
            DESTINATION + ",arch=arm64,OS=18.2.1",
        )
        for value in valid:
            with self.subTest(valid=value):
                self.assertTrue(native.simulator_destination(value))
        invalid = (
            "",
            "platform=macOS;rm -rf /",
            "platform=macOS,arch=arm64$(whoami)",
            "platform=macOS,OS=15.2;id",
            "platform=macOS,arch=ppc64",
            "platform=macOS,name=My Mac",
            "platform=macOS,arch=arm64,arch=x86_64",
            "platform=macOS,",
            "platform=iOS Simulator,id=01234567-89AB-CDEF-0123-456789ABCDEF,name=Injected",
        )
        for value in invalid:
            with self.subTest(invalid=value):
                self.assertFalse(native.simulator_destination(value))

    def test_derived_data_is_cleaned_up_on_success_and_failure_keeping_log_and_bundle(self):
        for outcome in ("pass", "timeout"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory(dir=self.results) as directory:
                output = Path(directory)
                derived = output / "DerivedData"

                def fake_xcodebuild(command, cwd, stdout, stderr, timeout):
                    (derived / "Build/Intermediates").mkdir(parents=True)
                    (derived / "Build/Intermediates/app.o").write_bytes(b"obj")
                    stdout.write("xcodebuild output\n")
                    if outcome == "timeout":
                        raise subprocess.TimeoutExpired(command, timeout)
                    (output / "Tests.xcresult").mkdir()
                    return subprocess.CompletedProcess(command, 0)

                report = {}
                with (
                    patch.object(native.sys, "platform", "darwin"),
                    patch.object(native.task_scope, "git_bytes", side_effect=[b"rev1", b""] * 2),
                    patch.object(native.tempfile, "mkdtemp", return_value=str(output)),
                    patch.object(native, "checked_output", side_effect=["Xcode fixture", json.dumps(SUCCESS)]),
                    patch.object(native.subprocess, "run", side_effect=fake_xcodebuild),
                ):
                    if outcome == "timeout":
                        with self.assertRaises(subprocess.TimeoutExpired):
                            native.run(self.root, self.args, report)
                    else:
                        native.run(self.root, self.args, report)
                        self.assertTrue((output / "Tests.xcresult").is_dir())
                self.assertFalse(derived.exists())
                self.assertTrue((output / "xcodebuild.log").is_file())

    def test_requires_allows_data_and_framework_artifacts_and_blocks_escapes(self):
        data_artifact = self.root / "data/models/classifier.mlmodelc"
        data_artifact.parent.mkdir(parents=True)
        data_artifact.write_bytes(b"weights")
        framework = self.root / "Vendor/MyKit.xcframework"
        framework.mkdir(parents=True)
        self.args.requires = ["data/models/classifier.mlmodelc", "Vendor/MyKit.xcframework"]
        self.args.destination = "platform=macOS,arch=arm64"
        with tempfile.TemporaryDirectory(dir=self.results) as directory:
            output = Path(directory)
            (output / "Tests.xcresult").mkdir()
            with (
                patch.object(native.sys, "platform", "darwin"),
                patch.object(native.task_scope, "git_bytes", side_effect=[b"rev1", b""] * 2),
                patch.object(native.tempfile, "mkdtemp", return_value=str(output)),
                patch.object(native, "checked_output", side_effect=["Xcode fixture", json.dumps(SUCCESS)]),
                patch.object(native.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
            ):
                report = {}
                native.run(self.root, self.args, report)
                self.assertEqual(report["passedTests"], 1)
                self.assertIn("platform=macOS,arch=arm64", run.call_args.args[0])
        # Absolute paths and symlink escapes are still rejected before xcodebuild.
        for bad in ("/etc/hosts", "Vendor/../outside", "a\\b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                native.checkout_path(self.root, bad)
        if os.name != "nt":
            outside = self.base / "outside-artifact"
            outside.write_text("secret", encoding="utf-8")
            link = self.root / "Vendor/escape.bin"
            link.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "traversal"):
                native.checkout_path(self.root, "Vendor/escape.bin")

    def test_checked_output_returns_stripped_stdout_and_raises_useful_errors(self):
        ok = subprocess.CompletedProcess(["/usr/bin/xcodebuild", "-version"], 0, "  Xcode 16.2\n", "")
        with patch.object(native.subprocess, "run", return_value=ok) as run:
            self.assertEqual(
                native.checked_output(["/usr/bin/xcodebuild", "-version"], self.root),
                "Xcode 16.2",
            )
        self.assertEqual(run.call_args.kwargs["cwd"], self.root)
        self.assertEqual(run.call_args.kwargs["timeout"], 60)

        for stderr, stdout, expected in (
            ("xcrun error details\n", "ignored stdout\n", "xcrun error details"),
            ("   ", "stdout fallback message\n", "stdout fallback message"),
            ("", "", "/usr/bin/xcrun failed"),
        ):
            failed = subprocess.CompletedProcess(["/usr/bin/xcrun"], 1, stdout, stderr)
            with (
                self.subTest(expected=expected),
                patch.object(native.subprocess, "run", return_value=failed),
            ):
                with self.assertRaisesRegex(ValueError, expected):
                    native.checked_output(["/usr/bin/xcrun"], self.root)

    def test_main_succeeds_with_mocked_xcodebuild_and_xcrun_and_cleans_derived_data(self):
        artifact = self.root / "Vendor/MyKit.xcframework"
        artifact.mkdir(parents=True)
        with tempfile.TemporaryDirectory(dir=self.results) as directory:
            output = Path(directory)
            derived = output / "DerivedData"

            def fake_subprocess(command, **kwargs):
                if command == ["/usr/bin/xcodebuild", "-version"]:
                    return subprocess.CompletedProcess(command, 0, "Xcode 16.2\nBuild 16C5032a\n", "")
                if command[0] == "/usr/bin/xcodebuild" and "test" in command:
                    (derived / "Build/Intermediates").mkdir(parents=True)
                    (derived / "Build/Intermediates/unit.o").write_bytes(b"obj")
                    (output / "Tests.xcresult").mkdir()
                    kwargs["stdout"].write("Test Suite 'AppTests' passed.\n")
                    return subprocess.CompletedProcess(command, 0)
                if command[:2] == ["/usr/bin/xcrun", "xcresulttool"]:
                    return subprocess.CompletedProcess(command, 0, json.dumps(SUCCESS), "")
                raise AssertionError(f"Unexpected command: {command}")

            argv = [
                "native-check",
                "--container",
                "App.xcodeproj",
                "--scheme",
                "App",
                "--destination",
                DESTINATION,
                "--requires",
                "Vendor/MyKit.xcframework",
                "--timeout",
                "120",
            ]
            stdout = io.StringIO()
            with (
                patch.object(sys, "argv", argv),
                patch.object(native.sys, "platform", "darwin"),
                patch.object(native.task_scope, "project_root", return_value=self.root),
                patch.object(native.task_scope, "git_bytes", side_effect=[b"rev-ok", b""] * 2),
                patch.object(native.tempfile, "mkdtemp", return_value=str(output)),
                patch.object(native.subprocess, "run", side_effect=fake_subprocess),
                contextlib.redirect_stdout(stdout),
            ):
                code = native.main()

            self.assertEqual(code, 0)
            report = json.loads(stdout.getvalue())
            self.assertTrue(report["passed"])
            self.assertEqual(report["revision"], "rev-ok")
            self.assertEqual(report["xcode"], "Xcode 16.2\nBuild 16C5032a")
            self.assertEqual(report["xcode_exit"], 0)
            self.assertEqual(report["passedTests"], 1)
            self.assertEqual(report["failedTests"], 0)
            self.assertEqual(report["totalTestCount"], 2)
            self.assertFalse(derived.exists())
            self.assertTrue((output / "xcodebuild.log").is_file())
            self.assertTrue((output / "Tests.xcresult").is_dir())

    def test_main_failures_zero_tests_build_failure_missing_requires_and_dirty_run(self):
        base_argv = [
            "native-check",
            "--container",
            "App.xcodeproj",
            "--scheme",
            "App",
            "--destination",
            DESTINATION,
        ]

        # 1. Missing --requires artifact fails before calling xcodebuild/xcrun.
        stdout = io.StringIO()
        with (
            patch.object(sys, "argv", [*base_argv, "--requires", "Vendor/Missing.xcframework"]),
            patch.object(native.sys, "platform", "darwin"),
            patch.object(native.task_scope, "project_root", return_value=self.root),
            patch.object(native.task_scope, "git_bytes", side_effect=[b"rev1", b""]),
            patch.object(native.subprocess, "run") as run,
            contextlib.redirect_stdout(stdout),
        ):
            code = native.main()
        self.assertEqual(code, 1)
        run.assert_not_called()
        report = json.loads(stdout.getvalue())
        self.assertFalse(report["passed"])
        self.assertIn("Missing required local build artifacts: Vendor/Missing.xcframework", report["problem"])

        # 2. Zero executed tests -> exit 1 and DerivedData cleaned up.
        with tempfile.TemporaryDirectory(dir=self.results) as directory:
            output = Path(directory)
            derived = output / "DerivedData"
            zero_summary = dict(SUCCESS, totalTestCount=0, passedTests=0, failedTests=0, skippedTests=0)

            def fake_zero(command, **kwargs):
                if command == ["/usr/bin/xcodebuild", "-version"]:
                    return subprocess.CompletedProcess(command, 0, "Xcode 16.2", "")
                if command[0] == "/usr/bin/xcodebuild":
                    (derived / "Build").mkdir(parents=True)
                    (output / "Tests.xcresult").mkdir()
                    return subprocess.CompletedProcess(command, 0)
                return subprocess.CompletedProcess(command, 0, json.dumps(zero_summary), "")

            stdout = io.StringIO()
            with (
                patch.object(sys, "argv", base_argv),
                patch.object(native.sys, "platform", "darwin"),
                patch.object(native.task_scope, "project_root", return_value=self.root),
                patch.object(native.task_scope, "git_bytes", side_effect=[b"rev1", b""] * 2),
                patch.object(native.tempfile, "mkdtemp", return_value=str(output)),
                patch.object(native.subprocess, "run", side_effect=fake_zero),
                contextlib.redirect_stdout(stdout),
            ):
                code = native.main()
            self.assertEqual(code, 1)
            report = json.loads(stdout.getvalue())
            self.assertFalse(report["passed"])
            self.assertIn("zero tests", report["problem"])
            self.assertFalse(derived.exists())

        # 3. Build failure (xcodebuild exit 65 with no result bundle) -> exit 1 & DerivedData cleaned.
        with tempfile.TemporaryDirectory(dir=self.results) as directory:
            output = Path(directory)
            derived = output / "DerivedData"

            def fake_build_fail(command, **kwargs):
                if command == ["/usr/bin/xcodebuild", "-version"]:
                    return subprocess.CompletedProcess(command, 0, "Xcode 16.2", "")
                (derived / "Build").mkdir(parents=True)
                kwargs["stdout"].write("error: compile failed\n")
                return subprocess.CompletedProcess(command, 65)

            stdout = io.StringIO()
            with (
                patch.object(sys, "argv", base_argv),
                patch.object(native.sys, "platform", "darwin"),
                patch.object(native.task_scope, "project_root", return_value=self.root),
                patch.object(native.task_scope, "git_bytes", side_effect=[b"rev1", b""]),
                patch.object(native.tempfile, "mkdtemp", return_value=str(output)),
                patch.object(native.subprocess, "run", side_effect=fake_build_fail),
                contextlib.redirect_stdout(stdout),
            ):
                code = native.main()
            self.assertEqual(code, 1)
            report = json.loads(stdout.getvalue())
            self.assertFalse(report["passed"])
            self.assertEqual(report["xcode_exit"], 65)
            self.assertIn("no result bundle", report["problem"])
            self.assertFalse(derived.exists())

        # 4. Checkout modified during the host run -> exit 1.
        with tempfile.TemporaryDirectory(dir=self.results) as directory:
            output = Path(directory)

            def fake_ok(command, **kwargs):
                if command == ["/usr/bin/xcodebuild", "-version"]:
                    return subprocess.CompletedProcess(command, 0, "Xcode 16.2", "")
                if command[0] == "/usr/bin/xcodebuild":
                    (output / "Tests.xcresult").mkdir()
                    return subprocess.CompletedProcess(command, 0)
                return subprocess.CompletedProcess(command, 0, json.dumps(SUCCESS), "")

            stdout = io.StringIO()
            with (
                patch.object(sys, "argv", base_argv),
                patch.object(native.sys, "platform", "darwin"),
                patch.object(native.task_scope, "project_root", return_value=self.root),
                patch.object(
                    native.task_scope, "git_bytes", side_effect=[b"rev1", b"", b"rev1", b" M App.swift\n"]
                ),
                patch.object(native.tempfile, "mkdtemp", return_value=str(output)),
                patch.object(native.subprocess, "run", side_effect=fake_ok),
                contextlib.redirect_stdout(stdout),
            ):
                code = native.main()
            self.assertEqual(code, 1)
            report = json.loads(stdout.getvalue())
            self.assertFalse(report["passed"])
            self.assertIn("checkout changed", report["problem"])

    def test_main_rejects_invalid_destination_and_non_positive_timeout(self):
        for extra in (
            ["--destination", "platform=iOS Simulator,name=iPhone 16"],
            ["--destination", DESTINATION, "--timeout", "0"],
            ["--destination", DESTINATION, "--timeout", "-10"],
        ):
            argv = ["native-check", "--container", "App.xcodeproj", "--scheme", "App", *extra]
            stderr = io.StringIO()
            with (
                self.subTest(extra=extra),
                patch.object(sys, "argv", argv),
                contextlib.redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    native.main()
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("positive timeout", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
