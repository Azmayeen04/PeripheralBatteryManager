from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]


class PackagingContractTests(unittest.TestCase):
    def test_runtime_zip_has_only_three_declared_entries(self):
        source = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        for entry in (
            "Install_PBM.bat",
            "PeripheralBatteryManager.exe",
            "installer/Install_PBM.ps1",
        ):
            self.assertIn("'" + entry + "'", source)
        self.assertIn("Verified the runtime installer ZIP contains exactly 3 installation files.", source)

    def test_installed_folder_has_only_three_declared_files_and_hides_ps_implementation(self):
        source = (ROOT / "installer" / "Install_PBM_Standalone.ps1").read_text(encoding="utf-8")
        for entry in (
            "PeripheralBatteryManager.exe",
            "Uninstall_PBM.bat",
            "Uninstall_PBM.ps1",
        ):
            self.assertIn("'" + entry + "'", source)
        self.assertIn("[IO.FileAttributes]::Hidden", source)
        self.assertIn("$expectedInstalledEntryNames", source)

    def test_readme_distinguishes_source_repository_from_runtime_installer(self):
        source = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("not a prebuilt executable", source)
        self.assertIn("Runtime installer ZIP", source)
        self.assertIn("hidden supporting `Uninstall_PBM.ps1`", source)
        self.assertIn("[MIT License](LICENSE)", source)
        self.assertIn("THIRD_PARTY_NOTICES.md", source)

    def test_uninstaller_batch_is_kept_as_an_embedded_template_only(self):
        self.assertFalse((ROOT / "Uninstall_PBM.bat").exists())
        template = ROOT / "installer" / "templates" / "Uninstall_PBM.bat"
        self.assertTrue(template.is_file())
        builder = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        self.assertIn("installer\\templates\\Uninstall_PBM.bat", builder)
        template_text = template.read_text(encoding="utf-8")
        self.assertNotIn("Uninstall_PBM_Standalone.ps1", template_text)

    def test_linux_ci_uses_minimal_test_only_dependencies(self):
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("build/requirements-test.txt", workflow)
        self.assertNotIn("libhidapi-dev", workflow)
        self.assertIn("python -X faulthandler -m unittest discover -s tests -v", workflow)
        test_requirements = (ROOT / "build" / "requirements-test.txt").read_text(encoding="utf-8")
        self.assertIn("Pillow>=10.0", test_requirements)
        self.assertNotIn("PyInstaller", test_requirements)
        self.assertNotIn("winrt", test_requirements.casefold())


    def test_project_and_third_party_licence_inventory_is_complete(self):
        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)
        self.assertIn("Azmayeen Ahnaf Areen", license_text)
        notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        for required in (
            "PBM-created artwork",
            "hidapi",
            "pystray",
            "Pillow",
            "winrt-runtime",
            "six",
            "LGPL-3.0.txt",
            "GPL-3.0.txt",
            "Windows runtime and native components",
        ):
            self.assertIn(required, notices)
        for filename in (
            "GPL-3.0.txt",
            "LGPL-3.0.txt",
            "HIDAPI-BSD-style.txt",
            "Pillow-MIT-CMU.txt",
            "PyWinRT-MIT.txt",
            "six-MIT.txt",
        ):
            self.assertTrue((ROOT / "licenses" / filename).is_file(), filename)

    def test_build_manifest_writer_records_versions_without_local_paths(self):
        requirements = ROOT / "build" / "requirements-windows.txt"
        writer = ROOT / "build" / "write_build_manifest.py"
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "manifest.json"
            result = subprocess.run(
                [
                    sys.executable,
                    str(writer),
                    "--app-version", "test-version",
                    "--requirements", str(requirements),
                    "--output", str(output),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertIn("Recorded", result.stdout)
            manifest = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(manifest["application_version"], "test-version")
        self.assertTrue(manifest["requirements"]["sha256"])
        self.assertGreater(len(manifest["packages"]), 0)
        serialized = json.dumps(manifest).casefold()
        self.assertNotIn("/home/runner/", serialized)
        self.assertNotIn("c:\\users\\", serialized)
        self.assertNotIn("sys.executable", serialized)

    def test_ci_builds_windows_runtime_only_after_matrix_tests_and_uploads_artifacts(self):
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("  windows-build:", workflow)
        build_job = workflow.split("  windows-build:", 1)[1]
        self.assertIn("needs: tests", build_job)
        self.assertIn("runs-on: windows-latest", build_job)
        self.assertIn("python-version: '3.14.6'", build_job)
        self.assertIn("Build_PBM_Windows.ps1", build_job)
        self.assertIn("actions/upload-artifact@v7", build_job)
        self.assertIn("retention-days: 14", build_job)
        self.assertIn("build-manifest.json", build_job)
        self.assertIn(".zip.sha256", build_job)

    def test_ci_captures_failure_logs_without_masking_test_failure(self):
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("id: regression", workflow)
        self.assertIn("set -o pipefail", workflow)
        self.assertIn("tee \"unittest-${{ matrix.python-version }}.log\"", workflow)
        self.assertIn("actions/upload-artifact@v7", workflow)
        self.assertIn("failure() && steps.regression.outcome == 'failure'", workflow)
        self.assertIn("retention-days: 7", workflow)

    def test_windows_builder_writes_manifest_outside_runtime_zip(self):
        builder = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        self.assertIn("write_build_manifest.py", builder)
        self.assertIn("$BuildManifestPath", builder)
        self.assertIn("Build manifest:", builder)
        self.assertIn("Verified the runtime installer ZIP contains exactly 3 installation files.", builder)

    def test_v0400_releases_one_runtime_settings_category_with_legacy_keys(self):
        dashboard = (ROOT / "peripheral_battery_manager" / "ui" / "dashboard.py").read_text(encoding="utf-8")
        config = (ROOT / "peripheral_battery_manager" / "config.py").read_text(encoding="utf-8")
        self.assertNotIn('("Tray & Dashboard", "Tray & Dashboard"', dashboard)
        self.assertIn('"Appearance": ["theme", "sizing", "accent", "layout"]', dashboard)
        self.assertIn('"Devices": ["devices"]', dashboard)
        self.assertIn('self.app.settings.tray_display_mode = tray_mode', dashboard)
        self.assertIn('self.app.settings.show_offline_devices = show_offline', dashboard)
        self.assertIn('"tray_display_mode": {"individual", "combined"}', config)
        self.assertIn('"show_offline_devices"', config)


if __name__ == "__main__":
    unittest.main()
