"""Exercise native verification discovery and outcome handling without Xcode."""

import argparse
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
