"""活动剧情页面识别与分流、真理学院剧情按钮的单元测试。

用例对应上游 wess09/AzurPilot 提交 799fc8ccd（同步 Lme 真理学院剧情与识别更新）
与 dcf98724c（按实际进入的活动页分流普通与联盟活动跳剧情）。

与上游原测试的差异（本地化改写）：

- 本地 SERVER 是只读 property（module/config/server 全局决定），无法逐服
  参数化，分流用例只覆盖默认 cn 服；TW 服分支通过 patch 全局 server 模拟；
- 上游依赖 config_service 架构下可直接构造配置的用例（常规活动导航回放）
  在本地由 tests/test_event_20261022.py 覆盖类似场景，此处不重复；
- 保留纯 Mock 或真实模板图即可驱动、不依赖服务器切换的用例。
"""

import unittest
from unittest.mock import Mock, call, patch

import numpy as np

from module.base.utils import load_image
from module.config.config import AzurLaneConfig
from module.eventstory.assets import (
    TEMPLATE_VERITAS_BATTLE,
    TEMPLATE_VERITAS_FINAL,
    TEMPLATE_VERITAS_STORY_MIDDLE,
    VERITAS_FINISHED,
)
from module.eventstory.eventstory import EventStory
from module.eventstory.eventstory_20261124 import EventStory20261124
from module.eventstory.eventstory_base import EventStoryBase
from module.ui.page import (
    Page,
    page_campaign_menu,
    page_coalition,
    page_coalition_veritas,
    page_event,
    page_raid,
    page_sp,
)

EVENT_COALITION = 'coalition_20261124'


