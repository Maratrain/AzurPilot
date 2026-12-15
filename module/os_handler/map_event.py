"""大世界地图事件处理器。

处理大世界地图探索过程中触发的各类事件，包括战斗奖励弹窗、
故事跳过、舰队锁定开关、余烬信标弹窗、海域清除奖励以及
自动搜索奖励等，是大世界战斗和探索流程的基础事件层。
"""
from time import monotonic
from typing import Optional

import numpy as np

from module.base.timer import Timer
from module.base.utils import area_offset, color_similar, get_color
from module.combat.assets import *
from module.exception import CampaignEnd, GameTooManyClickError
from module.handler.assets import POPUP_CANCEL, POPUP_CONFIRM, STORY_SKIP_3
from module.logger import logger
from module.os.assets import GLOBE_GOTO_MAP
from module.os_handler.assets import *
from module.base.button import Button
from module.os_handler.enemy_searching import EnemySearchingHandler
from module.os_handler.resource_state import FARMING_TASKS, effective_task
from module.statistics.azurstats import DropImage
from module.ui.assets import BACK_ARROW
from module.ui.switch import Switch
from module.ui_white.assets import POPUP_CONFIRM_WHITE

# 「获得道具」等任意点击即可关闭的弹窗的固定关闭点。
# 选地图顶部「距离大型作战重置」横幅区：在海域地图 / 区域地图 /
# 作战总览 / 编队页上均无交互，避免关闭弹窗的点击穿透到下层界面的
# 右下按钮排或塞壬舰队上。
# 注意：战斗评价页 / 经验结算页不接受任意点击关闭（只有右下「确定」
# 响应点击，2026-11-15 实测安全点连点十余次页面纹丝不动），
# 不能用它关闭结算页，见 handle_os_battle_settlement()。
# Device.click 只接受 Button 对象，不能用裸坐标元组。
OS_SETTLEMENT_DISMISS_POINT = Button(
    area=(220, 20, 280, 50),
    color=(48, 54, 71),
    button=(220, 20, 280, 50),
    name='OS_SETTLEMENT_DISMISS_POINT',
)


class FleetLockSwitch(Switch):
    def handle_additional(self, main):
        # 游戏 bug：上一个已清除海域的 AUTO_SEARCH_REWARD 弹出
        if main.appear_then_click(AUTO_SEARCH_REWARD, offset=(50, 50), interval=3):
            return True
        return False


fleet_lock = FleetLockSwitch('Fleet_Lock', offset=(10, 120))
fleet_lock.add_state('on', check_button=OS_FLEET_LOCKED)
fleet_lock.add_state('off', check_button=OS_FLEET_UNLOCKED)


