"""统一活动（EventGeneral.UnifiedEvent）一键同步的单元测试。

用例对应上游 wess09/AzurPilot 提交 3b57ad8d2
（feat(event): 在活动通用设置新增统一活动一键同步）的核心逻辑。
上游把同步入口放在 module/api/config_service 的保存接口里，本地没有该层，
对应实现在 config_updater.sync_unified_event（由 WebUI 保存逻辑触发），
因此本测试直接覆盖 sync_unified_event 与 config_update 的统一活动行为。

覆盖点：

- 一键同步：UnifiedEvent 写入所有标准活动任务（Event 系列、GemsFarming、
  ThreeOilLowCost、OperationHandover）；
- OperationHandover 特例：当前选择作战档案活动时不覆盖；
- 候选校验：UnifiedEvent 为 campaign_main 或已结束活动时不同步；
- config_update 回退：UnifiedEvent 无效时首次升级保留已选当期活动，
  无可保留时自动跟随当期最新活动。
"""

import unittest

from module.config.config_updater import (
    UNIFIED_EVENT_PATH,
    ConfigUpdater,
    unified_event_options,
)

CN_PACKAGE = 'bilibili-azurlane-arialos-cn'
# cn 服当前当期活动（随 config_updater 活动窗口更新）
CURRENT_EVENT = 'event_20261216_cn'
# 上一期活动（仍在 Readme 注册，用于构造多活动候选场景）
PREVIOUS_EVENT = 'event_20261022_cn'

UNIFIED_TASKS = (
    'Event', 'Event2', 'Event3', 'EventA', 'EventB', 'EventC', 'EventD', 'EventSp',
    'GemsFarming', 'ThreeOilLowCost', 'OperationHandover',
)


def make_data(unified='campaign_main', **task_events):
    """构造最小实例配置：cn 服务器 + EventGeneral + 各标准活动任务。"""
    data = {
        'Alas': {'Emulator': {'PackageName': CN_PACKAGE}},
        'EventGeneral': {'EventGeneral': {'UnifiedEvent': unified}},
    }
    for task in UNIFIED_TASKS:
        data[task] = {'Campaign': {'Event': task_events.get(task, 'campaign_main')}}
    return data


class UnifiedEventSyncTests(unittest.TestCase):
    """验证 sync_unified_event 的一键同步行为与边界条件。"""

    def setUp(self):
        self.updater = ConfigUpdater()

    def test_sync_writes_unified_to_all_standard_tasks(self):
        data = make_data(unified=CURRENT_EVENT)
        changed = self.updater.sync_unified_event(data)
        self.assertTrue(changed)
        for task in UNIFIED_TASKS:
            with self.subTest(task=task):
                self.assertEqual(data[task]['Campaign']['Event'], CURRENT_EVENT)

    def test_sync_skips_operation_handover_using_war_archives(self):
        """OperationHandover 允许在统一活动之外选择作战档案，不覆盖。"""
        archives_event = 'war_archives_20230817_cn'
        data = make_data(
            unified=CURRENT_EVENT,
            OperationHandover=archives_event,
        )
        changed = self.updater.sync_unified_event(data)
        self.assertTrue(changed)
        self.assertEqual(
            data['OperationHandover']['Campaign']['Event'], archives_event)
        # 其余任务正常同步
        self.assertEqual(data['Event']['Campaign']['Event'], CURRENT_EVENT)

    def test_sync_does_nothing_for_campaign_main(self):
        """UnifiedEvent 仍是默认 campaign_main 时不做任何修改。"""
        data = make_data()
        changed = self.updater.sync_unified_event(data)
        self.assertFalse(changed)
        for task in UNIFIED_TASKS:
            with self.subTest(task=task):
                self.assertEqual(data[task]['Campaign']['Event'], 'campaign_main')

    def test_sync_does_nothing_for_expired_event(self):
        """UnifiedEvent 指向不在候选列表中的已结束活动时跳过同步。"""
        data = make_data(unified='event_20200521_cn')
        changed = self.updater.sync_unified_event(data)
        self.assertFalse(changed)
        self.assertEqual(data['Event']['Campaign']['Event'], 'campaign_main')

    def test_sync_keeps_task_without_candidate(self):
        """统一活动不在某任务候选列表时，只跳过该任务，不影响其他任务。"""
        data = make_data(unified=CURRENT_EVENT)
        # 模拟某任务的候选列表不含统一活动（例如该任务选项未被生成器更新）
        import copy

        args = copy.deepcopy(self.updater.args)
        args['EventD']['Campaign']['Event']['option_cn'] = []
        original_args = self.updater.args
        self.updater.args = args
        try:
            changed = self.updater.sync_unified_event(data)
            self.assertTrue(changed)
            self.assertEqual(data['EventD']['Campaign']['Event'], 'campaign_main')
            self.assertEqual(data['Event']['Campaign']['Event'], CURRENT_EVENT)
        finally:
            self.updater.args = original_args

    def test_unified_event_options_follow_server(self):
        """unified_event_options 按实例包名读取对应服务器的候选列表。"""
        args = {
            'EventGeneral': {'EventGeneral': {'UnifiedEvent': {
                'option_cn': ['event_a_cn'],
                'option_en': ['event_a_en'],
                'option': ['event_a_cn', 'event_a_en'],
            }}}
        }
        data = {'Alas': {'Emulator': {'PackageName': CN_PACKAGE}}}
        self.assertEqual(unified_event_options(data, args), ['event_a_cn'])
        # 国际服包名读取 option_en
        data['Alas']['Emulator']['PackageName'] = 'com.YoStarEN.AzurLane'
        self.assertEqual(unified_event_options(data, args), ['event_a_en'])


