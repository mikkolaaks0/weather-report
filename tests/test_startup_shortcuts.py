import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class StartupOwnershipTests(unittest.TestCase):
    def test_frozen_app_only_owns_its_exact_executable_without_extra_arguments(self):
        with patch.object(main, "IS_FROZEN", True), patch.object(main, "APP_EXECUTABLE_PATH", Path(r"C:\Apps\WeatherReport\WeatherReport.exe")):
            for target, arguments, expected in (
                (r"c:\apps\weatherreport\WEATHERREPORT.EXE", "", True),
                (r"C:\Old\WeatherReport\WeatherReport.exe", "", False),
                (r"C:\Apps\WeatherReport\WeatherReport.exe", "--custom", False),
                ("", "", False),
            ):
                with self.subTest(target=target, arguments=arguments):
                    self.assertEqual(main._shortcut_belongs_to_current_installation({"Target": target, "Arguments": arguments}), expected)

    def test_source_repair_recognizes_its_legacy_and_stable_launchers(self):
        project = Path(r"C:\Weather Project")
        with patch.object(main, "IS_FROZEN", False), patch.object(main, "PROJECT_DIR", project):
            for launcher, script in (("pythonw.exe", "main.py"), ("wscript.exe", "start_weather_app.vbs")):
                for quoted in (False, True):
                    path = str(project / script)
                    arguments = f'"{path}"' if quoted else path
                    shortcut = {"Target": rf"C:\Old Python\{launcher}", "Arguments": arguments}
                    self.assertTrue(main._shortcut_belongs_to_current_installation(shortcut))
            self.assertTrue(main._shortcut_belongs_to_current_installation({"Target": str(project / "start_weather_app.vbs"), "Arguments": ""}))
            for target, arguments in (
                (r"C:\Python\pythonw.exe", r'"C:\Other Project\main.py"'),
                (r"C:\Windows\wscript.exe", r'"C:\Weather Project Extra\start_weather_app.vbs"'),
                (r"C:\Python\pythonw.exe", f'"{project / "main.py"}" --custom'),
                (r"C:\Other\unknown.exe", f'"{project / "main.py"}"'),
            ):
                with self.subTest(target=target, arguments=arguments):
                    self.assertFalse(main._shortcut_belongs_to_current_installation({"Target": target, "Arguments": arguments}))

    def test_automatic_repair_leaves_other_installations_and_mixed_links_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("weather-report.lnk", "Weather Report.lnk")]
            for path in paths:
                path.touch()
            for ownership in ((False, False), (True, False), (False, True), (True, True)):
                with (
                    self.subTest(ownership=ownership),
                    patch.object(main, "get_startup_shortcut_paths", return_value=paths),
                    patch.object(main, "_read_windows_shortcut", return_value={}),
                    patch.object(main, "_shortcut_belongs_to_current_installation", side_effect=ownership),
                    patch.object(main, "set_startup_enabled") as enable,
                ):
                    self.assertEqual(main.repair_startup_shortcut(), any(ownership))
                if all(ownership):
                    enable.assert_called_once_with(True)
                else:
                    enable.assert_not_called()

    def test_manual_changes_preserve_other_installations_and_custom_links(self):
        with tempfile.TemporaryDirectory() as directory:
            primary, legacy = (Path(directory) / name for name in ("weather-report.lnk", "Weather Report.lnk"))
            target = Path(directory) / "WeatherReport.exe"
            for primary_owner, legacy_owner in (("other", "own"), ("own", "custom"), ("other", "custom")):
                contents = {
                    "own": {"Target": str(target), "Arguments": ""},
                    "other": {"Target": "another.exe", "Arguments": ""},
                    "custom": {"Target": str(target), "Arguments": "/custom"},
                }
                shortcuts = {primary: contents[primary_owner], legacy: contents[legacy_owner]}
                primary.write_bytes(b"primary")
                legacy.write_bytes(b"legacy")
                with (
                    self.subTest(primary=primary_owner, legacy=legacy_owner),
                    patch.object(main, "IS_FROZEN", True),
                    patch.object(main, "APP_EXECUTABLE_PATH", target),
                    patch.object(main, "get_startup_shortcut_paths", return_value=[primary, legacy]),
                    patch.object(main, "_read_windows_shortcut", side_effect=shortcuts.__getitem__),
                    patch.object(main, "create_windows_shortcut") as create,
                ):
                    self.assertEqual(main.is_startup_enabled(), "own" in (primary_owner, legacy_owner))
                    with self.assertRaises(OSError):
                        main.set_startup_enabled(True)
                    create.assert_not_called()
                    main.set_startup_enabled(False)
                    self.assertEqual(primary.exists(), primary_owner != "own")
                    self.assertEqual(legacy.exists(), legacy_owner != "own")

    def test_unreadable_legacy_link_is_left_intact_before_any_manual_change(self):
        with tempfile.TemporaryDirectory() as directory:
            primary, legacy = (Path(directory) / name for name in ("weather-report.lnk", "Weather Report.lnk"))
            primary.touch()
            legacy.touch()
            for enabled in (False, True):
                with (
                    self.subTest(enabled=enabled),
                    patch.object(main, "get_startup_shortcut_paths", return_value=[primary, legacy]),
                    patch.object(main, "_read_windows_shortcut", side_effect=[{}, OSError("unreadable")]),
                    patch.object(main, "_shortcut_belongs_to_current_installation", return_value=True),
                    patch.object(main, "create_windows_shortcut") as create,
                    self.assertRaises(OSError),
                ):
                    main.set_startup_enabled(enabled)
                create.assert_not_called()
                self.assertTrue(primary.exists())
                self.assertTrue(legacy.exists())

    @unittest.skipUnless(os.name == "nt", "Windows shortcut integration")
    def test_own_startup_link_can_still_be_enabled_and_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            primary = Path(directory) / main.STARTUP_SHORTCUT_NAME
            target = str(main.APP_EXECUTABLE_PATH)
            with (
                patch.object(main, "IS_FROZEN", True),
                patch.object(main, "get_startup_shortcut_paths", return_value=[primary]),
                patch.object(main, "_resolve_shortcut_target", return_value=(target, "", directory, target)),
            ):
                main.set_startup_enabled(True)
                self.assertTrue(main.is_startup_enabled())
                main.set_startup_enabled(False)
                self.assertFalse(primary.exists())
                self.assertFalse(main.is_startup_enabled())

    def test_disabled_or_unreadable_links_are_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "weather-report.lnk"
            with (
                patch.object(main, "get_startup_shortcut_paths", return_value=[path]),
                patch.object(main, "_read_windows_shortcut", side_effect=OSError("unreadable")) as read,
                patch.object(main, "set_startup_enabled") as enable,
            ):
                main.repair_startup_shortcut()
                read.assert_not_called()
                path.touch()
                with self.assertRaises(OSError):
                    main.repair_startup_shortcut()
                enable.assert_not_called()

    def test_correct_link_is_not_rewritten_but_stale_fields_are_repaired(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / main.STARTUP_SHORTCUT_NAME
            path.touch()
            target = str(Path(directory) / "WeatherReport.exe")
            correct = {"Target": target, "Arguments": "", "WorkingDirectory": directory, "IconLocation": target + ",0"}
            for changed in (None, "Target", "Arguments", "WorkingDirectory", "IconLocation"):
                shortcut = dict(correct)
                if changed:
                    shortcut[changed] += "stale"
                with (
                    self.subTest(changed=changed),
                    patch.object(main, "get_startup_shortcut_paths", return_value=[path]),
                    patch.object(main, "get_startup_shortcut_path", return_value=path),
                    patch.object(main, "_read_windows_shortcut", return_value=shortcut),
                    patch.object(main, "_shortcut_belongs_to_current_installation", return_value=True),
                    patch.object(main, "_resolve_shortcut_target", return_value=(target, "", directory, target)),
                    patch.object(main, "set_startup_enabled") as enable,
                ):
                    main.repair_startup_shortcut()
                self.assertEqual(enable.call_count, int(changed is not None))

    def test_legacy_link_still_migrates_even_when_its_target_is_current(self):
        with tempfile.TemporaryDirectory() as directory:
            primary = Path(directory) / main.STARTUP_SHORTCUT_NAME
            legacy = Path(directory) / main.LEGACY_STARTUP_SHORTCUT_NAMES[0]
            legacy.touch()
            with (
                patch.object(main, "get_startup_shortcut_paths", return_value=[primary, legacy]),
                patch.object(main, "get_startup_shortcut_path", return_value=primary),
                patch.object(main, "_read_windows_shortcut", return_value={}),
                patch.object(main, "_shortcut_belongs_to_current_installation", return_value=True),
                patch.object(main, "set_startup_enabled") as enable,
            ):
                main.repair_startup_shortcut()
            enable.assert_called_once_with(True)

    def test_shortcut_reader_rejects_malformed_output(self):
        for output in ("", "null", "[]", '{"Target": 5, "Arguments": ""}', '{"Target": "x"}'):
            with self.subTest(output=output), patch.object(main, "_run_shortcut_script", return_value=output):
                with self.assertRaises(OSError):
                    main._read_windows_shortcut(Path("test.lnk"))

    def test_shortcut_process_timeout_is_a_recoverable_error(self):
        with patch.object(main.shutil, "which", return_value="powershell"), patch.object(main.subprocess, "run", side_effect=subprocess.TimeoutExpired("powershell", 20)):
            with self.assertRaisesRegex(OSError, "aikakatkaistiin"):
                main._run_shortcut_script("")

    def test_shortcut_worker_uses_edition_default_modules_without_changing_parent(self):
        inherited = {"PSModulePath": "foreign PowerShell modules", "WEATHER_TEST_MARKER": "preserved"}
        result = subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
        with (
            patch.dict(os.environ, inherited),
            patch.object(main.shutil, "which", return_value="powershell"),
            patch.object(main.subprocess, "run", return_value=result) as run,
        ):
            self.assertEqual(main._run_shortcut_script("test"), "ok")
            child_env = run.call_args.kwargs["env"]
            self.assertFalse(any(key.upper() == "PSMODULEPATH" for key in child_env))
            self.assertEqual(child_env["WEATHER_TEST_MARKER"], "preserved")
            self.assertEqual(os.environ["PSModulePath"], inherited["PSModulePath"])

    @unittest.skipUnless(os.name == "nt" and shutil.which("pwsh"), "Both PowerShell editions required")
    def test_windows_powershell_commands_work_when_launched_from_powershell_seven(self):
        modules = str(Path(shutil.which("pwsh")).parent / "Modules")
        with patch.dict(os.environ, {"PSModulePath": modules}):
            output = main._run_shortcut_script("$ErrorActionPreference = 'Stop'; (Get-Command Get-FileHash).Name")
        self.assertEqual(output.strip(), "Get-FileHash")

    @unittest.skipUnless(os.name == "nt", "Windows shortcut integration")
    def test_real_shortcut_reader_preserves_unicode_and_apostrophes(self):
        with tempfile.TemporaryDirectory(prefix="Weather-\u00e4-test-") as directory:
            path = Path(directory) / "Weather Report\u2019s 'test'.lnk"
            target = str(main.APP_EXECUTABLE_PATH)
            arguments = '"S\u00e4\u00e4 test\u2019s \'notes\'.py"'
            with patch.object(main, "_resolve_shortcut_target", return_value=(target, arguments, directory, target)):
                main.create_windows_shortcut(path)
            self.assertEqual(main._read_windows_shortcut(path), {
                "Target": target, "Arguments": arguments,
                "WorkingDirectory": directory, "IconLocation": target + ",0",
            })
