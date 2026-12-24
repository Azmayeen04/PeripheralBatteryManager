from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
INSTALLER = ROOT / "installer" / "Install_PBM_Standalone.ps1"


class InstallerRegistrySafetyTests(unittest.TestCase):
    def test_installer_uses_non_destructive_registry_key_creation(self):
        source = INSTALLER.read_text(encoding="utf-8")
        self.assertIn("function Ensure-PbmRegistryKey", source)
        self.assertIn("[Microsoft.Win32.Registry]::CurrentUser.CreateSubKey($subKey)", source)
        self.assertIn("Ensure-PbmRegistryKey $RunKeyPath", source)
        self.assertNotIn("New-Item -Path $RunKeyPath -Force", source)

    def test_rollback_uses_the_same_safe_run_key_creation(self):
        source = INSTALLER.read_text(encoding="utf-8")
        self.assertGreaterEqual(source.count("Ensure-PbmRegistryKey $RunKeyPath"), 2)
        self.assertIn("Set-ItemProperty -LiteralPath $RunKeyPath -Name $RunValueName", source)

    def test_no_run_key_clear_or_delete_operation_exists(self):
        source = INSTALLER.read_text(encoding="utf-8")
        self.assertNotIn("Remove-Item -LiteralPath $RunKeyPath", source)
        self.assertNotIn("Clear-Item -LiteralPath $RunKeyPath", source)
        self.assertNotIn("Remove-ItemProperty -LiteralPath $RunKeyPath -Name *", source)


if __name__ == "__main__":
    unittest.main()
