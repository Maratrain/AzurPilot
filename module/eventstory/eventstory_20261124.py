"""真理学院的转校生（coalition_20261124）活动剧情自动化。

该活动的剧情按钮以多按钮形式出现在剧情页中部，战斗剧情需要正常结算，
因此从活动剧情基类派生并覆写状态检测与按钮处理。
"""
import cv2

from module.base.utils import color_similar, get_color
from module.coalition.ui import CoalitionUI
from module.eventstory.assets import (
    REWARD_GOT,
    TEMPLATE_VERITAS_BATTLE,
    TEMPLATE_VERITAS_FINAL,
    TEMPLATE_VERITAS_STORY_MIDDLE,
    VERITAS_FINISHED,
)
from module.eventstory.eventstory_base import EventStoryBase
from module.ui.page import page_coalition_veritas


class EventStory20261124(EventStoryBase, CoalitionUI):
    """真理学院活动剧情控制器。"""

    event_name = 'coalition_20261124'
    # 该活动的剧情战需要正常结算，不能重启跳过
    allow_event_battle_kill_game = False

    def ui_goto_event_story(self):
        """导航至真理学院活动页并等待剧情状态就绪。

        Returns:
            str: 'finish'（已完成）、'story'（有可进入的剧情）、'unknown'（未检测到剧情入口）
        """
        if not self.ui_goto_veritas():
            return 'unknown'
        self.coalition_ensure_mode(event=self.event_name, mode='story')

        for _ in range(3):
            state = self._wait_event_story_state()
            if state != 'unknown':
                return state
            # 剧情页面被滑动过，找不到剧情入口，通过切换模式重置
            self.coalition_ensure_mode(event=self.event_name, mode='battle')
            self.coalition_ensure_mode(event=self.event_name, mode='story')

        return 'unknown'

    def get_event_story_button(self):
        """在剧情页中部区域匹配全部剧情按钮（中段 / 战斗 / 末段）。

        通过按钮区域的颜色一致性过滤误匹配。

        Returns:
            Button | None: 匹配到的剧情按钮，未匹配到则返回 None
        """
        area = (0, 160, 880, 530)
        image = self.image_crop(area, copy=False)
        for template in (TEMPLATE_VERITAS_STORY_MIDDLE, TEMPLATE_VERITAS_BATTLE, TEMPLATE_VERITAS_FINAL):
            buttons = template.match_multi(image)
            color = cv2.mean(template.image)[:3]
            if template is TEMPLATE_VERITAS_STORY_MIDDLE:
                # 中段剧情有多个按钮，按从左到右的顺序推进
                buttons = sorted(buttons, key=lambda button: button.area[0])
            for button in buttons:
                button = button.move(area[:2])
                if color_similar(get_color(self.device.image, button.area), color, threshold=20):
                    return button
        return None

    def is_event_story_finished(self):
        """检测真理学院剧情是否已全部完成。"""
        return self.appear(VERITAS_FINISHED, offset=(20, 20)) or self.appear(REWARD_GOT, offset=(50, 30))

    def get_event_story_state(self):
        """
        检测当前活动剧情页面的状态。

        Returns:
            str: 'finish'（已完成）、'story'（有可进入的剧情）、'unknown'（未检测到）
        """
        if self.is_event_story_finished():
            return 'finish'
        if self.get_event_story_button() is not None:
            return 'story'
        return 'unknown'

    def handle_event_story(self, interval=2):
        """点击检测到的剧情按钮推进剧情。"""
        timer = self.get_interval_timer(TEMPLATE_VERITAS_STORY_MIDDLE, interval=interval)
        if not timer.reached():
            return False
        button = self.get_event_story_button()
        if button is None:
            return False
        self.device.click(button)
        timer.reset()
        return True

    def combat_expected_end(self):
        """剧情战正常结算后的结束页面。"""
        return self.ui_page_appear(page_coalition_veritas)
