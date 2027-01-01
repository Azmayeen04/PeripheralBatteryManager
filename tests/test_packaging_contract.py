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

    def test_github_first_source_repo_has_no_ambiguous_root_installer_launcher(self):
        self.assertFalse((ROOT / "Install_PBM.bat").exists())
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        self.assertIn("build\\Build_PBM_Windows.ps1", readme)
        self.assertIn("build\\Build_PBM_Windows.ps1", contributing)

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


    def test_windows_builder_verifies_embedded_executable_version(self):
        builder = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        version_info = (ROOT / "build" / "make_version_info.py").read_text(encoding="utf-8")
        self.assertIn("[System.Diagnostics.FileVersionInfo]::GetVersionInfo($BuiltExe)", builder)
        self.assertIn("$EmbeddedVersion.FileVersion -ne $AppVersion", builder)
        self.assertIn("$EmbeddedVersion.ProductVersion -ne $AppVersion", builder)
        self.assertIn("from peripheral_battery_manager import __version__", version_info)
        self.assertIn("StringStruct('FileVersion', '{__version__}')", version_info)
        self.assertIn("StringStruct('ProductVersion', '{__version__}')", version_info)

    def test_windows_build_dependencies_are_exactly_pinned(self):
        requirements = (ROOT / "build" / "requirements-windows.txt").read_text(encoding="utf-8")
        expected = {
            "altgraph==0.17.5",
            "hidapi==0.16.0",
            "packaging==26.4",
            "pefile==2024.8.26",
            "Pillow==13.0.0",
            "pip==26.1.2",
            "pyinstaller==6.22.3",
            "pyinstaller-hooks-contrib==2026.11",
            "pystray==0.19.5",
            "pywin32-ctypes==0.2.3",
            "setuptools==84.2.1",
            "six==1.17.0",
            "typing_extensions==4.16.0",
            "winrt-runtime==4.2.1",
            "winrt-Windows.Foundation==4!10.0.28000.2957",
            "winrt-Windows.Foundation.Collections==4!10.0.28000.2957",
            "winrt-Windows.Storage.Streams==4!10.0.28000.2957",
            "winrt-Windows.Media.Control==4!10.0.28000.2957",
        }
        actual = {line.strip() for line in requirements.splitlines() if line.strip() and not line.lstrip().startswith("#")}
        self.assertEqual(actual, expected)
        self.assertTrue(all("==" in line for line in actual))

    def test_version_tags_create_a_validated_draft_release_only(self):
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("tags: ['v*']", workflow)
        self.assertIn("  draft-release:", workflow)
        release_job = workflow.split("  draft-release:", 1)[1]
        self.assertIn("needs: windows-build", release_job)
        self.assertIn("if: startsWith(github.ref, 'refs/tags/v')", release_job)
        self.assertIn("contents: write", release_job)
        self.assertIn("actions/download-artifact@v8", release_job)
        self.assertIn("sha256sum --check", release_job)
        self.assertIn("--draft", release_job)
        self.assertIn("--verify-tag", release_job)
        self.assertIn("refs/tags/v", workflow)
        self.assertIn("git merge-base --is-ancestor HEAD origin/main", workflow)
        self.assertIn("Release tags must point to a commit already present on main.", workflow)

    def test_readme_documents_draft_release_review_gate(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("draft GitHub Release", readme)
        self.assertIn("never publishes a public release automatically", readme)
        contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        self.assertIn("Review the draft and its assets before publishing it manually", contributing)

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
