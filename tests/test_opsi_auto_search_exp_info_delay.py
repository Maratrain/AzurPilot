"""离线验证大世界自动搜索胜利经验结算页的延迟兜底，不连接真实游戏。

背景（上游 5d2e20b8）：自动搜索下 S/A/B 胜利经验结算页由游戏自动推进，
此前首帧识别即点，在截图/网络延迟场景下点击会滞后落到已回到地图的全屏停止自律
遮罩（rtClickStop / auto_fight），触发「当前所选舰队自律寻敌停止」并提前结束本轮
搜索，同时把正常胜利的 auto_search_combat() 返回值误置为 None。

本测试锁住三条契约：
1. 胜利页（S/A/B）在兜底延迟未到时只识别不点击，且返回 False；
2. 胜利页持续停留超过延迟后兜底点击，点击仍走 exp_info_click_interval 节流；
3. 战败页（C/D）不受延迟影响，立即确认。
"""

import ast
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

import numpy as np

from module.base.timer import Timer


COMBAT_PATH = Path(__file__).resolve().parent.parent / 'module' / 'os_combat' / 'combat.py'


def _combat_class() -> ast.ClassDef:
    tree = ast.parse(COMBAT_PATH.read_text(encoding='utf-8-sig'))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == 'Combat':
            return node
    raise AssertionError('未找到 module/os_combat/combat.py 中的 Combat 类')


def _class_int_attr(name: str):
    for statement in _combat_class().body:
        if not isinstance(statement, ast.Assign):
            continue
        for target in statement.targets:
            if isinstance(target, ast.Name) and target.id == name:
                if isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, int):
                    return statement.value.value
    return None


class TestAutoSearchExpInfoDelayDefault(unittest.TestCase):
    """锁住兜底延迟的默认值。"""

    def test_delay_attribute_defined(self):
        value = _class_int_attr('auto_search_exp_info_autoclick_delay')
        self.assertIsNotNone(
            value,
            'Combat.auto_search_exp_info_autoclick_delay 必须在 module/os_combat/combat.py 中定义为整数',
        )

    def test_delay_is_long_enough(self):
        value = _class_int_attr('auto_search_exp_info_autoclick_delay')
        self.assertGreaterEqual(
            value, 5,
            f'auto_search_exp_info_autoclick_delay={value} 过短：不足以让游戏自行推进胜利页，'
            f'点击仍会穿透到已回到地图的自律遮罩',
        )


class TestExpInfoVictoryDelayLogic(unittest.TestCase):
    """验证 handle_auto_search_exp_info 的延迟判定分支。"""

    def _make_combat(self, visible: set, clicks: list):
        """构造一个只暴露被测逻辑的最小 Combat 替身。"""
        from module.os_combat.combat import Combat

        combat = Mock(spec=Combat)
        combat.auto_search_exp_info_autoclick_delay = 10
        combat.exp_info_click_interval = 2

        def _appear(button, *args, **kwargs):
            return getattr(button, 'name', '') in visible

        def _appear_then_click(button, *args, **kwargs):
            if getattr(button, 'name', '') in visible:
                clicks.append(button.name)
                return True
            return False

        combat.appear = _appear
        combat.appear_then_click = _appear_then_click
        combat._clear_battle_status_s_timer = lambda: None
        combat._auto_search_exp_info_timer = lambda: Timer(10, count=1)
        return combat

    def test_victory_page_waits_before_click(self):
        """胜利页在兜底延迟未到时不得点击。"""
        from module.os_combat.combat import Combat

        clicks: list = []
        combat = self._make_combat({'EXP_INFO_S'}, clicks)
        timer = Timer(10, count=1).start()

        result = Combat.handle_auto_search_exp_info(combat, exp_info_timer=timer)

        self.assertFalse(result, '延迟未到时应返回 False')
        self.assertEqual(clicks, [], '延迟未到时不得点击胜利页')

    def test_victory_page_clicks_after_delay(self):
        """胜利页持续停留超过延迟后兜底点击。"""
        from module.os_combat.combat import Combat

        clicks: list = []
        combat = self._make_combat({'EXP_INFO_S'}, clicks)
        # limit=0 + count=0 且已启动，reached() 立即为真，模拟已等待满 10 秒
        timer = Timer(0, count=0).start()
        time.sleep(0.01)

        result = Combat.handle_auto_search_exp_info(combat, exp_info_timer=timer)

        self.assertTrue(result, '延迟已到时应点击并返回 True')
        self.assertEqual(clicks, ['EXP_INFO_S'])

    def test_defeat_page_clicks_immediately(self):
        """战败页（C/D）不受延迟影响，立即确认。"""
        from module.os_combat.combat import Combat

        clicks: list = []
        combat = self._make_combat({'EXP_INFO_D'}, clicks)
        timer = Timer(10, count=1).start()  # 延迟远未到

        result = Combat.handle_auto_search_exp_info(combat, exp_info_timer=timer)

        self.assertTrue(result, '战败页应立即点击')
        self.assertEqual(clicks, ['EXP_INFO_D'], '战败页不得被延迟拦住')

    def test_no_exp_info_page_returns_false(self):
        """没有经验结算页时返回 False 且不点击。"""
        from module.os_combat.combat import Combat

        clicks: list = []
        combat = self._make_combat(set(), clicks)
        timer = Timer(0, count=1).start()

        result = Combat.handle_auto_search_exp_info(combat, exp_info_timer=timer)

        self.assertFalse(result)
        self.assertEqual(clicks, [])


class TestExpInfoThrottlePreserved(unittest.TestCase):
    """锁住本地的 exp_info_click_interval 防连点修复没有被上游覆盖掉。"""

    def test_victory_click_uses_exp_info_interval(self):
        source = COMBAT_PATH.read_text(encoding='utf-8-sig')
        tree = ast.parse(source)
        found = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr == 'appear_then_click'):
                continue
            if not node.args or not isinstance(node.args[0], ast.Name):
                continue
            if 'exp_info' not in node.args[0].id.lower():
                continue
            for keyword in node.keywords:
                if keyword.arg != 'interval':
                    continue
                value = keyword.value
                if isinstance(value, ast.Attribute) and value.attr == 'exp_info_click_interval':
                    found = True
        self.assertTrue(
            found,
            '经验结算点击必须继续使用 exp_info_click_interval；'
            '换成 battle_status_click_interval 在自动搜索路径上恒为 0，等于不节流',
        )


if __name__ == '__main__':
    unittest.main()
