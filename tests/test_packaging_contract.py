from __future__ import annotations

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

    def test_source_package_docs_distinguish_build_kit_from_runtime_installer(self):
        source = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Source/Build Kit", source)
        self.assertIn("Runtime installer ZIP", source)
        self.assertIn("hidden supporting `Uninstall_PBM.ps1`", source)
        self.assertIn("optional **QA Test Suite** archive", source)
        self.assertIn("does not include the automated tests", source)

    def test_uninstaller_batch_is_kept_as_an_embedded_template_only(self):
        self.assertFalse((ROOT / "Uninstall_PBM.bat").exists())
        template = ROOT / "installer" / "templates" / "Uninstall_PBM.bat"
        self.assertTrue(template.is_file())
        builder = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        self.assertIn("installer\\templates\\Uninstall_PBM.bat", builder)
        template_text = template.read_text(encoding="utf-8")
        self.assertNotIn("Uninstall_PBM_Standalone.ps1", template_text)

    def test_linux_ci_excludes_all_windows_only_winrt_packages(self):
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn('startswith("winrt-")', workflow)
        self.assertIn("Windows-only PyWinRT runtime/projections", workflow)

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
