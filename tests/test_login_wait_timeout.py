"""离线验证登录等待宽容时间（Restart.LoginWaitTimeout）真正生效。

背景：配置项 Restart.LoginWaitTimeout 曾经只改动了「静止画面诊断」用的
_stuck_image_timer，而真正抛 GameStuckError 的 stuck_timer / stuck_timer_long
没有跟着放宽；app_start 之后还有一段与配置无关的固定 30 秒 sleep。结果是
用户设 120 秒，实际仍按 60/195 秒判卡死，并且每次重启白等 30 秒。

这里用桩设备锁住三点：
1. stuck_timeout_override(stuck=..., long_wait=...) 能覆盖真正判死的计时器；
2. 登录阶段三个计时器都按配置放宽，而不是取 max 后的默认值；
3. app_start 之后的等待改成轮询前台应用，上限由配置决定且有兜底下限。
"""

import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import module.config.server as server

# 游戏资源须在导入前选定服务器。
server.server = 'cn'

from module.device.device import Device
from module.handler.login import (
    RESTART_APP_MIN_WAIT_SECONDS, LoginHandler,
)


class StuckTimeoutOverrideTests(unittest.TestCase):
    """设备层：override 必须能同时覆盖三个计时器，并在退出后恢复。"""

    def _fake_device(self):
        device = object.__new__(Device)
        device.stuck_timer = SimpleNamespace(limit=60)
        device.stuck_timer_long = SimpleNamespace(limit=195)
        device._stuck_image_timer = SimpleNamespace(limit=30)
        return device

    def test_override_covers_verdict_timers(self):
        device = self._fake_device()
        with device.stuck_timeout_override(stuck=120, long_wait=120):
            self.assertEqual(device.stuck_timer.limit, 120)
            self.assertEqual(device.stuck_timer_long.limit, 120)
            # 未传 image_stuck 时不应被改动
            self.assertEqual(device._stuck_image_timer.limit, 30)
        self.assertEqual(device.stuck_timer.limit, 60)
        self.assertEqual(device.stuck_timer_long.limit, 195)

    def test_override_restores_on_exception(self):
        device = self._fake_device()
        with self.assertRaises(RuntimeError):
            with device.stuck_timeout_override(stuck=120, long_wait=120):
                self.assertEqual(device.stuck_timer.limit, 120)
                raise RuntimeError('boom')
        self.assertEqual(device.stuck_timer.limit, 60)
        self.assertEqual(device.stuck_timer_long.limit, 195)

    def test_image_stuck_only_still_works(self):
        """旧调用方（meowfficer / mind_scan）只传 image_stuck，行为不变。"""
        device = self._fake_device()
        with device.stuck_timeout_override(image_stuck=180):
            self.assertEqual(device._stuck_image_timer.limit, 180)
            self.assertEqual(device.stuck_timer.limit, 60)
            self.assertEqual(device.stuck_timer_long.limit, 195)
        self.assertEqual(device._stuck_image_timer.limit, 30)


class LoginWaitTimeoutTests(unittest.TestCase):
    """登录阶段：配置值必须原样落到判死计时器，不被 max() 吃掉。"""

    def _login(self, wait_timeout=120, screenshot_fail=True):
        login = object.__new__(LoginHandler)
        login.config = SimpleNamespace(data={
            'Restart': {'LoginWaitTimeout': wait_timeout},
        })
        login.device = SimpleNamespace(
            stuck_timer=SimpleNamespace(limit=60),
            stuck_timer_long=SimpleNamespace(limit=195),
            _stuck_image_timer=SimpleNamespace(limit=30),
            screenshot_interval_set=Mock(),
        )
        login.device.stuck_timeout_override = Device.stuck_timeout_override.__get__(
            login.device, type(login.device))
        login._handle_app_login = Mock(
            side_effect=RuntimeError('stop here') if screenshot_fail else None)
        return login

    def test_login_wait_timeout_reads_cross_task_path(self):
        login = self._login(wait_timeout=120)
        self.assertEqual(login._login_wait_timeout(), 120.0)

    def test_login_wait_timeout_falls_back_on_invalid(self):
        for value in (0, -5, 'abc', None):
            with self.subTest(value=value):
                login = self._login(wait_timeout=value)
                self.assertEqual(login._login_wait_timeout(), 30.0)

    def test_login_wait_timeout_caps_at_one_hour(self):
        login = self._login(wait_timeout=99999)
        self.assertEqual(login._login_wait_timeout(), 3600.0)

    def test_login_stage_relaxes_all_verdict_timers(self):
        """登录循环内部必须看到被放宽的计时器，退出后恢复。"""
        login = self._login(wait_timeout=120)
        seen = {}

        def fake_handle(*args, **kwargs):
            seen['stuck'] = login.device.stuck_timer.limit
            seen['long'] = login.device.stuck_timer_long.limit
            seen['image'] = login.device._stuck_image_timer.limit
            raise RuntimeError('stop here')

        login._handle_app_login = Mock(side_effect=fake_handle)
        with self.assertRaises(RuntimeError):
            login.handle_app_login()
        self.assertEqual(seen['stuck'], 120)
        self.assertEqual(seen['long'], 120)
        self.assertEqual(seen['image'], 120)
        self.assertEqual(login.device.stuck_timer.limit, 60)
        self.assertEqual(login.device.stuck_timer_long.limit, 195)


class AppStartWaitTests(unittest.TestCase):
    """app_start 之后：轮询而不是固定 sleep，上限由配置决定。"""

    def _login(self, wait_timeout=120):
        login = object.__new__(LoginHandler)
        login.config = SimpleNamespace(data={
            'Restart': {'LoginWaitTimeout': wait_timeout},
        })
        login.device = SimpleNamespace(app_is_running_bounded=Mock(return_value=True))
        return login

    def test_wait_seconds_follow_config(self):
        login = self._login(wait_timeout=120)
        self.assertEqual(login._app_start_wait_seconds(), 120.0)

    def test_wait_seconds_has_floor_for_tiny_config(self):
        """配 1 秒不能比原先固定 30 秒更激进。"""
        login = self._login(wait_timeout=1)
        self.assertEqual(login._app_start_wait_seconds(), RESTART_APP_MIN_WAIT_SECONDS)

    def test_poll_returns_true_when_app_enters_foreground(self):
        login = self._login()
        login.device.sleep = Mock()
        self.assertTrue(login._wait_app_running(30))
        # 已在前台，不应产生额外 sleep
        login.device.sleep.assert_not_called()

    def test_poll_gives_up_after_timeout(self):
        login = self._login()
        login.device.app_is_running_bounded = Mock(return_value=False)
        login.device.sleep = Mock()

        start = time.monotonic()
        result = login._wait_app_running(0.2, interval=0.05)
        elapsed = time.monotonic() - start

        self.assertFalse(result)
        self.assertLess(elapsed, 2)
        self.assertGreater(login.device.sleep.call_count, 0)

    def test_poll_stops_at_first_success(self):
        login = self._login()
        calls = []

        def app_is_running_bounded():
            calls.append(1)
            return len(calls) >= 3

        login.device.app_is_running_bounded = app_is_running_bounded
        login.device.sleep = Mock()
        self.assertTrue(login._wait_app_running(10, interval=0.01))
        self.assertEqual(len(calls), 3)


if __name__ == '__main__':
    unittest.main()
