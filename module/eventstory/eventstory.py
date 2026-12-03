"""活动剧情任务模块。

根据实际进入的活动页面分流剧情处理：
- 真理学院（page_coalition_veritas）→ EventStory20261124
- 常规活动页（page_event / page_sp）→ 基类剧情推进
- 不支持剧情跳过的活动页（联盟 / 突袭）→ 停止任务
"""
from module.base.timer import Timer
from module.eventstory.eventstory_base import EventStoryBase
from module.logger import logger
from module.ui.assets import CAMPAIGN_MENU_GOTO_EVENT
from module.ui.page import (
    page_campaign_menu,
    page_coalition,
    page_coalition_veritas,
    page_event,
    page_raid,
    page_sp,
)


class EventStory(EventStoryBase):
    """活动剧情自动化控制器：按实际活动页面分流。"""

    def _detect_event_story_page(self):
        """通过共用活动入口进入并识别当前游戏实际开放的活动页面。

        Pages:
            in: 任意已知页面
            out: page_coalition_veritas / page_event / page_sp（或不支持页 / 超时返回 None）

        Returns:
            Page | None: 实际进入的活动页面；遇到不支持剧情跳过的活动页或超时返回 None。
        """
        supported_pages = (page_coalition_veritas, page_event, page_sp)
        unsupported_pages = (page_coalition, page_raid)

        current = self.ui_get_current_page()
        if current in supported_pages:
            return current
        if current in unsupported_pages:
            logger.warning(f'[活动剧情] 当前活动页面 {current} 不支持自动跳过剧情，停止任务')
            return None

        self.ui_ensure(page_campaign_menu)
        self.interval_clear([page_campaign_menu.check_button])

        timeout = Timer(30, count=60).start()
        skip_first_screenshot = True
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            for page in supported_pages:
                if self.ui_page_appear(page):
                    logger.info(f'[活动剧情] 识别当前活动页面: {page}')
                    self.ui_current = page
                    return page

            for page in unsupported_pages:
                if self.ui_page_appear(page):
                    logger.warning(f'[活动剧情] 当前活动页面 {page} 不支持自动跳过剧情，停止任务')
                    self.ui_current = page
                    return None

            if self.ui_page_appear(page_campaign_menu, interval=5):
                logger.info(f'[活动剧情] 页面切换: {page_campaign_menu} -> {CAMPAIGN_MENU_GOTO_EVENT}')
                self.device.click(CAMPAIGN_MENU_GOTO_EVENT)
                timeout.reset()
                continue

            if self.ui_additional():
                timeout.reset()
                continue

            if timeout.reached():
                logger.warning('[活动剧情] 识别当前活动页面超时，停止任务')
                return None

    def run(self):
        """
        活动剧情任务入口：识别实际进入的活动页面后按页面分流。

        TW 服的活动页面结构与配置推断一致，直接走基类流程。

        Pages:
            page_campaign_menu: 战役菜单
            page_coalition_veritas: 真理学院活动页
            page_event: 常规活动页
            page_sp: SP 活动页
        """
        if self.config.SERVER == 'tw':
            super().run()
            return

        if not self.device.app_is_running():
            logger.warning('游戏未运行，启动中')
            self.app_start()

        page = self._detect_event_story_page()
        if page is None:
            return
        if page == page_coalition_veritas:
            from module.eventstory.eventstory_20261124 import EventStory20261124

            EventStory20261124(config=self.config, device=self.device).run()
            return

        if page in (page_event, page_sp):
            self._detected_event_page = page
            super().run()
            return


if __name__ == '__main__':
    self = EventStory('alas')
    self.run()