class UnifiedEventFallbackTests(unittest.TestCase):
    """验证 config_update 中 UnifiedEvent 候选无效时的回退行为。"""

    def setUp(self):
        self.updater = ConfigUpdater()

    def test_first_upgrade_keeps_existing_event(self):
        """首次升级：UnifiedEvent 为 campaign_main（旧配置无该字段），
        保留用户已选的当期活动作为统一活动。"""
        kept = CURRENT_EVENT
        data = make_data(Event=kept)
        new = self.updater.config_update(data)
        unified = new['EventGeneral']['EventGeneral']['UnifiedEvent']
        # 用户已选活动在统一候选中，应被保留
        self.assertEqual(unified, kept)

    def test_expired_unified_follows_latest_event(self):
        """UnifiedEvent 指向已结束活动时，自动跟随当期最新活动。"""
        data = make_data(
            unified='event_20200521_cn',
            Event='campaign_main',
        )
        new = self.updater.config_update(data)
        unified = new['EventGeneral']['EventGeneral']['UnifiedEvent']
        self.assertIn(unified, unified_event_options(new, self.updater.args))
        self.assertNotEqual(unified, 'event_20200521_cn')
        # 已结束活动被刷新为候选中的活动
        self.assertEqual(new['Event']['Campaign']['Event'], unified)

    def test_synced_event_follows_unified_when_expired(self):
        """任务活动过期时优先跟随统一活动，而非候选列表第一项。"""
        # 用 mock 构造多活动候选的稳定场景，不随真实活动窗口漂移
        import copy

        args = copy.deepcopy(self.updater.args)
        both_events = [CURRENT_EVENT, PREVIOUS_EVENT]
        args['EventGeneral']['EventGeneral']['UnifiedEvent']['option_cn'] = both_events
        args['Event']['Campaign']['Event']['option_cn'] = both_events
        original_args = self.updater.args
        self.updater.args = args
        try:
            data = make_data(
                unified=PREVIOUS_EVENT,
                Event='event_20200521_cn',  # 已结束，触发刷新
            )
            new = self.updater.config_update(data)
            self.assertEqual(new['Event']['Campaign']['Event'], PREVIOUS_EVENT)
            self.assertEqual(
                new['EventGeneral']['EventGeneral']['UnifiedEvent'], PREVIOUS_EVENT)
        finally:
            self.updater.args = original_args


if __name__ == '__main__':
    unittest.main()