class VeritasStoryTests(unittest.TestCase):
    """验证活动剧情任务按实际进入的活动页面分流。"""

    def tearDown(self):
        # 导航断言失败时也清理共享页面连接，避免影响后续测试。
        Page.clear_connection()

    def make_runner(self, landed_page):
        """构造从战役菜单探测活动页面的 EventStory：点击后到下一次截图才切换画面。"""
        config = AzurLaneConfig('template')
        # 即使联盟活动配置仍停留在真理学院，也要按实际进入的页面分流。
        config.data['Coalition'] = {'Campaign': {'Event': EVENT_COALITION}}

        menu_image = load_image(page_campaign_menu.check_button.file)
        landed_image = load_image(landed_page.check_button.file)
        device = Mock(image=menu_image, has_cached_image=True)
        device.app_is_running.return_value = True
        pending = None

        def screenshot():
            nonlocal pending
            if device.screenshot.call_count > 5:
                raise AssertionError('探测活动页超出预期截图次数')
            if pending is not None:
                device.image = pending
                pending = None

        def click(button):
            nonlocal pending
            if button.name == 'CAMPAIGN_MENU_GOTO_EVENT':
                pending = landed_image
            else:
                raise AssertionError(f'出现非预期点击：{button.name}')

        device.screenshot.side_effect = screenshot
        device.click.side_effect = click
        return EventStory(config=config, device=device)

    def test_tool_dispatches_by_detected_event_page(self):
        cases = [
            (page_coalition_veritas, 'veritas'),
            (page_event, 'regular'),
            (page_sp, 'regular'),
            (page_coalition, 'stop'),
            (page_raid, 'stop'),
        ]
        for landed_page, expected in cases:
            with self.subTest(landed_page=landed_page.name, expected=expected):
                runner = self.make_runner(landed_page)
                with patch.object(EventStory20261124, 'run') as run_veritas, \
                        patch.object(EventStoryBase, 'run') as run_regular:
                    runner.run()

                self.assertEqual([c.args[0].name for c in runner.device.click.call_args_list],
                                 ['CAMPAIGN_MENU_GOTO_EVENT'])
                if expected == 'veritas':
                    run_veritas.assert_called_once_with()
                    run_regular.assert_not_called()
                elif expected == 'regular':
                    run_regular.assert_called_once_with()
                    run_veritas.assert_not_called()
                    self.assertEqual(runner._detected_event_page, landed_page)
                else:
                    run_veritas.assert_not_called()
                    run_regular.assert_not_called()

    def test_tw_server_keeps_direct_regular_dispatch(self):
        """TW 服不探测页面，直接走常规剧情流程。"""
        config = AzurLaneConfig('template')
        config.data['Coalition'] = {'Campaign': {'Event': EVENT_COALITION}}
        runner = EventStory(config=config, device=Mock())
        with patch('module.config.server.server', 'tw'), \
                patch.object(EventStory, '_detect_event_story_page') as detect_page, \
                patch.object(EventStory20261124, 'run') as run_veritas, \
                patch.object(EventStoryBase, 'run') as run_regular:
            runner.run()
        detect_page.assert_not_called()
        run_veritas.assert_not_called()
        run_regular.assert_called_once_with()

    def test_already_in_event_page_dispatches_without_extra_navigation(self):
        for landed_page, expect_veritas in ((page_coalition_veritas, True),
                                            (page_event, False),
                                            (page_sp, False)):
            with self.subTest(landed_page=landed_page.name):
                config = AzurLaneConfig('template')
                config.data['Coalition'] = {'Campaign': {'Event': EVENT_COALITION}}
                device = Mock(image=load_image(landed_page.check_button.file), has_cached_image=True)
                device.app_is_running.return_value = True
                runner = EventStory(config=config, device=device)
                with patch.object(EventStory20261124, 'run') as run_veritas, \
                        patch.object(EventStoryBase, 'run') as run_regular:
                    runner.run()
                device.click.assert_not_called()
                if expect_veritas:
                    run_veritas.assert_called_once_with()
                    run_regular.assert_not_called()
                else:
                    run_regular.assert_called_once_with()
                    run_veritas.assert_not_called()
                    self.assertEqual(runner._detected_event_page, landed_page)

    def test_navigation_resets_scrolled_story_page(self):
        """剧情页被滑动后通过切换模式重置，重试后能找到剧情入口。"""
        runner = EventStory20261124(config=AzurLaneConfig('template'), device=Mock())
        runner.ui_goto_veritas = Mock(return_value=True)
        runner.coalition_ensure_mode = Mock()
        runner._wait_event_story_state = Mock(side_effect=['unknown', 'story'])
        self.assertEqual(runner.ui_goto_event_story(), 'story')
        runner.ui_goto_veritas.assert_called_once_with()
        self.assertEqual(runner.coalition_ensure_mode.call_args_list, [
            call(event=EVENT_COALITION, mode='story'),
            call(event=EVENT_COALITION, mode='battle'),
            call(event=EVENT_COALITION, mode='story'),
        ])

    def test_story_targets_and_completion_use_new_assets(self):
        """真理学院剧情按钮（中段多按钮 / 战斗 / 末段）与完成标志的识别。"""
        runner = EventStory20261124(config=AzurLaneConfig('template'), device=Mock())
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        runner.device.image = image
        self.assertEqual(runner.get_event_story_state(), 'unknown')
        targets = [
            (TEMPLATE_VERITAS_FINAL, 600, 310),
            (TEMPLATE_VERITAS_BATTLE, 420, 290),
            (TEMPLATE_VERITAS_STORY_MIDDLE, 380, 265),
            (TEMPLATE_VERITAS_STORY_MIDDLE, 305, 240),
        ]
        for template, x, y in targets:
            height, width = template.image.shape[:2]
            image[y:y + height, x:x + width] = template.image
            self.assertEqual(runner.get_event_story_state(), 'story')
            self.assertEqual(runner.get_event_story_button().area[:2], (x, y))

        runner.device.image = load_image(VERITAS_FINISHED.file)
        self.assertEqual(runner.get_event_story_state(), 'finish')
        self.assertEqual(runner.event_story(), 'finish')
        runner.device.click.assert_not_called()

    def test_veritas_story_battle_executes_and_settles_without_restarting(self):
        """真理学院剧情战正常结算，不重启游戏。"""
        runner = EventStory20261124(config=AzurLaneConfig('template'), device=Mock())
        runner.ui_goto_event_story = Mock(side_effect=['story', 'finish'])
        runner.event_story = Mock(return_value='battle')
        steps = Mock()
        runner.combat_execute = steps.execute
        runner.combat_status = steps.status
        runner.app_stop = steps.app_stop
        runner.app_start = steps.app_start
        runner.run_event_story()
        self.assertEqual(steps.mock_calls,
                         [call.execute(), call.status(expected_end=runner.combat_expected_end)])


if __name__ == '__main__':
    unittest.main()