class MapEventHandler(EnemySearchingHandler):
    ash_popup_canceled = False
    # 出发确认弹窗的重复保护：统计窗口秒数与窗口内允许的确认次数，
    # 超出后认为脚本认错了弹窗，改为点取消止损。
    _depart_confirm_window = 15
    _depart_confirm_limit = 4

    def handle_map_get_items(self, interval=2, drop=None):
        if self.is_in_map():
            return False

        if self.appear(GET_ITEMS_1, interval=interval):
            if drop:
                drop.handle_add(main=self, before=2)
            logger.info(f'{GET_ITEMS_1} -> {CLICK_SAFE_AREA}')
            self.device.click(CLICK_SAFE_AREA)
            return True
        if self.appear(GET_ITEMS_2, interval=interval):
            if drop:
                drop.handle_add(main=self, before=2)
            logger.info(f'{GET_ITEMS_2} -> {CLICK_SAFE_AREA}')
            self.device.click(CLICK_SAFE_AREA)
            return True
        if self.appear(GET_ITEMS_3, interval=interval):
            if drop:
                drop.handle_add(main=self, before=2)
            logger.info(f'{GET_ITEMS_3} -> {CLICK_SAFE_AREA}')
            self.device.click(CLICK_SAFE_AREA)
            return True
        if self.appear(GET_ADAPTABILITY, interval=interval):
            if drop:
                drop.handle_add(main=self, before=2)
            logger.info(f'{GET_ADAPTABILITY} -> {CLICK_SAFE_AREA}')
            self.device.click(CLICK_SAFE_AREA)
            return True
        # 「搜索完成」标题比素材位置低约 6 像素，固定位置判断会漏判而卡死，
        # 因此在小范围内做模板匹配
        if self.appear(GET_MEOWFFICER_ITEMS_1, offset=(20, 20), interval=interval):
            if drop:
                drop.handle_add(main=self, before=2)
            logger.info(f'{GET_MEOWFFICER_ITEMS_1} -> {CLICK_SAFE_AREA}')
            self.device.click(CLICK_SAFE_AREA)
            return True
        if self.appear(GET_MEOWFFICER_ITEMS_2, offset=(20, 20), interval=interval):
            if drop:
                drop.handle_add(main=self, before=2)
            logger.info(f'{GET_MEOWFFICER_ITEMS_2} -> {CLICK_SAFE_AREA}')
            self.device.click(CLICK_SAFE_AREA)
            return True

        return False

    def handle_map_archives(self, drop=None):
        if self.appear(MAP_ARCHIVES, interval=5):
            if drop:
                drop.add(self.device.image)
            logger.info(f'{MAP_ARCHIVES} -> {CLICK_SAFE_AREA}')
            self.device.click(CLICK_SAFE_AREA)
            return True
        if self.appear_then_click(MAP_WORLD, offset=(20, 20), interval=5):
            return True

        return False

    def handle_os_game_tips(self):
        # 关闭首次开启自动搜索时的游戏提示
        if self.appear_then_click(OS_GAME_TIPS, offset=(20, 20), interval=3):
            return True

        return False

    def handle_ash_popup(self):
        name = 'ASH'
        # 2021.12.09
        # 余烬弹窗不再显示红色文字，改为检测 "Ashes Coordinates" 文字
        if self.appear(POPUP_CONFIRM, offset=self._popup_offset) \
                and self.appear(POPUP_CANCEL, offset=self._popup_offset, interval=2) \
                and self.appear(ASH_POPUP_CHECK, offset=(20, 20)):
            POPUP_CANCEL.name = POPUP_CANCEL.name + '_' + name
            self.device.click(POPUP_CANCEL)
            POPUP_CANCEL.name = POPUP_CANCEL.name[:-len(name) - 1]
            self.ash_popup_canceled = True
            return True
        else:
            return False

    def handle_depart_confirm(self):
        """处理出发确认弹窗，避免把未知弹窗当成出发确认点掉。

        通用的 POPUP_CONFIRM 只认得出"确认/取消"两个按钮，区分不了弹窗来源。
        信标/META 类提示一旦被当成出发确认点掉，游戏会跳到脚本不认识的页面，
        上层循环既识别不了也退不出来，最终按截图未变化卡死。

        真正的出发确认点掉之后画面会立刻推进，不会反复出现；因此当同一个出发
        确认在 _depart_confirm_window 秒内出现超过 _depart_confirm_limit 次时，
        判定为认错了弹窗，改为点击取消止损并告警。

        Returns:
            bool: 是否处理了弹窗。
        """
        if (self.appear(POPUP_CANCEL, offset=self._popup_offset)
                and self.appear(POPUP_CONFIRM, offset=self._popup_offset, interval=2)):
            if self._count_depart_confirm() > self._depart_confirm_limit:
                POPUP_CANCEL.name = POPUP_CANCEL.name + '_DEPART_CONFIRM'
                self.device.click(POPUP_CANCEL)
                POPUP_CANCEL.name = POPUP_CANCEL.name[:-len('_DEPART_CONFIRM')]
                logger.warning(
                    '[大世界处理-事件] 出发确认弹窗反复出现，已改为点击取消止损，'
                    '请确认该弹窗是否为信标/META 类提示'
                )
                self._depart_confirm_records.clear()
                return True

            POPUP_CONFIRM.name = POPUP_CONFIRM.name + '_DEPART_CONFIRM'
            self.device.click(POPUP_CONFIRM)
            POPUP_CONFIRM.name = POPUP_CONFIRM.name[:-len('_DEPART_CONFIRM')]
            return True

        # 白底确认弹窗：保留被替换前 handle_popup_confirm 的行为，OS 流程
        # 中出现白底确认弹窗时仍会被点掉，不会无人处理空转（重复保护只针对
        # 暗色出发确认——误点进信标·META 页的余烬弹窗是暗色样式）
        if self.appear(POPUP_CONFIRM_WHITE, offset=self._popup_offset, interval=2):
            POPUP_CONFIRM_WHITE.name = POPUP_CONFIRM_WHITE.name + '_DEPART_CONFIRM'
            self.device.click(POPUP_CONFIRM_WHITE)
            POPUP_CONFIRM_WHITE.name = POPUP_CONFIRM_WHITE.name[:-len('_DEPART_CONFIRM')]
            return True

        return False

    def _count_depart_confirm(self):
        """记录一次出发确认点击，并返回统计窗口内的累计次数。"""
        records = self.__dict__.setdefault('_depart_confirm_records', [])
        now = monotonic()
        records.append(now)
        self._depart_confirm_records = [
            record for record in records if now - record <= self._depart_confirm_window
        ]
        return len(self._depart_confirm_records)

    def handle_meta_beacon_page(self):
        """从信标·META 页面返回上一层。

        误点通用确认弹窗会把游戏带进信标·META 界面（即 META 主页面 page_meta），
        自动搜索循环不认识这个页面、也没有退出动作，只能等到截图无变化被判卡死。
        这里识别页面标题后点击左上角返回，让上层流程继续跑。

        该方法刻意不挂在 handle_map_event 上：OpsiAshBeacon 之类的 META 任务
        本身就工作在这个页面，若在通用事件链里返回会直接打断它们的流程。

        Returns:
            bool: 当前是否处于信标·META 页面。
        """
        if self.appear(META_BEACON_CHECK, offset=(20, 20)):
            if self.appear_then_click(META_BEACON_BACK, offset=(20, 20), interval=2):
                logger.info('[大世界处理-事件] 检测到信标·META 页面，点击返回')
            return True

        return False

    def handle_map_event(self, drop=None):
        """
        处理大世界地图事件。

        Args:
            drop (DropImage): 掉落图像对象。

        Returns:
            str: 已处理的事件名称。
        """
        # 优先处理余烬信标弹窗，避免被 handle_popup_confirm 误点击确认进入 META 界面
        # 余烬弹窗也包含 POPUP_CONFIRM 和 POPUP_CANCEL，若先匹配 DEPART_CONFIRM
        # 会点击确认进入 META 界面，导致 auto search 循环无法识别而卡死
        if self.handle_ash_popup():
            return 'ash_popup'
        # 处理指挥猫搜寻时退出海域的确认弹窗 (issue #100)
        # 这类弹窗会阻止其他操作,必须优先处理
        # handle_depart_confirm 内部做了重复保护，认错弹窗时会改点取消止损
        if self.handle_depart_confirm():
            return 'depart_confirm'
        if self.handle_map_get_items(drop=drop):
            return 'map_get_items'
        if self.handle_os_game_tips():
            return 'os_game_tips'
        if self.handle_map_archives(drop=drop):
            return 'map_archives'
        if self.handle_guild_popup_cancel():
            return 'guild_popup_cancel'
        if self.handle_urgent_commission(drop=drop):
            return 'urgent_commission'
        if self.handle_story_skip(drop=drop):
            return 'story_skip'

        return ''

    def handle_os_battle_settlement(self):
        """
        关闭大世界流程切换时残留的结算界面。

        游戏会在「上一个海域已清除」后延迟弹出 AUTO_SEARCH_REWARD（合计获得奖励），
        也可能残留上一场战斗的 VICTORY / 经验结算页。这些界面会遮挡地图，
        handle_map_event() 不负责处理；进入页面的循环若只检测而不点击，
        就会一直空转，最终被判为 GameStuckError 并重启游戏。

        Returns:
            bool: 是否点击了结算界面。
        """
        # 游戏 bug：上一个已清除海域的 AUTO_SEARCH_REWARD 弹出
        if self.appear_then_click(AUTO_SEARCH_REWARD, offset=(50, 50), interval=3):
            return True
        # 残留的战斗评价页（大获全胜 S 等）与经验结算页。
        # 这两类页面只有右下「确定」/ 继续按钮响应点击，点其他位置
        # （包括顶部重置横幅）不会关闭（2026-11-15 实测：固定安全点连点
        # 十余次页面纹丝不动，最终 GameTooManyClickError）。
        # 但按钮点击区压在海域地图右下按钮排上（EXP_INFO 系按钮区
        # (1133,634,1262,650) 与「作战总览」按钮区 (1069,641,1260,695)
        # 大面积重叠），窗口刚被上一击关闭、截图仍是旧帧时盲点会穿透到
        # 下层海域地图，随机落点命中右下按钮排或塞壬舰队：误入作战总览 /
        # 情报页 / 编队出击准备页，后续循环只等海域地图元素，空转到
        # GameStuckError 甚至 MapDetectionError（11-10 ~ 11-15 多次卡死
        # 与崩溃的共同根因）。因此点击前用新截图复核按钮仍在，旧帧残留
        # 则跳过本次点击，见 _close_os_battle_settlement()。
        # 检测必须用模板+颜色双检：BATTLE_STATUS_C/D 的匹配区是结算页
        # 评级字母的 22x86 竖直窄条，结构简单，在海域地图中上部网格/地形
        # 上纯模板相似度可达 0.85 以上（2026-11-17 23:58 逆迴十六夜实测
        # 0.8538/0.8580，稳定误匹配），误点右下按钮排进入作战总览后与
        # GLOBE_GOTO_MAP 兜底交替点击触发 GameTooManyClickError。双检的
        # 颜色校验可滤除此类误匹配（误匹配区为棕褐地形，与按钮期望的
        # 浅灰评级字母色相差 60+），真实结算页该区域颜色即按钮定义色。
        # 注意模板匹配必须走彩色通道（Button.match），不能用
        # match_template_color 的亮度匹配，见 _os_settlement_appear()。
        for button in (BATTLE_STATUS_S, BATTLE_STATUS_A, BATTLE_STATUS_B,
                       BATTLE_STATUS_C, BATTLE_STATUS_D):
            if self._close_os_battle_settlement(button):
                return True
        # 评价页之后的经验结算页
        for button in (EXP_INFO_S, EXP_INFO_A, EXP_INFO_B, EXP_INFO_C, EXP_INFO_D):
            if self._close_os_battle_settlement(button):
                return True
        return False

    def _os_settlement_appear(self, button, offset=(20, 20), interval=0):
        """结算页按钮检测：彩色模板匹配 + 匹配区颜色校验。

        与 match_template_color 同为模板+颜色双检，但模板匹配走彩色通道
        （appear -> Button.match）而非亮度通道（match_luma）。
        BATTLE_STATUS_* 的匹配区是结算页评级字母窄条，接近纯色（各通道
        标准差仅 3~5），两次捕获间的微小色差会被 TM_CCOEFF_NORMED 在亮度
        通道上放大：2026-11-19 07:57 逆迴十六夜实测，真实战斗结算页上
        BATTLE_STATUS_S 亮度相似度仅 0.79（低于 0.85 阈值，彩色模板匹配
        为 0.914、颜色校验通过），match_template_color 完全检测不到结算页，
        action_point_enter 循环 195 秒无操作触发 GameStuckError 重启游戏。
        彩色模板匹配 + 颜色校验两侧都成立：真实结算页 0.914 且颜色一致
        （11-19 错误截图实测），海域地图地形误匹配 0.85+ 但匹配区为棕褐
        地形、与评级字母浅灰相差 60+，被颜色校验滤除（11-17 23:58 实测）。

        Args:
            button (Button): BATTLE_STATUS_* / EXP_INFO_* 检测按钮。
            offset (int, tuple): 模板匹配的偏移范围。
            interval (int): 两次检测之间的最小间隔秒数。

        Returns:
            bool: 按钮是否出现（模板与颜色同时通过）。
        """
        if not self.appear(button, offset=offset, interval=interval):
            return False
        # 与 Button.match_template_color 相同的取色方式：按模板匹配到的偏移取色
        diff = np.subtract(button.button, button._button)[:2]
        area = area_offset(button.area, offset=diff)
        color = get_color(self.device.image, area)
        return color_similar(color1=color, color2=button.color, threshold=30)

    def _close_os_battle_settlement(self, button):
        """
        确认式关闭单个结算页：检测命中后用新截图复核，再点确定按钮。

        检测用 _os_settlement_appear（彩色模板匹配+颜色双检）而非纯模板
        appear：BATTLE_STATUS_* 的匹配区是结算页评级字母窄条，在海域地图上
        会稳定误匹配（2026-11-17 23:58 实测相似度 0.85+），纯模板检测
        会把右下「作战总览」按钮当结算页确定按钮点击，与
        strategy_search_enter() 的 GLOBE_GOTO_MAP 兜底形成交替点击
        死循环，触发 GameTooManyClickError。颜色校验要求匹配区颜色
        接近评级字母色，可滤除地图地形误匹配。

        点击前的复核截图是为了堵住穿透窗口：上一击把窗口关掉后，调用方
        循环的截图可能仍是旧画面（模拟器截图滞后可达数秒），若直接信任
        旧帧盲点确定按钮，点击会落在下层海域地图的右下按钮排上。

        Args:
            button (Button): BATTLE_STATUS_* / EXP_INFO_* 检测按钮，
                其 button 区即右下「确定」/ 继续按钮的点击区。

        Returns:
            bool: 是否点击了确定按钮。
        """
        if not self._os_settlement_appear(button, offset=(20, 20), interval=2):
            return False
        self.device.screenshot()
        if not self._os_settlement_appear(button, offset=(20, 20)):
            logger.info('[大世界处理-事件] 结算窗口已被上一击关闭，跳过本次点击')
            return False
        self.device.click(button)
        logger.info('[大世界处理-事件] 关闭残留的战斗结算界面')
        return True

    _story_timeout = Timer(60)

    def handle_story_skip(self, drop=None):
        if super().handle_story_skip(drop):
            self._story_timeout.reset()
            return True

        if self.appear(STORY_SKIP_3, offset=(20, 20), interval=0):
            if self._story_timeout.reached():
                logger.warning('[大世界处理-事件] 等待剧情选项超时')
                self._story_timeout.reset()

                # 重启应用
                reset_resource_caches(self)
                self.device.app_stop()
                self.device.app_start()

                from module.handler.login import LoginHandler
                LoginHandler(self.config, self.device).handle_app_login()

                from module.ui.page import page_os
                self.ui_ensure(page_os)

                return True

            if not self._story_timeout.started():
                self._story_timeout.start()
        else:
            self._story_timeout.reset()

        return False

    _os_in_map_confirm_timer = Timer(1.5, count=3)

    def handle_os_in_map(self):
        """
        确认是否已返回大世界地图。

        Returns:
            bool: 是否在地图中并已确认。
        """
        if self.is_in_map():
            if self._os_in_map_confirm_timer.reached():
                return True
            else:
                return False
        else:
            self._os_in_map_confirm_timer.reset()
            return False

    def ensure_no_map_event(self):
        self._os_in_map_confirm_timer.reset()

        for _ in self.loop():
            if self.handle_map_event():
                continue
            # End
            if self.handle_os_in_map():
                break

    def os_auto_search_quit(self, drop=None):
        """
        退出大世界自动搜索。

        Args:
            drop (DropImage): 掉落图像对象。

        Returns:
            bool: 当前地图是否已清除。
        """
        confirm_timer = Timer(1.2, count=3).start()
        cleared = False
        for _ in self.loop():
            if self.appear(AUTO_SEARCH_REWARD, offset=(50, 50), interval=2):
                if drop:
                    if self.ensure_no_info_bar():
                        cleared = True
                    drop.handle_add(main=self, before=4)
                elif self.info_bar_count():
                    # 不记录掉落时只检查当前截图中的清除提示，直接确认奖励。
                    cleared = True
                self.device.click(AUTO_SEARCH_REWARD)
                self.interval_reset([
                    AUTO_SEARCH_REWARD,
                    AUTO_SEARCH_OS_MAP_OPTION_ON,
                    AUTO_SEARCH_OS_MAP_OPTION_OFF,
                    AUTO_SEARCH_OS_MAP_OPTION_OFF_DISABLED,
                ])
                confirm_timer.reset()
                continue
            if self.handle_map_event():
                confirm_timer.reset()
                continue
            if self.appear_then_click(GLOBE_GOTO_MAP, offset=(20, 20), interval=2):
                # 有时点击 AUTO_SEARCH_REWARD 后会意外进入地球仪地图
                # 因为重复点击或点击到地图外部区域
                confirm_timer.reset()
                continue
            # 不知为何进入了仓库，直接退出
            # 等效于 is_in_storage，但此处无法继承 StorageHandler
            # STORAGE_CHECK 是重复名称，这里是 os_handler/STORAGE_CHECK，不是 handler/STORAGE_CHECK
            if self.appear(STORAGE_CHECK, offset=(20, 20), interval=5):
                logger.info(f'{STORAGE_CHECK} -> {BACK_ARROW}')
                self.device.click(BACK_ARROW)
                confirm_timer.reset()
                continue

            # 结束
            if self.is_in_map():
                if confirm_timer.reached():
                    break
            else:
                confirm_timer.reset()

        return cleared

    _os_auto_search_enable_timeout = 45

    def _os_auto_search_enable_click(self, button):
        """开启自律寻敌的带预算重试点击。

        装置探测演出、剧情收尾期间游戏可能持续数秒不响应该按钮，
        连续重试是有意行为：与剧情选项处理同法，点击后清空共用点击
        记录，避免被「15 次内同一按钮 ≥12 次」的防连点阈值在快刷
        间隔下约 7 秒就判死；改由 _os_auto_search_enable_timeout 秒
        预算兜底，超时仍未生效才按点击无效上报。

        Args:
            button: AUTO_SEARCH_OS_MAP_OPTION_OFF 或 _OFF_DISABLED。
        """
        if '_os_auto_search_enable_timer' not in self.__dict__:
            self._os_auto_search_enable_timer = Timer(self._os_auto_search_enable_timeout)
        if not self._os_auto_search_enable_timer.started():
            self._os_auto_search_enable_timer.start()
        elif self._os_auto_search_enable_timer.reached():
            self._os_auto_search_enable_timer.clear()
            raise GameTooManyClickError(
                f'[大世界-搜索] 自律寻敌连续点击 {self._os_auto_search_enable_timeout} 秒仍未生效')
        self.device.click(button)
        # 连续重试会累积共用点击记录，点击后清空；卡死检测由上方预算兜底
        self.device.click_record_clear()

    def _os_auto_search_enable_budget_clear(self):
        """确认自律开启、领奖、剧情打断或离开地图时，清零开启自律的重试预算。"""
        timer = self.__dict__.get('_os_auto_search_enable_timer')
        if timer is not None:
            timer.clear()

    _os_auto_search_battle_settle_time = 2


    def _os_auto_search_battle_settle_start(self):
        """记录一场战斗刚刚结束。

        战斗结算返回地图后的短暂时间内，自律寻敌按钮可能仍显示关闭外观
        但游戏尚未完成状态切换，此时点击会把仍在执行的自律寻敌点停。
        """
        if '_os_auto_search_battle_settle_timer' not in self.__dict__:
            self._os_auto_search_battle_settle_timer = Timer(
                self._os_auto_search_battle_settle_time)
        self._os_auto_search_battle_settle_timer.reset()

    def _os_auto_search_battle_settling(self):
        """是否处于战斗结算返回地图后的过渡窗口。"""
        timer = self.__dict__.get('_os_auto_search_battle_settle_timer')
        if timer is None:
            return False
        return not timer.reached()

    def handle_os_auto_search_map_option(self, drop=None, enable: Optional[bool] = True):
        """
        处理大世界自动搜索地图选项。

        Args:
            drop (DropImage): 掉落图像对象。
            enable (bool): True/False，或 None 表示不操作。

        Returns:
            bool: 是否点击了选项。
        """
        fast_farming = effective_task(self.config) in FARMING_TASKS
        if self.match_template_color(AUTO_SEARCH_OS_MAP_OPTION_OFF, offset=(5, 120)):
            if self.info_bar_count() >= 2:
                self.device.screenshot_interval_set()
                self._os_auto_search_enable_budget_clear()
                self.os_auto_search_quit(drop=drop)
                raise CampaignEnd
        if self.match_template_color(AUTO_SEARCH_OS_MAP_OPTION_OFF_DISABLED, offset=(5, 120)):
            if self.info_bar_count() >= 2:
                self.device.screenshot_interval_set()
                self._os_auto_search_enable_budget_clear()
                self.os_auto_search_quit(drop=drop)
                raise CampaignEnd
        if self.appear(AUTO_SEARCH_REWARD, offset=(50, 50)):
            self._os_auto_search_enable_budget_clear()
            self.device.screenshot_interval_set()
            if self.os_auto_search_quit(drop=drop):
                # 当前地图没有更多物品
                raise CampaignEnd
            else:
                # 自动搜索已停止但地图未清除
                return True

        if enable is None:
            pass
        elif enable:
            if self._os_auto_search_battle_settling():
                # 战斗结算刚回到地图，按钮可能还是界面重建的过渡外观；
                # 此期间点击会把仍在执行的自律寻敌关掉，等状态稳定后再处理。
                return False
            collecting = getattr(self, '_collecting_siren_resources', False)
            click_interval = 0.5 if fast_farming and not collecting else 3
            if collecting:
                # 拾取柱子和剧情切回地图时，仍在运行的自律会短暂显示关闭。
                # 首次开启无需等待，之后给游戏留出恢复时间，两种关闭外观共用冷却。
                if (self.appear(STORY_SKIP_3, offset=(20, 20))
                        or not self.is_in_map()
                        or self.match_template_color(AUTO_SEARCH_OS_MAP_OPTION_ON, offset=(5, 120))):
                    for button in (AUTO_SEARCH_OS_MAP_OPTION_OFF, AUTO_SEARCH_OS_MAP_OPTION_OFF_DISABLED):
                        self.get_interval_timer(button, interval=click_interval, renew=True).reset()
                    self._os_auto_search_enable_budget_clear()
                    return False
            else:
                # 剧情对话是模态弹窗，会吞掉对地图按钮的点击，任何任务都需要先处理剧情；
                # 隐秘海域清障等普通路径同样会遇到（2026-12-14 隐秘海域 45 秒点击无生效事故）。
                if self.appear(STORY_SKIP_3, offset=(20, 20)):
                    self._os_auto_search_enable_budget_clear()
                    return False
                # 仅快速刷图任务要求回到地图后再开启自律，普通任务保持原重试行为。
                if fast_farming and not self.is_in_map():
                    self._os_auto_search_enable_budget_clear()
                    return False
            if self.match_template_color(AUTO_SEARCH_OS_MAP_OPTION_OFF,
                                         offset=(5, 120), interval=click_interval):
                self._os_auto_search_enable_click(AUTO_SEARCH_OS_MAP_OPTION_OFF)
                # 两种关闭外观共用重试间隔，避免按钮变灰后在下一帧重复点击。
                self.get_interval_timer(AUTO_SEARCH_OS_MAP_OPTION_OFF_DISABLED,
                                        interval=click_interval, renew=True).reset()
                return True
            # 游戏客户端有时会 bug，AUTO_SEARCH_OS_MAP_OPTION_OFF 灰显但仍可点击
            if self.match_template_color(AUTO_SEARCH_OS_MAP_OPTION_OFF_DISABLED, offset=(5, 120), interval=3):
                self.device.click(AUTO_SEARCH_OS_MAP_OPTION_OFF_DISABLED)
                self.interval_reset(AUTO_SEARCH_OS_MAP_OPTION_OFF)
                return True
        else:
            if self.match_template_color(AUTO_SEARCH_OS_MAP_OPTION_ON, offset=(5, 120), interval=3):
                self.device.click(AUTO_SEARCH_OS_MAP_OPTION_ON)
                return True

        return False

    def handle_os_map_fleet_lock(self, enable=None):
        """
        处理大世界地图舰队锁定。

        Args:
            enable (bool): 默认为 None，使用 Campaign_UseFleetLock 配置。

        Returns:
            bool: 是否切换了锁定状态。
        """
        # 舰队锁定取决于是否在地图上显示，而非地图状态
        # 因为如果已在地图中，则没有地图状态
        if not fleet_lock.appear(main=self):
            logger.info('[大世界处理-事件] 未找到舰队锁定选项')
            return False

        if enable is None:
            enable = self.config.Campaign_UseFleetLock
        state = 'on' if enable else 'off'
        changed = fleet_lock.set(state, main=self)

        return changed
