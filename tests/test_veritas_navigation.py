"""真理学院联合作战页面导航的单元测试。

对应上游 wess09/AzurPilot 提交 e2a7ad9c0886701cc26d6bda46775bf2772260c5。
上游原测试基于 pytest（parametrize / raises），本地无 pytest 依赖，
按 unittest 风格改写，用例逻辑保持一致。
"""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call

from module.campaign.campaign_event import CampaignEvent
from module.coalition.assets import VERITAS_FROM_MAIN, VERITAS_FROM_MAIN_WHITE, VERITAS_MAIN_ENTRANCE
from module.eventstory.eventstory_20261124 import EventStory20261124
from module.exception import GameStuckError
from module.ui.assets import CAMPAIGN_MENU_GOTO_EVENT
from module.ui.page import Page, page_campaign_menu, page_coalition_veritas, page_event, page_main, page_main_white


def make_navigation(server, pages, white=False, clickable=None):
    """构造 ui_goto_veritas 的 Mock 环境，pages 为逐帧出现的页面。"""
    ui = Mock()
    ui.config = SimpleNamespace(SERVER=server, Campaign_Event='coalition_20261124')
    ui.ui_goto_veritas = lambda: CampaignEvent.ui_goto_veritas(ui)
    ui.ui_current = page_event
    ui.ui_get_current_page.return_value = page_event
    ui.ui_additional.return_value = False
    ui.ui_page_appear.side_effect = lambda page, **_: page == ui.ui_current
    ui.appear.side_effect = lambda button, **_: button is page_main_white.check_button and white
    ui.appear_then_click.side_effect = lambda button, **_: button is clickable
    ui.is_event_entrance_available.return_value = True

    def frames(**_):
        for page in pages:
            ui.ui_current = page
            yield None

    ui.loop.side_effect = frames
    return ui


class VeritasEntranceTests(unittest.TestCase):
    """验证按区服和首页布局选择正确的真理学院入口。"""

    def tearDown(self):
        # ui_goto_coalition 会初始化共享页面连接，清理后避免影响后续测试。
        Page.clear_connection()

    # (server, white, 起始页, 期望点击按钮, 期望点击偏移)
    CASES = [
        ('cn', True, page_main, VERITAS_FROM_MAIN_WHITE, (20, 20)),
        ('cn', False, page_main, VERITAS_FROM_MAIN, (120, 20)),
        ('tw', False, page_campaign_menu, CAMPAIGN_MENU_GOTO_EVENT, (20, 20)),
    ]

    def test_veritas_selects_the_expected_entrance(self):
        for server, white, source, button, offset in self.CASES:
            with self.subTest(server=server, button=button.name):
                ui = make_navigation(server, [source, page_coalition_veritas], white=white, clickable=button)

                self.assertIs(CampaignEvent.ui_goto_coalition(ui), True)
                ui.appear_then_click.assert_called_once_with(button, offset=offset)
                if server == 'tw':
                    ui.ui_goto.assert_called_once_with(page_campaign_menu)
                else:
                    ui.ui_goto_main.assert_called_once_with()
                    ui.ui_goto.assert_not_called()
                self.assertEqual(ui.ui_current, page_coalition_veritas)

    def test_legacy_white_template_remains_a_fallback(self):
        """新版入口未出现时，回退点击旧横幅模板。"""
        ui = make_navigation('cn', [page_main, page_coalition_veritas], white=True, clickable=VERITAS_MAIN_ENTRANCE)

        self.assertIs(ui.ui_goto_veritas(), True)
        self.assertEqual(ui.appear_then_click.call_args_list, [
            call(VERITAS_FROM_MAIN_WHITE, offset=(20, 20)),
            call(VERITAS_MAIN_ENTRANCE, offset=(20, 20)),
        ])

    def test_veritas_timeout_does_not_reenter_the_shared_rerun(self):
        """超时抛错时不得改走战役菜单复用入口。"""
        ui = make_navigation('cn', [page_main, page_event], clickable=VERITAS_FROM_MAIN)

        with self.assertRaisesRegex(GameStuckError, '真理学院'):
            ui.ui_goto_veritas()

        ui.loop.assert_called_once_with(timeout=12)
        ui.appear_then_click.assert_called_once_with(VERITAS_FROM_MAIN, offset=(120, 20))
        ui.ui_goto.assert_not_called()

    def test_selected_story_uses_veritas_navigation_before_changing_mode(self):
        """剧情任务先经 ui_goto_veritas 进入活动页，再切换剧情模式。"""
        ui = Mock(event_name='coalition_20261124')
        ui._wait_event_story_state.return_value = 'story'
        self.assertEqual(EventStory20261124.ui_goto_event_story(ui), 'story')
        self.assertEqual(ui.method_calls[:2], [
            call.ui_goto_veritas(),
            call.coalition_ensure_mode(event='coalition_20261124', mode='story'),
        ])
