"""ModAVD 的实例匹配、脚本端口和启停范围。"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from module.device.env import IS_WINDOWS

if IS_WINDOWS:
    from module.device.platform.emulator_windows import EmulatorManager, modavd_manager
    from module.device.platform.platform_windows import PlatformWindows


@unittest.skipUnless(IS_WINDOWS, 'Windows 模拟器平台')
class ModavdManagerTests(unittest.TestCase):
    def setUp(self):
        # 自定义端口，且实例编号不连续，不能靠默认端口或数组下标猜测。
        data = dict(adb_exe='sdk/adb.exe', script_adb_server_port=24049, instances=[
            dict(index=0, name='mas_0', running=False, serial='emulator-24000', adb_address='127.0.0.1:24001'),
            dict(index=3, name='mas_3', running=True, serial='emulator-24030', adb_address='127.0.0.1:24031'),
        ])
        # patch 覆盖整个用例执行期，避免 find_modavd 真实调用 modavd.exe
        patcher = patch('module.device.platform.emulator_windows.run_modavd', return_value=data)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = EmulatorManager()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_modavd_path_and_serial_aliases(self):
        root = self.tmp_path / 'ModAVD Test'
        manager_path = modavd_manager(root)
        manager = self.manager
        target = manager.find_modavd('emulator-24030', root / 'tools' / 'modavd.exe')
        self.assertEqual(target, manager.find_modavd('127.0.0.1:24031', manager_path))
        self.assertEqual(target, manager.find_modavd('auto', root))
        self.assertEqual((target.name, target.index, target.type), ('mas_3', 3, 'ModAVD'))
        self.assertEqual(manager.find_modavd('auto', root, 'mas_0').index, 0)
        self.assertIsNone(manager.find_modavd('127.0.0.1:24030', root))
        manager.all_emulator_instances = [target]
        self.assertEqual(manager.all_emulator_serials, [])

    def test_modavd_private_adb_and_targeted_restart(self):
        manager = self.manager
        instance = manager.find_modavd('auto', self.tmp_path)
        platform = PlatformWindows.__new__(PlatformWindows)
        platform.modavd_instance = platform.emulator_instance = instance
        platform._emulator_instance = instance
        platform.config = SimpleNamespace()
        platform.adb_connect = Mock(return_value=True)
        platform._wait_device_appear = Mock(return_value=True)
        self.assertEqual(platform.adb_prefix, ['sdk/adb.exe', '-P', '24049'])
        with patch('module.device.platform.platform_windows.run_modavd') as run:
            self.assertTrue(platform.emulator_start(deep=True))
            self.assertEqual(run.call_args_list, [
                call(instance.path, 'stop', 'mas_3', timeout=120),
                call(instance.path, 'start', 'mas_3', '--headless', timeout=330),
            ])
            platform._wait_device_appear.assert_called_once_with(instance.serial)
            run.reset_mock()
            run.side_effect = RuntimeError('busy')
            self.assertFalse(platform.emulator_stop())
            run.assert_called_once_with(instance.path, 'stop', 'mas_3', timeout=120)


if __name__ == '__main__':
    unittest.main()
