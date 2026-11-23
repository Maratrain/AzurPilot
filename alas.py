import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace

import inflection
from cached_property import cached_property

import module.config.server as server_config
from module.base.decorator import del_cached_property
from module.base.ssh import clear_ssh_host_key
from module.config.config import AzurLaneConfig, TaskEnd
from module.config.deep import deep_get, deep_set
from module.config.time_source import now as current_time
from module.config.utils import (
    DEFAULT_CONFIG_NAME,
    ensure_time,
    filepath_i18n,
    filepath_config,
    get_server_last_update,
    get_server_next_update,
    read_file,
)
from module.exception import *
from module.handler.task_failure_protection import PROTECTION_EXEMPT_TASKS
from module.logger import logger
from module.notify import handle_notify, notify_webui


# 看门狗配置
# 守护线程每 N 秒检查一次任务运行状态；任务执行期间若超过配置的
# 超时时间，则判定任务逻辑死循环，强制杀死模拟器进程以中断任务。
# 看门狗仅在任务执行阶段（self.run() 期间）激活，空闲等待（wait_until、
# 服务器维护检查）期间自动暂停，避免误触发。
WATCHDOG_CHECK_INTERVAL = 30
# 单个任务最长运行时间（分钟），仅作为配置读取失败的兜底默认值
# 实际值从配置 Error.WatchdogTaskTimeout 读取，0 表示禁用
WATCHDOG_TASK_TIMEOUT_DEFAULT = 120
# 模拟器 stop/start 单次操作的硬超时秒数。
# 必须覆盖 PlatformWindows.emulator_start() 的完整预算，一次调用最多：
#   关闭 30 + 深度清场 90（关全部实例≤60 + 等进程退出≤30） + 等实例真正关闭 60
#   + 启动监视 300（阶梯上限） = 480 秒
# 普通路径没有深度清场那 90 秒（实测 390 秒封顶），但按最坏情况取。
# 取 600 秒：宁可慢，也不能在模拟器正在启动时放弃——超时被放弃的
# worker 线程仍会继续对模拟器执行关/开操作，是历史上"模拟器永远起不来"
# 的根因（原值 120 秒 < 内层 180 秒监视超时，必然超时、必然残留）。
# 残留线程由 PlatformWindows 的启停互斥锁兜底：它结束之前，任何新的
# 启停操作都会抛 EmulatorOpBusy 被跳过，不会再打断正在进行的启动。
RESTART_EMULATOR_OP_TIMEOUT = 600

DAILY_SUMMARY_CHECK_INTERVAL = 1

# 游戏维护期间关闭模拟器时，查询服务器状态的间隔（秒）。
# 开服时间只能靠轮询发现，间隔越短发现越早，请求也越频繁。
MAINTENANCE_POLL_SECONDS = 60
# 关着模拟器等开服的最长时长（小时）：超过就放弃关闭等待，交回调度器处理，
# 避免服务器状态接口异常导致模拟器整夜不开。
MAINTENANCE_MAX_WAIT_HOURS = 24


# 缓存 i18n 任务名查找
_i18n_task_names = None
def _get_task_display_name(task_command):
    """从 i18n 获取任务的本地化显示名，找不到则返回英文名"""
    global _i18n_task_names
    if _i18n_task_names is None:
        _i18n_task_names = {}
        try:
            # 优先使用 deploy.yaml 中配置的语言，否则默认 zh-CN
            deploy_cfg = read_file('./config/deploy.yaml')
            lang = 'zh-CN'
            if isinstance(deploy_cfg, dict):
                lang = deploy_cfg.get('Language', 'zh-CN')
        except Exception:
            lang = 'zh-CN'

        try:
            i18n_file = filepath_i18n(lang)
            if os.path.exists(i18n_file):
                with open(i18n_file, encoding='utf-8') as f:
                    data = json.load(f)
                _i18n_task_names = {
                    k: v.get('name', k)
                    for k, v in data.get('Task', {}).items()
                }
        except Exception:
            pass
    return _i18n_task_names.get(task_command, task_command)




class AzurLaneAutoScript:
    stop_event: threading.Event = None

    def __init__(self, config_name=DEFAULT_CONFIG_NAME):
        logger.hr('Start', level=0)
        self.config_name = config_name
        # 跳过启动后的第一次 Restart 任务
        self.is_first_task = True
        # 任务失败计数器，key 为任务名，value 为连续失败次数
        self.failure_record = {}
        # 连续卡死/游戏退出/ADB 离线计数，用于判断是否需要重启模拟器
        self.consecutive_game_stuck = 0
        self.consecutive_game_not_running = 0
        self.consecutive_adb_offline = 0
        # 未预期异常连续计数，先重启游戏，连续多次才重启模拟器
        self.consecutive_unexpected_error = 0
        # ScriptError 连续计数，达到阈值后退出（代码 bug 重试无意义）
        self.script_error_count = 0
        # 上次计划重启模拟器的时间戳
        self.last_emulator_restart_time = time.monotonic()
        # 最近一次任务执行的错误原因（异常类名），供任务失败保护使用
        self._last_task_error: str | None = None
        # 任务失败保护跟踪器：跟踪任务失败记录，失败过多时自动关闭任务
        from module.handler.task_failure_protection import TaskFailureTracker
        self.failure_tracker = TaskFailureTracker(config_name)
        # 因失败保护被自动关闭的任务集合（配置持久化之外的运行时双保险）
        self._disabled_tasks_by_protection: set = set()
        # 渠道服悬浮球会话标志：调度器启动/游戏重启后仅处理一次
        self._channel_float_done = False
        # 看门狗状态
        self._watchdog_stop = threading.Event()
        self._watchdog_active = False  # 仅在任务执行期间激活
        self._watchdog_thread = None
        self._watchdog_task_start = 0.0  # 当前任务开始时间（monotonic）
        self._watchdog_task_name = ''    # 当前任务名
        # 日报关闭时不创建线程同步原语、服务或数据库；所有对象均在启用后按需创建。
        self._daily_summary_enabled = False
        self._daily_summary_service = None
        self._daily_summary_stop = None
        self._daily_summary_thread = None
        self._daily_summary_settings_mtime = None
        self._daily_summary_settings = None

    def _get_daily_summary_service(self):
        """惰性获取实例级日报服务，避免普通运行引入额外 I/O。"""
        if getattr(self, '_daily_summary_service', None) is None:
            from module.statistics.daily_summary import DailySummaryService

            self._daily_summary_service = DailySummaryService(self.config_name)
        return self._daily_summary_service

    @staticmethod
    def _daily_summary_settings_from_config(config):
        """从主线程已加载的配置创建日报专用只读快照。"""
        return SimpleNamespace(
            DailySummary_Enable=bool(
                getattr(config, 'DailySummary_Enable', False)
            ),
            DailySummary_TriggerTime=getattr(
                config, 'DailySummary_TriggerTime', '20:00'
            ),
            Emulator_PackageName=getattr(
                config, 'Emulator_PackageName', 'auto'
            ),
            Emulator_ServerName=getattr(
                config, 'Emulator_ServerName', 'disabled'
            ),
            Error_LlmApiKey=getattr(config, 'Error_LlmApiKey', ''),
            Error_LlmApiBase=getattr(config, 'Error_LlmApiBase', ''),
            Error_LlmModel=getattr(config, 'Error_LlmModel', ''),
            Error_OnePushConfig=getattr(config, 'Error_OnePushConfig', ''),
        )

    @staticmethod
    def _daily_summary_settings_from_data(data):
        """仅从配置文件数据创建日报快照，不访问调度器配置对象。"""
        alas = data.get('Alas') if isinstance(data, dict) else None
        if not isinstance(alas, dict):
            alas = {}

        def read(group, key, default):
            values = alas.get(group)
            return values.get(key, default) if isinstance(values, dict) else default

        return SimpleNamespace(
            DailySummary_Enable=bool(read('DailySummary', 'Enable', False)),
            DailySummary_TriggerTime=read('DailySummary', 'TriggerTime', '20:00'),
            Emulator_PackageName=read('Emulator', 'PackageName', 'auto'),
            Emulator_ServerName=read('Emulator', 'ServerName', 'disabled'),
            Error_LlmApiKey=read('Error', 'LlmApiKey', ''),
            Error_LlmApiBase=read('Error', 'LlmApiBase', ''),
            Error_LlmModel=read('Error', 'LlmModel', ''),
            Error_OnePushConfig=read('Error', 'OnePushConfig', ''),
        )

    def _check_daily_summary(self, config=None):
        """检查日报，不连接设备，也不影响调度器主流程。"""
        try:
            if config is None:
                config = self._get_daily_summary_settings()
            if not bool(getattr(config, 'DailySummary_Enable', False)):
                return
            current_server = (
                server_config.server if 'device' in self.__dict__ else None
            )
            self._get_daily_summary_service().check_due(
                config,
                current_server=current_server,
                now=current_time(),
            )
        except Exception as error:
            logger.warning(f'[日报] 调度检查失败，已忽略: {type(error).__name__}')

    def _get_daily_summary_settings(self):
        """读取最新日报设置，不重载正在执行任务的完整配置对象。"""
        try:
            config_path = filepath_config(self.config_name)
            modified_at = os.stat(config_path).st_mtime_ns
        except OSError:
            return self._daily_summary_settings or self._daily_summary_settings_from_data({})

        if (
            self._daily_summary_settings is not None
            and self._daily_summary_settings_mtime == modified_at
        ):
            return self._daily_summary_settings

        try:
            with open(config_path, encoding='utf-8') as file:
                data = json.load(file)
        except (OSError, json.JSONDecodeError):
            logger.warning('[日报] 读取最新配置失败，继续使用日报配置快照')
            return self._daily_summary_settings or self._daily_summary_settings_from_data({})

        self._daily_summary_settings = self._daily_summary_settings_from_data(data)
        self._daily_summary_settings_mtime = modified_at
        return self._daily_summary_settings

    def _daily_summary_loop(self):
        """独立检查日报时间，避免长任务或服务器等待错过触发时刻。"""
        stop_event = self._daily_summary_stop
        if stop_event is None:
            return
        try:
            while not stop_event.is_set():
                config = self._get_daily_summary_settings()
                if not bool(getattr(config, 'DailySummary_Enable', False)):
                    self._daily_summary_enabled = False
                    logger.info('[日报] 功能已关闭，停止独立定时检查')
                    return
                self._check_daily_summary(config)
                stop_event.wait(DAILY_SUMMARY_CHECK_INTERVAL)
        finally:
            if self._daily_summary_thread is threading.current_thread():
                self._daily_summary_stop = None
                self._daily_summary_thread = None

    def _start_daily_summary_scheduler(self, config=None):
        """启动不依赖游戏任务的日报定时检查线程。"""
        # 只使用调用方已经持有的配置；绝不通过 self.config 触发懒加载。
        if config is None or not bool(
            getattr(config, 'DailySummary_Enable', False)
        ):
            return False
        if (
            self._daily_summary_thread is not None
            and self._daily_summary_thread.is_alive()
        ):
            return True
        settings = self._daily_summary_settings_from_config(config)
        try:
            settings_mtime = os.stat(
                filepath_config(self.config_name)
            ).st_mtime_ns
        except OSError:
            settings_mtime = None

        # 在线程启动前由主线程完成服务初始化，避免定时线程和任务线程同时创建服务。
        try:
            self._get_daily_summary_service()
        except Exception as error:
            logger.warning(f'[日报] 初始化失败，未启动定时检查: {type(error).__name__}')
            return False

        stop_event = threading.Event()
        thread = threading.Thread(
            target=self._daily_summary_loop,
            daemon=True,
            name=f'daily-summary-scheduler-{self.config_name}',
        )
        self._daily_summary_settings = settings
        self._daily_summary_settings_mtime = settings_mtime
        self._daily_summary_stop = stop_event
        self._daily_summary_thread = thread
        self._daily_summary_enabled = True
        try:
            thread.start()
        except Exception as error:
            self._daily_summary_enabled = False
            self._daily_summary_stop = None
            self._daily_summary_thread = None
            logger.warning(f'[日报] 定时检查启动失败: {type(error).__name__}')
            return False
        logger.info('[日报] 独立定时检查已启动')
        return True

    def _stop_daily_summary_scheduler(self):
        """停止日报定时检查线程。"""
        stop_event = self._daily_summary_stop
        thread = self._daily_summary_thread
        if stop_event is None and thread is None:
            return False
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._daily_summary_enabled = False
        self._daily_summary_stop = None
        self._daily_summary_thread = None
        logger.info('[日报] 独立定时检查已停止')
        return True

    def _record_daily_summary_task_start(self, task: str):
        """为启用日报的实例记录任务开始，不向调度器传播存储错误。"""
        if not self._daily_summary_enabled:
            return None
        try:
            return self._get_daily_summary_service().store.record_task_start(
                self.config_name, task, current_time()
            )
        except Exception as error:
            logger.warning(f'[日报] 记录任务开始失败，已忽略: {type(error).__name__}')
            return None

    def _record_daily_summary_task_finish(
        self, run_id, success, started_at: datetime
    ):
        """记录任务结果；日报存储异常不能改变既有错误恢复逻辑。"""
        if run_id is None:
            return
        try:
            if success is True:
                status = 'success'
            elif success == 'recoverable':
                status = 'recoverable'
            else:
                status = 'failed'
            finished_at = current_time()
            duration = max(0.0, (finished_at - started_at).total_seconds())
            self._get_daily_summary_service().store.record_task_finish(
                self.config_name, run_id, finished_at, status, duration
            )
        except Exception as error:
            logger.warning(f'[日报] 记录任务结果失败，已忽略: {type(error).__name__}')

    def _deep_restart_enabled(self):
        """判断本次模拟器重启是否改用「深度重启」。

        配置 EmulatorManagement.DeepRestartAfterFailures：模拟器连续重启失败
        达到该次数后，此后每次重启都改为深度重启——结束 MuMu 全部进程
        （含后台服务与虚拟机）再重新启动。

        这是设备较差、反复重启都起不来时的最后一招逃生口，实测并不能省内存，
        所以默认 0（禁用），需要的人自己开。

        只在 MuMu12 上生效：其它模拟器没有这套进程模型，会忽略该标志。

        Returns:
            bool: True 表示本次使用深度重启。
        """
        try:
            threshold = int(self.config.EmulatorManagement_DeepRestartAfterFailures)
        except (TypeError, ValueError, AttributeError):
            return False
        if threshold <= 0:
            return False
        return self.consecutive_adb_offline >= threshold

    def _try_restart_emulator(self):
        """
        尝试重启模拟器。

        需要启用 AdbOfflineRestart 且未超过重试上限。
        优先使用已缓存的 device 对象，否则根据平台回退创建新实例。

        Returns:
            bool: 重启成功返回 True，无法重启返回 False。
        """
        self.consecutive_adb_offline += 1
        limit = int(self.config.Error_AdbOfflineThreshold)
        logger.warning(f'[Alas] EmulatorNotRunningError: 连续次数 {self.consecutive_adb_offline}/{limit}')

        if self.consecutive_adb_offline > limit:
            logger.error_context(
                title='模拟器自动重启次数已达上限',
                reason=f'模拟器连续离线次数已超过配置限制 {limit} 次。',
                impact='本次自动恢复停止，任务将进入失败处理。',
                action='手动确认模拟器是否运行、ADB 是否可用，再重新启动 AzurPilot。',
                level=50,
            )
            return False

        logger.hr('[Alas] 正在重启模拟器', level=1)
        try:
            # 优先使用已缓存的设备对象
            device = self.__dict__.get('device', None)
            if device is None:
                # connect=False 避免在模拟器离线时先建立 ADB 连接。
                from module.device.platform import Platform
                device = Platform(self.config, connect=False)

            # 连续失败够多次就改用深度重启（结束 MuMu 全部进程）
            deep = self._deep_restart_enabled()
            if deep:
                logger.warning(
                    f'[Alas] 连续重启失败 {self.consecutive_adb_offline} 次，'
                    f'本次改用深度重启（结束 MuMu 全部进程）'
                )

            logger.info('[Alas] 正在停止模拟器...')
            self._emulator_op_with_timeout(
                device.emulator_stop,
                timeout=RESTART_EMULATOR_OP_TIMEOUT,
                operation_name='模拟器停止',
            )
            time.sleep(5)
            logger.info('[Alas] 正在启动模拟器...')
            started = self._emulator_op_with_timeout(
                # consecutive_adb_offline 在函数开头已 +1，减 1 得到"本次之前
                # 已经连续失败过几次"；平台据此选取启动监视的等待时长，
                # 连续失败越多等得越久（60 → 90 → 120 → 180 → 300 秒），
                # 重启成功后该计数归零、等待时间随之回到 60 秒
                partial(
                    device.emulator_start,
                    deep=deep,
                    failures=max(0, self.consecutive_adb_offline - 1),
                ),
                timeout=RESTART_EMULATOR_OP_TIMEOUT,
                operation_name='模拟器启动',
            )
            logger.info('[Alas] 模拟器重启完成')

            # 清除 device 缓存，下次访问时重新建立连接
            if 'device' in self.__dict__:
                self.device.release_resource()
                del_cached_property(self, 'device')
            # 重启成功即刻归零：主循环只在任务完整成功时归零、'recoverable' 路径不归，
            # 而本函数超限即放弃，不归零会让自动重启累计 3 次离线后永久停摆。
            # 只认平台显式返回的 False 为起不来（SSH 等平台成功时返回 None，不能算失败）
            if started is not False:
                # 新的模拟器会话不沿用重启前的离线或游戏退出计数。
                self.consecutive_adb_offline = 0
                self.consecutive_game_not_running = 0
            return True
        except EmulatorOpBusy as e:
            # 上一轮的重启操作还在后台跑（很可能正在冷启动模拟器）。
            # 此时既不能停也不能再启——那会把正在进行的启动打断，正是
            # "模拟器窗口一直卡在加载、永远起不来"的成因。放弃本轮即可，
            # 后台那次操作结束后，下一轮调度自然会接手。
            logger.warning(f'[Alas] 上一轮模拟器重启仍在进行，放弃本轮重启：{e}')
            return False
        except Exception as e:
            logger.exception_context(
                title='重启模拟器失败',
                exc=e,
                impact='模拟器仍可能处于离线状态，当前任务无法恢复。',
                action='检查模拟器进程权限、ADB 服务和模拟器管理配置。',
            )
            return False

    def _emulator_op_with_timeout(self, func, *, timeout, operation_name):
        """带硬超时执行模拟器启停操作，防止恢复流程本身卡死。

        emulator_stop / emulator_start 底层调用 subprocess（taskkill /
        ldconsole / MuMuManager 等），正常情况下秒级完成。但若模拟器进程
        僵死或子进程管理卡住，调用可能长时间不返回。此方法在独立 daemon
        线程中执行操作，超时后抛出 TimeoutError，由外层 try/except 捕获
        并返回 False，调度器会退避重试。

        并发保护由 PlatformWindows 的启停互斥锁负责（emulator_op_exclusive）：
        超时被放弃的 worker 线程仍在真实地关闭/启动模拟器，锁由它一直持有
        到操作真正结束，因此后续任何启停请求都会抛 EmulatorOpBusy 被跳过，
        不会出现"一个线程刚发出启动命令、另一个线程随即 shutdown"的踩踏。

        Args:
            func: 无参数的可调用对象。
            timeout (int | float): 超时秒数。
            operation_name (str): 操作名称，用于日志。

        Raises:
            EmulatorOpBusy: 已有启停操作在进行（由平台层抛出），本次被跳过。
            TimeoutError: 操作超时。
            Exception: 操作本身抛出的异常会被原样向上抛出。
        """
        result = [None]
        exception = [None]

        def worker():
            try:
                result[0] = func()
            except BaseException as e:
                exception[0] = e

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(timeout=timeout)

        if thread.is_alive():
            logger.critical(
                f'[Alas] {operation_name} 超过 {timeout}s 未完成，'
                f'放弃等待（操作线程仍在后台运行并持有模拟器启停锁，'
                f'下一轮恢复会主动跳过，直到它结束）'
            )
            raise TimeoutError(
                f'{operation_name} 超过 {timeout}s 未完成'
            )

        if exception[0] is not None:
            raise exception[0]
        return result[0]

    def _start_watchdog(self):
        """启动看门狗守护线程。

        以下任一条件满足时启动：
        1. Error.WatchdogEnable 为 True（任务超时检测）
        2. EmulatorManagement.ScheduledEmulatorRestart 和 ForceScheduledRestart
           都为 True（强制定时重启）

        启动后各检测由对应子开关单独控制。
        """
        # 检查是否需要启动看门狗
        try:
            master_enable = bool(self.config.Error_WatchdogEnable)
        except Exception:
            master_enable = False
        try:
            force_restart = (
                bool(self.config.EmulatorManagement_ScheduledEmulatorRestart)
                and bool(self.config.EmulatorManagement_ForceScheduledRestart)
            )
        except Exception:
            force_restart = False

        if not master_enable and not force_restart:
            logger.info('[Alas][看门狗] 无需启动看门狗（总开关和强制定时重启均未开启）')
            return

        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            logger.warning('[Alas][看门狗] 看门狗已在运行，跳过启动')
            return
        self._watchdog_stop.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, daemon=True, name='alas-watchdog'
        )
        self._watchdog_thread.start()
        logger.info(
            f'[Alas][看门狗] 看门狗已启动'
            f'（任务超时: {master_enable}, 强制定时重启: {force_restart}）'
        )

    def _stop_watchdog(self):
        """停止看门狗守护线程。"""
        self._watchdog_stop.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=5)
            self._watchdog_thread = None
        logger.info('[Alas][看门狗] 看门狗已停止')

    def _watchdog_loop(self):
        """看门狗主循环：检测任务运行时间超时和强制定时重启。

        看门狗在 _start_watchdog 判断是否启动（任一检测开启即启动）。
        各检测由对应开关单独控制：

        1. 任务运行时间超时：Error.WatchdogEnable + Error.WatchdogTaskEnable
           单个任务运行超过配置的 WatchdogTaskTimeout 分钟
           → 任务逻辑死循环（如 story_skip 不断点击但剧情无法跳过）
           此时日志仍在更新，但任务无法自然退出
        2. 强制定时重启：EmulatorManagement.ScheduledEmulatorRestart +
           EmulatorManagement.ForceScheduledRestart
           到达重启间隔且当前为非敏感任务，强制重启模拟器

        恢复方式：强制杀死模拟器进程，使主线程的下次 I/O 调用失败并抛出
        异常，触发正常的异常恢复流程。
        """
        while not self._watchdog_stop.wait(WATCHDOG_CHECK_INTERVAL):
            if not self._watchdog_active:
                continue

            # 检查 1：强制定时重启（非敏感任务时强制中断）
            # 需要 ScheduledEmulatorRestart 和 ForceScheduledRestart 都为 True
            try:
                scheduled = bool(self.config.EmulatorManagement_ScheduledEmulatorRestart)
                force = bool(self.config.EmulatorManagement_ForceScheduledRestart)
            except Exception:
                scheduled = False
                force = False
            if scheduled and force and self._watchdog_task_name:
                # 检查当前任务是否为敏感任务
                task_name_camelize = inflection.camelize(self._watchdog_task_name)
                try:
                    sensitive = self.config.cross_get(
                        keys=f'{task_name_camelize}.Scheduler.Sensitive', default=False
                    )
                except Exception:
                    sensitive = False
                if not sensitive:
                    # 检查是否到了重启间隔
                    try:
                        interval = int(self.config.EmulatorManagement_RestartIntervalHours)
                    except Exception:
                        interval = 4
                    elapsed_hours = (time.monotonic() - self.last_emulator_restart_time) / 3600
                    if elapsed_hours >= interval:
                        logger.critical(
                            f'[Alas][看门狗] 模拟器已运行 {elapsed_hours:.1f} 小时'
                            f'（超过 {interval} 小时），开启强制定时重启，'
                            f'当前任务 `{self._watchdog_task_name}` 为非敏感任务，'
                            f'强制杀死模拟器进程以中断任务'
                        )
                        self._watchdog_recover(
                            elapsed_hours * 3600,
                            reason='force_scheduled_restart',
                            task_name=self._watchdog_task_name,
                        )
                        continue

            # 检查 2：任务运行时间超时（逻辑死循环）
            # 需要 WatchdogEnable 和 WatchdogTaskEnable 都为 True
            # 即使日志在更新，如果任务运行时间过长，说明陷入了无法
            # 自然退出的循环（如 GameTooManyClickError 被 click_record_clear
            # 绕过、地图寻路死循环等），需强制中断
            try:
                task_enable = bool(self.config.Error_WatchdogTaskEnable)
            except Exception:
                task_enable = False
            if task_enable and self._watchdog_task_start > 0:
                # 从配置读取超时阈值（分钟），0 表示禁用
                try:
                    timeout_min = int(self.config.Error_WatchdogTaskTimeout)
                except Exception:
                    timeout_min = WATCHDOG_TASK_TIMEOUT_DEFAULT
                if timeout_min > 0:
                    elapsed_task = time.monotonic() - self._watchdog_task_start
                    if elapsed_task > timeout_min * 60:
                        self._watchdog_recover(
                            elapsed_task,
                            reason='task_timeout',
                            task_name=self._watchdog_task_name,
                        )

    def _watchdog_recover(self, elapsed, reason='task_timeout', task_name=''):
        """看门狗恢复动作：强制杀死模拟器进程以中断任务。

        任务陷入逻辑死循环（如 story_skip 不断点击但剧情无法跳过），
        日志仍在更新但任务无法自然退出。杀死模拟器进程会同时杀死
        atx-agent，使主线程的下次 I/O 调用因连接断开而失败并抛出异常，
        触发正常的异常恢复流程
        （EmulatorNotRunningError → _try_restart_emulator + task_call('Restart')）。

        emulator_stop() 本身也可能卡住（如 psutil 遍历缓慢或 subprocess
        不返回），因此用 _emulator_op_with_timeout 包装，超时后放弃本轮
        恢复，等待下一个阈值周期重试。

        Args:
            elapsed (float): 已经过的秒数。
            reason (str): 触发原因，当前仅支持 'task_timeout'。
            task_name (str): 当前任务名。
        """
        if reason == 'task_timeout':
            try:
                timeout_min = int(self.config.Error_WatchdogTaskTimeout)
            except Exception:
                timeout_min = WATCHDOG_TASK_TIMEOUT_DEFAULT
            logger.critical(
                f'[Alas][看门狗] 任务 `{task_name}` 已运行 {int(elapsed)} 秒'
                f'（超过 {timeout_min} 分钟），判定逻辑死循环，'
                f'强制杀死模拟器进程以中断任务'
            )
        elif reason == 'force_scheduled_restart':
            logger.critical(
                f'[Alas][看门狗] 任务 `{task_name}` 执行期间触发强制定时重启，'
                f'强制杀死模拟器进程以中断任务'
            )
            # 更新重启时间戳，避免恢复后立即重复触发
            self.last_emulator_restart_time = time.monotonic()
        else:
            logger.critical(
                f'[Alas][看门狗] 检测到异常（reason={reason}），'
                f'强制杀死模拟器进程以中断任务'
            )

        try:
            from module.device.platform import Platform
            platform = Platform(self.config, connect=False)
            self._emulator_op_with_timeout(
                platform.emulator_stop,
                timeout=RESTART_EMULATOR_OP_TIMEOUT,
                operation_name='[看门狗] 强制停止模拟器',
            )
            logger.info(
                '[Alas][看门狗] 已强制停止模拟器，主线程的下次 I/O 调用将失败并触发恢复'
            )
        except EmulatorOpBusy as e:
            logger.warning(
                f'[Alas][看门狗] 上一轮模拟器重启仍在进行，本次不再插手：{e}'
            )
        except TimeoutError:
            logger.warning(
                '[Alas][看门狗] 强制停止模拟器超时，等待下个周期重试'
            )
        except Exception as e:
            logger.warning(f'[Alas][看门狗] 强制停止模拟器失败: {e}')

    def _start_emulator_after_long_wait(self):
        """
        长时间等待关闭模拟器后，显式启动模拟器。

        这是省资源功能的正常恢复路径，不受 ADB 离线重启开关和次数限制。

        Returns:
            bool: 启动成功返回 True，失败返回 False。
        """
        logger.hr('[Alas] 长时间等待后启动模拟器', level=1)
        try:
            from module.device.platform import Platform

            platform = Platform(self.config, connect=False)
            if platform.emulator_instance is None:
                logger.warning('[Alas] 未找到模拟器实例，无法在长时间等待后启动模拟器')
                return False

            if self._emulator_op_with_timeout(
                platform.emulator_start,
                timeout=RESTART_EMULATOR_OP_TIMEOUT,
                operation_name='长时间等待后启动模拟器',
            ):
                logger.info('[Alas] 长时间等待后模拟器启动完成')
                if 'device' in self.__dict__:
                    self.device.release_resource()
                    del_cached_property(self, 'device')
                return True

            logger.warning('[Alas] 长时间等待后启动模拟器失败，继续调度恢复流程')
            return False
        except EmulatorOpBusy as e:
            # 与 _try_restart_emulator 同理：已有启停操作在跑时不要插队，
            # 否则会打断对方正在进行的冷启动
            logger.warning(f'[Alas] 已有模拟器启停操作在进行，跳过本次启动：{e}')
            return False
        except Exception as e:
            logger.warning(f'[Alas] 长时间等待后启动模拟器失败，继续调度恢复流程: {e}')
            return False

    def _log_poll_error_once(self, error):
        """维护等待中的轮询失败只提示一次，之后降级为 debug。

        维护通常持续几个小时，接口或网络抽风时会每轮都失败；每次都打
        WARNING 会把日志区刷满，而"仍在等"这件事本身没有变化。

        Args:
            error (Exception): 本次轮询抛出的异常。
        """
        if not getattr(self, '_poll_error_reported', False):
            logger.warning(f'[Alas] 服务器状态查询失败，继续等待开服: {error}')
            self._poll_error_reported = True
        else:
            logger.debug(f'[Alas] 服务器状态查询仍然失败: {error}')

    def _close_emulator_for_maintenance(self, checker):
        """服务器维护中时关闭模拟器，关着轮询到开服。

        背景：维护期间游戏登录不了，旧逻辑是模拟器一直开着、用 HTTP 轮询
        服务器状态（ServerChecker），开服后 task_call('Restart')。模拟器白占
        几个小时内存和 CPU。开启 Optimization.CloseEmulatorDuringMaintenance
        后改为：先关模拟器，再关着轮询（查询走 HTTP，不需要模拟器），开服后
        交给 Restart 拉起并登录。

        只处理本地可管理的模拟器实例：远程设备（无线 ADB / SSH）没有可关闭的
        进程，直接返回 False 走原有等待逻辑。

        Args:
            checker (ServerChecker): 服务器状态检查器。

        Returns:
            bool: True 表示本次确实关闭过模拟器且服务器已恢复可用，调用方必须
                调用 task_call('Restart') 把模拟器拉起来；False 表示没有关闭，
                调用方按原有逻辑 wait_until_available()。
        """
        if not getattr(self.config, 'Optimization_CloseEmulatorDuringMaintenance', False):
            return False
        if checker.is_available():
            return False
        if 'device' not in self.__dict__:
            # 设备还没初始化，说明模拟器本来就没在跑，没有可关的东西
            return False
        try:
            emulator_instance = self.device.emulator_instance
        except Exception as e:
            logger.warning(f'[Alas] 维护期间读取模拟器实例失败，按常规等待: {e}')
            return False
        if emulator_instance is None:
            logger.info('[Alas] 远程设备没有可关闭的本地模拟器实例，按常规等待维护结束')
            return False

        from module.base.resource import release_resources

        logger.hr('[Alas] 游戏维护中，关闭模拟器等待开服', level=1)
        release_resources()
        self.device.release_during_wait()
        try:
            stopped = bool(self.device.emulator_stop())
        except Exception as e:
            logger.warning(f'[Alas] 维护期间关闭模拟器失败，按常规等待: {e}')
            stopped = False
        # 关成功必须丢掉设备缓存，否则后续代码会拿着断开的连接继续操作；
        # 关失败也要丢，下次访问会重建。
        del_cached_property(self, 'device')
        if not stopped:
            logger.warning('[Alas] 维护期间关闭模拟器失败，保持模拟器运行继续等待')
            return False

        logger.info(
            f'[Alas] 已关闭模拟器，每 {MAINTENANCE_POLL_SECONDS} 秒查询一次服务器状态，'
            '开服后自动启动'
        )
        started_at = time.monotonic()
        self._poll_error_reported = False
        while True:
            # 整个轮询体都必须兜住异常：等待期间任何一处抛出去，都会落到调度器
            # 的全局异常处理、把已经关掉的模拟器丢在"已关闭"状态里跑飞。
            # 查询失败只提示一次，后续降级 debug，免得维护期间刷屏。
            try:
                if checker.is_available():
                    logger.info('[Alas] 服务器已开服，准备启动模拟器')
                    return True
            except Exception as poll_error:
                self._log_poll_error_once(poll_error)
            if self.stop_event is not None and self.stop_event.is_set():
                logger.info('[Alas] 检测到更新事件，停止维护等待（模拟器保持关闭）')
                return True
            if time.monotonic() - started_at > MAINTENANCE_MAX_WAIT_HOURS * 3600:
                logger.warning(
                    f'[Alas] 关闭模拟器等待已超过 {MAINTENANCE_MAX_WAIT_HOURS} 小时仍未开服，'
                    '放弃关闭等待，交回调度器处理'
                )
                return True
            if self.stop_event is not None:
                self.stop_event.wait(MAINTENANCE_POLL_SECONDS)
            else:
                time.sleep(MAINTENANCE_POLL_SECONDS)
            try:
                checker.check_now()
            except Exception as poll_error:
                self._log_poll_error_once(poll_error)

    def _long_wait_close_emulator_minutes(self):
        """读取「长时间等待时关闭模拟器」的等待阈值（分钟）。

        配置项 Optimization.CloseEmulatorLongWaitMinutes 是自由填写的输入框，
        前端校验只在 GUI 生效，因此这里做兜底：读不到、非数字、小于 1 一律
        回落到默认 180 分钟（即改造前硬编码的 3 小时），避免脏配置把模拟器
        关得过于频繁或永不关闭。

        Returns:
            int: 触发关闭模拟器所需的等待时长，单位分钟。
        """
        try:
            minutes = int(
                getattr(self.config, 'Optimization_CloseEmulatorLongWaitMinutes', 180)
            )
        except (TypeError, ValueError):
            return 180
        return minutes if minutes >= 1 else 180

    @cached_property
    def config(self):
        try:
            config = AzurLaneConfig(config_name=self.config_name)
            return config
        except RequestHumanTakeover:
            logger.error_context(
                title='配置初始化需要人工介入',
                reason='配置加载或配置校验未通过，自动修复无法继续。',
                impact='调度器无法启动。',
                action='检查配置文件和最近一次错误堆栈，修正配置后重新启动。',
                level=50,
            )
            exit(1)
        except Exception as e:
            logger.exception_context(
                title='配置初始化失败', exc=e,
                impact='调度器无法启动。',
                action='检查 config 目录中的配置格式、参数名称和文件权限。',
                level=50,
            )
            exit(1)

    @cached_property
    def device(self):
        try:
            from module.device.device import Device
            device = Device(config=self.config)
            return device
        except RequestHumanTakeover:
            logger.error_context(
                title='设备初始化需要人工介入',
                reason='设备连接或设备参数校验未通过，自动修复无法继续。',
                impact='调度器无法控制模拟器。',
                action='确认模拟器已启动、ADB 可用且分辨率为 1280x720，然后重新启动。',
                level=50,
            )
            exit(1)
        except EmulatorNotRunningError:
            # 设备侧恢复失败不是配置错误：原样上抛，由调度循环退避重试。
            # 历史缺陷（cq81 2026-10-26）：这里被下方 except Exception 抓住后
            # 走 exit(1)，模拟器恢复失败一次就杀死整个调度进程，停机 3.5 小时。
            # 恢复失败本属设备侧问题，7x24 场景下必须靠退避重试自愈。
            raise
        except Exception as e:
            logger.exception_context(
                title='设备初始化失败', exc=e,
                impact='调度器无法控制模拟器。',
                action='检查模拟器、ADB 连接和当前截图/控制方案配置。',
                level=50,
            )
            exit(1)

    @property
    def checker(self):
        """构造服务器状态检查器；查询失败降级为「未知状态」，不终止调度。

        检查器只用于回答「服务器是否在维护」，属于辅助信息：网络抖动、API
        超时、代理不可达都会让构造期的那次查询抛异常。这类失败并不影响挂机
        本身，绝不能像历史实现那样 exit(1) 杀掉整个调度进程（一次纯网络抖动
        即可触发）。

        实现说明：不用 @cached_property，因为它会在函数返回后无条件写缓存
        （连 None 一起缓存），网络恢复后也不会重建，降级会变成永久失效。
        这里用显式缓存，只在构造成功时写入。
        """
        from module.server_checker import ServerChecker

        cached = self.__dict__.get('_checker_instance')
        if cached is not None:
            return cached
        try:
            instance = ServerChecker(server=self.config.Emulator_ServerName)
        except Exception as e:
            logger.warning(
                f'[服务器检查] 初始化失败，本次跳过服务器状态检查（不影响挂机）: {e}'
            )
            return None
        self.__dict__['_checker_instance'] = instance
        return instance

    def _check_sensitive_exit(self, command, error):
        """
        检查当前任务是否为敏感任务，如果是则直接退出。

        敏感任务出错时不做任何重启或恢复，完全停止 Alas 运行。

        Args:
            command (str): 任务方法名（下划线形式，如 opsi_cross_month）。
            error (Exception): 触发的异常对象。

        Returns:
            bool: True 表示已退出（不会返回），False 表示非敏感任务，继续原有逻辑。
        """
        task_name = inflection.camelize(command)
        sensitive = self.config.cross_get(
            keys=f'{task_name}.Scheduler.Sensitive', default=False
        )
        if not sensitive:
            return False

        logger.error_context(
            title=f'敏感任务失败，禁止自动重启（{task_name}）',
            reason=f'任务抛出了 {type(error).__name__}，且该任务被配置为重启敏感任务。',
            impact='为避免状态或数据损坏，AzurPilot 将停止运行。',
            action='查看错误现场并手动确认游戏状态；修复配置或根因后再启动。',
            exc=error,
            level=50,
        )
        handle_notify(
            self.config.Error_OnePushConfig,
            title=f"AzurPilot <{self.config_name}> 敏感任务出错",
            content=f"<{self.config_name}> 敏感任务 `{task_name}` 出错，AzurPilot 已停止运行\n{error}",
        )
        notify_webui(
            self.config_name,
            title=f"敏感任务 {task_name} 出错喵！AzurPilot 已停止喵！",
            content=f"因为 {task_name} 是敏感任务，出错后不会重启喵~\n{error}",
        )
        exit(1)

    def _check_task_failure_protection(self, task: str, success) -> bool:
        """检查并执行任务失败保护。

        当用户启用了 ``TaskFailureProtection`` 时，在时间窗口内同一错误原因
        累计达到阈值则自动关闭该任务（设置 ``Scheduler.Enable = False``），
        并生成通知供 WebUI 弹窗展示，避免任务失败过多导致频繁重启。

        Args:
            task: 任务名称（如 ``Main``）。
            success: ``run()`` 的返回值（True / False / 'recoverable'）。

        Returns:
            如果任务被自动关闭返回 True，否则返回 False。
        """
        try:
            if not self.config.TaskFailureProtection_Enable:
                return False
        except Exception:
            return False

        # 任务成功时不记录失败
        if success == True:
            return False

        # 获取错误原因
        reason = self._last_task_error or 'UnknownError'

        max_failures = int(self.config.TaskFailureProtection_MaxFailures)
        time_window = int(self.config.TaskFailureProtection_TimeWindowHours)

        # 定期清理过期记录
        self.failure_tracker.cleanup_old_failures(time_window)

        # 记录本次失败
        count = self.failure_tracker.record_failure(task, reason)

        # 系统恢复关键任务豁免自动关闭（如 Restart）：Restart 是所有恢复路径
        # 的基石（游戏未运行/卡死/异常均依赖 task_call('Restart')），且 GUI 中
        # 该开关设计上不可关闭，一旦被自动关闭，游戏永远无法启动且用户无恢复
        # 手段。此类任务失败达到 3 次时由调度器的连续失败退出逻辑终止程序，
        # 请求人工介入。
        if task in PROTECTION_EXEMPT_TASKS:
            logger.warning(
                f'[Alas] 任务 `{task}` 是系统恢复关键任务，失败保护不会自动关闭它'
                f'（当前累计 {count}/{max_failures} 次）'
            )
            return False

        # 检查是否达到阈值
        if self.failure_tracker.should_disable_task(task, reason, max_failures, time_window):
            logger.warning(
                f'[Alas] 任务失败保护触发：任务 `{task}` 因 `{reason}` '
                f'在 {time_window} 小时内失败 {count}/{max_failures} 次，'
                f'正在自动关闭该任务'
            )

            # 关闭任务：设置 Scheduler.Enable = False
            self.config.modified[f'{task}.Scheduler.Enable'] = False
            self.config.save()

            # 加入运行时禁用列表，即使配置持久化未生效也确保不再调度该任务
            self._disabled_tasks_by_protection.add(task)

            # 生成通知
            self.failure_tracker.add_notification(task, reason, count)

            # 推送通知（仅当 PushNotify 开启时发送）
            try:
                push_enabled = self.config.TaskFailureProtection_PushNotify
            except Exception:
                push_enabled = False

            task_display = _get_task_display_name(task)

            # 汇总所有未读通知，构造暂停任务列表
            all_unread = self.failure_tracker.get_unread_notifications()
            paused_tasks = [
                _get_task_display_name(n.get('task', ''))
                for n in all_unread
            ]
            paused_count = len(paused_tasks)
            paused_list = '、'.join(paused_tasks)

            title = (
                f"[AzurPilot] <{self.config_name}> {paused_count} 个任务已自动关闭"
                if paused_count > 1
                else f"[AzurPilot] <{self.config_name}> 1 个任务已自动关闭"
            )

            if push_enabled:
                content = (
                    f"<{self.config_name}> 本次任务 {task_display} 因 {reason} "
                    f"连续失败 {count} 次已自动关闭。\n\n"
                    f"当前共暂停 {paused_count} 个任务：{paused_list}\n\n"
                    f"请检查各任务配置后重新启用。"
                )
                handle_notify(
                    self.config.Error_OnePushConfig,
                    title=title,
                    content=content,
                )

            notify_webui(
                self.config_name,
                title=title,
                content=f"当前共暂停 {paused_count} 个任务：{paused_list}",
            )

            # 重置该任务的失败计数器，避免下次启用后立即触发
            deep_set(self.failure_record, keys=task, value=0)
            self._last_task_error = None
            return True

        return False

    def handle_channel_float(self):
        """处理渠道服（4399）启动悬浮球（每个会话仅一次）。

        调度器启动或游戏重启后的首个主界面回合中检测并处理悬浮球；
        处理后本会话不再重复检查，直至调度器重启或游戏再次重启。
        """
        from module.handler.channel_float import ChannelFloatHandler

        if ChannelFloatHandler(self.config, self.device).run():
            self._channel_float_done = True

    def run(self, command, skip_first_screenshot=False):
        """
        执行指定任务命令，捕获异常并决定后续行为。

        根据异常类型自动判断：重启游戏、重启模拟器、请求人工介入或直接终止。
        敏感任务出错时直接停止，不做任何重启。

        任务执行前会进行一次截图（除非 skip_first_screenshot=True）。

        Args:
            command (str): 任务方法名（驼峰转下划线后的形式）。
            skip_first_screenshot (bool): 是否跳过执行前的首次截图。

        Returns:
            bool | str:
                True — 任务成功完成。
                False — 不可恢复的失败，计入连续失败限制。
                'recoverable' — 可恢复的失败，不计入连续失败限制。
        """
        try:
            if not skip_first_screenshot:
                self.device.screenshot()
            # 游戏重启后悬浮球会再次显示，重置会话标志
            if command == 'Restart':
                logger.info('[Alas] 游戏重启，重置渠道服悬浮球处理状态')
                self._channel_float_done = False
            # 渠道服悬浮球：调度器启动/游戏重启后仅处理一次（主界面时）
            if not self._channel_float_done:
                self.handle_channel_float()
            self.__getattribute__(command)()
            self._last_task_error = None
            return True
        except TaskEnd:
            self._last_task_error = None
            return True
        except GameNotRunningError as e:
            self._last_task_error = 'GameNotRunningError'
            # 游戏未运行先重启游戏；反复退出说明仅重启游戏未能恢复环境
            logger.error_context(
                title='游戏进程未运行',
                reason='任务执行前未检测到碧蓝航线游戏进程。',
                impact='当前任务跳过，调度器将自动安排 Restart 任务。',
                action='通常无需处理；若反复发生，请检查游戏包名、模拟器状态和登录流程。',
                exc=e,
                level=30,
                # 预期恢复路径仅保留异常摘要，避免堆栈淹没后续重启日志。
                with_traceback=False,
            )
            self._check_sensitive_exit(command, e)
            if self.config.Error_GameStuckRestart:
                self.consecutive_game_not_running += 1
                limit = int(self.config.Error_GameStuckThreshold)
                logger.warning(
                    f'[Alas] GameNotRunningError: '
                    f'{self.consecutive_game_not_running}/{limit}'
                )
                if self.consecutive_game_not_running >= limit:
                    logger.warning('[Alas] 游戏反复退出，正在重启模拟器恢复运行环境...')
                    # 游戏尚未恢复运行，不能据此认定当前业务任务故障。
                    if self._try_restart_emulator():
                        self.consecutive_game_not_running = 0
            handle_notify(
                self.config.Error_OnePushConfig,
                title=f"AzurPilot <{self.config_name}> 警告",
                content=f"<{self.config_name}> 游戏未运行 - 将自动重启游戏",
            )
            notify_webui(
                self.config_name,
                title=f" <{self.config_name}> 发出了警告喵！",
                content=f"<{self.config_name}> 游戏未运行喵 将自动重启游戏喵~",
            )
            self.config.task_call('Restart')
            return 'recoverable'
        except (GameStuckError, GameTooManyClickError) as e:
            # 服务器维护时，游戏会停在维护公告／登录后的空白页不动：画面持续静止、
            # 点什么都推进不了，和"真卡死"长得一模一样。判定卡死之前先查一次
            # 服务器状态，确认是维护就直接按维护处理——不要走卡死流程（那会白等
            # 几分钟、推一条"游戏卡住"的告警、再白白重启一次游戏）。
            checker = self.checker
            in_maintenance = False
            if checker is not None:
                # 状态查询本身可能因网络抖动抛异常（ServerChecker.check_now 对
                # 非 ScriptError 会原样外抛）。查不到就当"不是维护"，走原有卡死
                # 流程，绝不因为一次探测失败把卡死处理变成新的崩溃。
                try:
                    checker.check_now()
                    in_maintenance = not checker.is_available()
                except Exception as probe_error:
                    logger.warning(f'[Alas] 卡死判定前查询服务器状态失败，按普通卡死处理: {probe_error}')
                    in_maintenance = False
            if in_maintenance:
                logger.warning('[Alas] 画面无法推进，但服务器正在维护，按维护处理而不是卡死')
                self._last_task_error = 'ServerMaintenance'
                if self._close_emulator_for_maintenance(checker):
                    self.last_emulator_restart_time = time.monotonic()
                else:
                    # 开关关闭／远程设备／关闭失败：就地关开着等开服，
                    # 也不要反复重启游戏
                    checker.wait_until_available()
                self.config.task_call('Restart')
                return 'recoverable'

            self._last_task_error = type(e).__name__
            # 游戏卡住或点击过多，尝试重启游戏；连续卡死则重启模拟器
            logger.error_context(
                title='游戏状态无法推进',
                reason='截图状态在限定时间内没有变化，或同一按钮被连续点击过多。',
                impact='当前任务已中断，将尝试重启游戏；重复发生时会重启模拟器。',
                action='确认模拟器没有被手动操作，检查截图方案、游戏分辨率和资源版本。',
                exc=e,
            )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)

            if self.config.Error_GameStuckRestart:
                self.consecutive_game_stuck += 1
                limit = int(self.config.Error_GameStuckThreshold)
                logger.warning(f'[Alas] GameStuckError: {self.consecutive_game_stuck}/{limit}')
                if self.consecutive_game_stuck >= limit:
                    logger.warning('[Alas] 游戏卡住次数过多，正在重启模拟器...')
                    if self._try_restart_emulator():
                        self.consecutive_game_stuck = 0
                        self.config.task_call('Restart')
                        return 'recoverable'

            logger.warning(f'[Alas] 游戏卡住，{self.device.package} 将在10秒后重启')
            logger.warning('[Alas] 如果您正在手动操作，请停止 AzurPilot')
            handle_notify(
                self.config.Error_OnePushConfig,
                title=f"AzurPilot <{self.config_name}> 警告",
                content=f"<{self.config_name}> 游戏卡住 - 将自动重启游戏",
            )
            notify_webui(
                self.config_name,
                title=f"<{self.config_name}> 发出了警告喵！",
                content=f"<{self.config_name}> 游戏卡住 将自动重启游戏喵~",
            )
            self.config.task_call('Restart')
            self.device.sleep(10)
            return 'recoverable'
        except GameBugError as e:
            self._last_task_error = 'GameBugError'
            # 游戏客户端 bug，重启游戏修复
            logger.error_context(
                title='游戏客户端发生异常',
                reason='检测到碧蓝航线客户端的异常状态。',
                impact='当前任务已中断，正在重启游戏尝试恢复。',
                action='等待自动重启；若反复出现，请更新游戏和 AzurPilot，并保留错误现场。',
                exc=e,
            )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)
            logger.warning('[Alas] 碧蓝航线游戏客户端发生错误，AzurPilot 无法处理')
            logger.warning(f'[Alas] 正在重启 {self.device.package} 以修复问题')
            handle_notify(
                self.config.Error_OnePushConfig,
                title=f"AzurPilot <{self.config_name}> 警告",
                content=f"<{self.config_name}> 游戏客户端错误 - 将自动重启游戏",
            )
            notify_webui(
                self.config_name,
                title=f"<{self.config_name}> 发出了警告喵！",
                content=f"<{self.config_name}> 游戏客户端错误 将自动重启游戏喵~",
            )
            self.config.task_call('Restart')
            self.device.sleep(10)
            return 'recoverable'
        except GamePageUnknownError as e:
            self._last_task_error = 'GamePageUnknownError'
            logger.info('[Alas] 游戏服务器可能正在维护或网络连接中断，正在检查服务器状态')
            # 检查器可能因网络问题降级为 None：此时「是否维护」无法判断，
            # 按「不可判定」处理，走下面的等待分支，绝不因查不到状态而终止进程。
            checker = self.checker
            if checker is not None:
                checker.check_now()
            if checker is not None and checker.is_available():
                logger.error_context(
                    title='无法识别游戏页面',
                    reason='服务器可用，但当前截图不符合任何已知游戏页面。',
                    impact='无法安全继续任务，调度器即将终止。',
                    action='确认游戏版本、服务器和分辨率；若更新后出现，请更新 AzurPilot 资源。',
                    exc=e,
                    level=50,
                )
                self.save_error_scene()
                handle_notify(
                    self.config.Error_OnePushConfig,
                    title=f"AzurPilot <{self.config_name}> 崩溃",
                    content=f"<{self.config_name}> GamePageUnknownError",
                )
                notify_webui(
                    self.config_name,
                    title=f"出大问题了喵！{self.config_name} 崩溃了喵！",
                    content=f"因为 GamePageUnknownError 喵！",
                )
                exit(1)
            else:
                if checker is not None and self._close_emulator_for_maintenance(checker):
                    # 维护期间关掉模拟器并等到了开服：交给 Restart 重新拉起并登录。
                    # 服务器维护属于可自动恢复的情况，不计入任务失败次数。
                    self.last_emulator_restart_time = time.monotonic()
                    self.config.task_call('Restart')
                    return 'recoverable'
                if checker is not None:
                    checker.wait_until_available()
                return False
        except ScriptError as e:
            self._last_task_error = 'ScriptError'
            logger.exception_context(
                title='任务脚本执行失败', exc=e,
                impact='当前任务无法继续，调度器将终止并保留错误现场。',
                action='根据堆栈定位脚本错误；如果是新版本回归，请提交错误日志和截图。',
                level=50,
            )
            self.save_error_scene()
            handle_notify(
                self.config.Error_OnePushConfig,
                title=f"AzurPilot <{self.config_name}> 崩溃",
                content=f"<{self.config_name}> ScriptError",
            )
            notify_webui(
                self.config_name,
                title=f"出大问题了喵！{self.config_name}崩溃了喵！",
                content=f"因为 ScriptError 喵！",
            )
            raise
        except EmulatorNotRunningError as e:
            self._last_task_error = 'EmulatorNotRunningError'
            # 模拟器离线或死机，尝试自动重启
            logger.error_context(
                title='模拟器连接中断',
                reason='任务执行期间无法访问模拟器或 ADB 设备。',
                impact='当前任务中断，系统将按配置尝试重启模拟器。',
                action='确认模拟器进程和 ADB 服务正常；连续失败时检查端口、代理和模拟器保活设置。',
                exc=e,
            )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)
            if self._try_restart_emulator():
                # 重启成功，调度 Restart 任务恢复游戏
                self.config.task_call('Restart')
                handle_notify(
                    self.config.Error_OnePushConfig,
                    title=f"AzurPilot <{self.config_name}> 警告",
                    content=f"<{self.config_name}> 模拟器离线 - 已自动重启模拟器",
                )
                notify_webui(
                    self.config_name,
                    title=f"{self.config_name} 出了点小问题喵~",
                    content=f"模拟器离线喵 所以重启了喵",
                )
                return 'recoverable'
            else:
                # 重启失败或未启用自动重启，终止程序
                logger.error_context(
                    title='模拟器无法自动恢复',
                    reason='模拟器离线重启失败或已达到自动重启次数限制。',
                    impact='调度器将终止，任务不会继续执行。',
                    action='手动启动模拟器并确认 ADB 可见，再重新启动 AzurPilot。',
                    level=50,
                )
                handle_notify(
                    self.config.Error_OnePushConfig,
                    title=f"AzurPilot <{self.config_name}> 崩溃",
                    content=f"<{self.config_name}> EmulatorNotRunningError",
                )
                notify_webui(
                    self.config_name,
                    title=f"出大问题了喵！{self.config_name}崩溃了喵！",
                    content=f"因为 模拟器出问题了 喵！",
                )
                exit(1)
        except RequestHumanTakeover:
            self._last_task_error = 'RequestHumanTakeover'
            logger.error_context(
                title='任务需要人工介入',
                reason='当前状态无法由自动化流程安全判断或修复。',
                impact='调度器将终止，避免继续执行造成误操作。',
                action='查看错误现场和堆栈，按日志中的具体建议处理后重新启动。',
                level=50,
            )
            self.save_error_scene()
            handle_notify(
                self.config.Error_OnePushConfig,
                title=f"AzurPilot <{self.config_name}> 崩溃",
                content=f"<{self.config_name}> RequestHumanTakeover",
            )
            notify_webui(
                self.config_name,
                title=f"出大问题了喵！{self.config_name}崩溃了喵！",
                content=f"因为 需要人工介入 喵！",
            )
            exit(1)
        except AutoSearchSetError as e:
            self._last_task_error = 'AutoSearchSetError'
            logger.error_context(
                title='自动搜索设置失败',
                reason='无法将游戏切换到所需的自动搜索状态。',
                impact='当前任务无法安全继续，调度器将终止。',
                action='检查编队、关卡限制和游戏页面；确认后手动设置自动搜索并重新启动。',
                exc=e,
                level=50,
            )
            self.save_error_scene()
            exit(1)
        except Exception as e:
            self._last_task_error = type(e).__name__
            # 未预期异常，先重启游戏，连续多次失败才重启模拟器
            logger.exception_context(
                title=f'任务执行发生未处理异常（{command}）', exc=e,
                impact='当前任务无法确认执行结果，调度器将保留现场并终止。',
                action='查看错误现场中的 log.txt、截图和完整堆栈，确认是否需要更新资源或提交问题。',
                level=50,
            )
            self.save_error_scene()
            self._check_sensitive_exit(command, e)

            self.consecutive_unexpected_error += 1
            limit = int(self.config.Error_GameStuckThreshold)
            if self.consecutive_unexpected_error >= limit:
                # 连续多次未预期异常，说明重启游戏无法解决，重启模拟器
                logger.warning(
                    f'[Alas] 未处理异常连续 {self.consecutive_unexpected_error}/{limit} 次，'
                    f'重启模拟器恢复'
                )
                self._try_restart_emulator()
                self.consecutive_unexpected_error = 0
            else:
                # 首次或前几次异常，先尝试重启游戏（较轻的恢复）
                logger.warning(
                    f'[Alas] 未处理异常 {self.consecutive_unexpected_error}/{limit} 次，'
                    f'先尝试重启游戏恢复'
                )
            self.config.task_call('Restart')
            handle_notify(
                self.config.Error_OnePushConfig,
                title=f"AzurPilot <{self.config_name}> 崩溃",
                content=f"<{self.config_name}> 发生异常",
            )
            notify_webui(
                self.config_name,
                title=f"出大问题了喵！{self.config_name}崩溃了喵！",
                content=f"因为 发生异常 喵！",
            )
            raise

    def cleanup_error_logs(self, folder_path):
        """
        按过期天数清理错误现场目录。

        过期条目按「错误日志 - 过期错误日志处理方式」归置：直接删除、
        拷贝备份（``bak/<时间戳>/``）或压缩备份
        （``bak/<日期范围>_<实例名>.zip``，格式由「压缩格式」决定）。
        ``bak`` 目录不参与扫描，不会被重复处理。

        Args:
            folder_path (str): 错误日志根目录，即 ``./log/error/<实例名>``。

        Returns:
            int: 处理的现场目录数量。
        """
        from module.base import archive

        days = archive.read_days(
            self.config, 'Error_SaveErrorRetentionDays', default=0)
        if days <= 0 or not os.path.isdir(folder_path):
            return 0

        now = time.time()
        deadline = days * 86400
        expired = []
        for name in os.listdir(folder_path):
            if name == 'bak':
                continue
            folder = os.path.join(folder_path, name)
            if not os.path.isdir(folder):
                continue
            try:
                older = now - os.path.getmtime(folder) >= deadline
            except OSError:
                continue
            if older:
                expired.append(folder)

        if not expired:
            return 0

        method = archive.read_method(
            self.config, 'Error_SaveErrorBackUpMethod', default='zip')
        zip_method = archive.read_zip_method(
            self.config, 'Error_SaveErrorZipMethod', default='zip')
        handled = archive.expire(
            expired, os.path.join(folder_path, 'bak'), method, zip_method,
            self.config_name)

        if handled:
            logger.info(
                f'[Alas] 已处理 {handled} 个超过 {days} 天的错误日志'
                f'（{method}），备份目录 log/error/{self.config_name}/bak')
        return handled

    def save_error_log(self):
        """
        保存错误现场：最近截图和日志文件到 ./log/error/<config-name>/<timestamp>/。

        同时触发 LLM 错误分析（如果启用）。
        """
        import pathlib
        from module.base.utils import save_image
        from module.handler.sensitive_info import (handle_sensitive_image,
                                                   handle_sensitive_logs)
                                                   
        # LLM 错误分析放在最前面，避免后续截图保存时二次崩溃导致分析未执行
        try:
            if hasattr(self, 'config') and getattr(self.config, 'Error_LlmAnalysis', False):
                from module.llm import analyze_exception
                import sys
                _, exc_value, _ = sys.exc_info()
                if exc_value is not None:
                    analyze_exception(self.config, exc_value)
        except Exception as e:
            logger.exception_context(
                title='LLM 错误分析失败',
                exc=e,
                impact='不影响任务恢复，但本次错误不会生成 LLM 分析结果。',
                action='检查 LLM API 配置、网络和配额；直接根据错误现场排查。',
                level=30,
            )

        if getattr(self.config, 'Error_SaveError', False):
            config_folder = pathlib.Path(f"./log/error/{self.config_name}")
            folder = config_folder.joinpath(str(int(time.time() * 1000)))
            folder.mkdir(parents=True, exist_ok=True)
            logger.warning(f'[Alas] 保存错误日志: {folder}')

            try:
                # 只在已经初始化了设备时才尝试保存截图，避免按需初始化时二次崩溃
                if 'device' in self.__dict__:
                    for data in self.device.screenshot_deque:
                        image_time = datetime.strftime(data['time'], '%Y-%m-%d_%H-%M-%S-%f')
                        image = handle_sensitive_image(data['image'])
                        save_image(image, f'{folder}/{image_time}.png')
            except Exception as e:
                logger.error(f"[Alas] 保存错误截图失败: {e}")

            try:
                with open(logger.log_file, 'r', encoding='utf-8') as f:
                    lines = f.readlines()
                    start = 0
                    for index, line in enumerate(lines):
                        line = line.strip(' \r\t\n')
                        if re.match('^═{15,}$', line):
                            start = index
                    lines = lines[start - 2:]
                    lines = handle_sensitive_logs(lines)
                with open(f'{folder}/log.txt', 'w', encoding='utf-8') as f:
                    f.writelines(lines)
            except Exception as e:
                logger.error(f"[Alas] 保存错误日志失败: {e}")
                
            self.cleanup_error_logs(config_folder)

    def save_error_scene(self):
        """保存错误现场并标记本次任务已落盘。

        与 save_error_log 的区别：额外设置 _error_scene_saved 标记，供
        调度器循环判断同一异常是否已保存过，避免错误现场重复落盘、
        完整堆栈在运行日志里重复倾倒。

        调用方均位于异常处理分支中，本方法自身不再向外抛出异常。
        """
        try:
            self.save_error_log()
            self._error_scene_saved = True
        except Exception as e:
            logger.error(f'[Alas] 保存错误现场失败: {e}')

    def restart(self):
        from module.handler.login import LoginHandler
        if self.delay_due_restart():
            # 延迟期间不计为失败，正常返回成功
            return True
        try:
            LoginHandler(self.config, device=self.device).app_restart()
        except Exception:
            # app_restart 异常时清理延迟标记，避免 PrivateQuarters 等模块
            # 误判仍在延迟窗口内而推迟执行
            self.restart_delay_until = None
            raise
        else:
            # 重启成功后清除延迟标记
            self.restart_delay_until = None
            self.delay_next_restart()

    def restart_random_delay_minutes(self):
        """获取每日重启的随机延后分钟数。"""
        random_delay = getattr(self.config, 'Restart_RandomDelay', 0)
        if isinstance(random_delay, list) and len(random_delay) == 2:
            random_delay = tuple(random_delay)
        try:
            delay = int(ensure_time(random_delay, n=1, precision=0))
        except (TypeError, ValueError):
            logger.warning(f'[Alas] 无效的重启随机延后设置: {random_delay}, 使用 0 分钟')
            delay = 0

        return max(delay, 0)

    def delay_due_restart(self):
        """把已排在服务器刷新整点的每日重启改排到随机延后时间。"""
        current = self.config.Scheduler_NextRun
        if not isinstance(current, datetime):
            return False

        last_update = get_server_last_update(self.config.Scheduler_ServerUpdate).replace(microsecond=0)
        if current.replace(microsecond=0) != last_update:
            return False

        delay = self.restart_random_delay_minutes()
        if delay <= 0:
            return False

        next_run = last_update + timedelta(minutes=delay)
        if next_run <= current_time().replace(microsecond=0):
            logger.info(f'[Alas] 每日重启随机延后 {delay} 分钟已到达，继续重启')
            return False

        logger.info(f'[Alas] 每日重启命中服务器刷新时间，随机延后 {delay} 分钟至 {next_run}')
        self.config.task_delay(target=next_run)
        return True

    def delay_next_restart(self):
        """将下一次每日重启延后到服务器刷新后的随机时间。"""
        delay = self.restart_random_delay_minutes()
        next_run = get_server_next_update(self.config.Scheduler_ServerUpdate) + timedelta(minutes=delay)
        if delay:
            logger.info(f'[Alas] 每日重启随机延后 {delay} 分钟')
        self.config.task_delay(target=next_run)

    def start(self):
        from module.handler.login import LoginHandler
        LoginHandler(self.config, device=self.device).app_start()

    def goto_main(self):
        from module.handler.login import LoginHandler
        from module.ui.ui import UI
        if self.device.app_is_running():
            logger.info('[Alas] 应用已在运行，前往主页面')
            UI(self.config, device=self.device).ui_goto_main()
        else:
            logger.info('[Alas] 应用未运行，启动应用并前往主页面')
            LoginHandler(self.config, device=self.device).app_start()
            UI(self.config, device=self.device).ui_goto_main()

    def research(self):
        from module.research.research import RewardResearch
        RewardResearch(config=self.config, device=self.device).run()

    def commission(self):
        from module.commission.commission import RewardCommission
        RewardCommission(config=self.config, device=self.device).run()

    def tactical(self):
        from module.tactical.tactical_class import RewardTacticalClass
        RewardTacticalClass(config=self.config, device=self.device).run()

    def dorm(self):
        from module.dorm.dorm import RewardDorm
        RewardDorm(config=self.config, device=self.device).run()

    def meowfficer(self):
        from module.meowfficer.meowfficer import RewardMeowfficer
        RewardMeowfficer(config=self.config, device=self.device).run()

    def guild(self):
        from module.guild.guild_reward import RewardGuild
        RewardGuild(config=self.config, device=self.device).run()

    def reward(self):
        from module.reward.reward import Reward
        Reward(config=self.config, device=self.device).run()

    def secretary(self):
        from module.secretary.secretary import Secretary
        Secretary(config=self.config, device=self.device).run()

    def awaken(self):
        from module.awaken.awaken import Awaken
        Awaken(config=self.config, device=self.device).run()

    def shop_frequent(self):
        from module.shop.shop_reward import RewardShop
        RewardShop(config=self.config, device=self.device).run_frequent()

    def shop_once(self):
        from module.shop.shop_reward import RewardShop
        RewardShop(config=self.config, device=self.device).run_once()

    def event_shop(self):
        from module.shop_event.shop_event import EventShop
        EventShop(config=self.config, device=self.device).run()

    def shipyard(self):
        from module.shipyard.shipyard_reward import RewardShipyard
        RewardShipyard(config=self.config, device=self.device).run()

    def gacha(self):
        from module.gacha.gacha_reward import RewardGacha
        RewardGacha(config=self.config, device=self.device).run()

    def freebies(self):
        from module.freebies.freebies import Freebies
        Freebies(config=self.config, device=self.device).run()

    def minigame(self):
        from module.minigame.minigame import Minigame
        Minigame(config=self.config, device=self.device).run()

    def private_quarters(self):
        from module.private_quarters.private_quarters import PrivateQuarters
        PrivateQuarters(config=self.config, device=self.device).run()

    def island(self):
        from module.island.island import Island
        Island(config=self.config, device=self.device).run()

    def island_mine_forest(self):
        from module.island.island_mine_forest import IslandMineForest
        IslandMineForest(config=self.config, device=self.device).run()

    def island_farm(self):
        from module.island.island_farm import IslandFarm
        IslandFarm(config=self.config, device=self.device).run()

    def island_rancher(self):
        from module.island.island_rancher import IslandRancher
        IslandRancher(config=self.config, device=self.device).run()

    def island_fishery(self):
        from module.island.island_fishery import IslandFishery
        IslandFishery(config=self.config, device=self.device).run()

    def island_grill(self):
        from module.island.island_grill import IslandGrill
        IslandGrill(config=self.config, device=self.device).run()

    def island_teahouse(self):
        from module.island.island_teahouse import IslandTeahouse
        IslandTeahouse(config=self.config, device=self.device).run()

    def island_restaurant(self):
        from module.island.island_restaurant import IslandRestaurant
        IslandRestaurant(config=self.config, device=self.device).run()

    def island_juu_coffee(self):
        from module.island.island_juu_coffee import IslandJuuCoffee
        IslandJuuCoffee(config=self.config, device=self.device).run()

    def island_juu_eatery(self):
        from module.island.island_juu_eatery import IslandJuuEatery
        IslandJuuEatery(config=self.config, device=self.device).run()

    def island_daily_gather(self):
        from module.island.island_daily_gather import IslandDailyGather
        IslandDailyGather(config=self.config, device=self.device).run()

    def island_manufacture(self):
        from module.island.island_manufacture import IslandManufacture
        IslandManufacture(config=self.config, device=self.device).run()

    def island_air_drop(self):
        from module.island.island_air_drop import IslandAirDrop
        IslandAirDrop(config=self.config, device=self.device).run()

    def island_cargo_preparation(self):
        from module.island.island_cargo_preparation import IslandCargoPreparation
        IslandCargoPreparation(config=self.config, device=self.device).run()

    def island_business(self):
        from module.island.island_business import IslandBusiness
        IslandBusiness(config=self.config, device=self.device).run()

    def island_daily_order(self):
        from module.island.island_daily_order import IslandDailyOrder
        IslandDailyOrder(config=self.config, device=self.device).run()

    def island_daily_interact(self):
        from module.island.island_daily_interact import IslandDailyInteract
        IslandDailyInteract(config=self.config, device=self.device).run()

    def island_pearl_sell(self):
        from module.island.island_pearl_sell import IslandPearlSell
        IslandPearlSell(config=self.config, device=self.device).run()

    def daily(self):
        from module.daily.daily import Daily
        Daily(config=self.config, device=self.device).run()

    def limit_challenge(self):
        from module.limit_challenge.limit_challenge import LimitChallenge
        LimitChallenge(config=self.config, device=self.device).run()

    def hard(self):
        from module.hard.hard import CampaignHard
        CampaignHard(config=self.config, device=self.device).run()

    def operation_handover(self):
        from module.handover.handover import OperationHandover
        OperationHandover(config=self.config, device=self.device).run()

    def exercise(self):
        from module.exercise.exercise import Exercise
        Exercise(config=self.config, device=self.device).run()

    def sos(self):
        from module.sos.sos import CampaignSos
        CampaignSos(config=self.config, device=self.device).run()

    def war_archives(self):
        from module.war_archives.war_archives import CampaignWarArchives
        CampaignWarArchives(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def raid_daily(self):
        from module.raid.daily import RaidDaily
        RaidDaily(config=self.config, device=self.device).run()

    def event_a(self):
        from module.event.campaign_abcd import CampaignABCD
        CampaignABCD(config=self.config, device=self.device).run()

    def event_b(self):
        from module.event.campaign_abcd import CampaignABCD
        CampaignABCD(config=self.config, device=self.device).run()

    def event_c(self):
        from module.event.campaign_abcd import CampaignABCD
        CampaignABCD(config=self.config, device=self.device).run()

    def event_d(self):
        from module.event.campaign_abcd import CampaignABCD
        CampaignABCD(config=self.config, device=self.device).run()

    def event_sp(self):
        from module.event.campaign_sp import CampaignSP
        CampaignSP(config=self.config, device=self.device).run()

    def maritime_escort(self):
        from module.event.maritime_escort import MaritimeEscort
        MaritimeEscort(config=self.config, device=self.device).run()

    def opsi_ash_assist(self):
        from module.os_ash.meta import AshBeaconAssist
        AshBeaconAssist(config=self.config, device=self.device).run()

    def opsi_ash_beacon(self):
        from module.os_ash.meta import OpsiAshBeacon
        OpsiAshBeacon(config=self.config, device=self.device).run()

    def opsi_explore(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_explore()

    def opsi_shop(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_shop()

    def opsi_voucher(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_voucher()

    def opsi_daily(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_daily()

    def opsi_obscure(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_obscure()

    def opsi_month_boss(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_month_boss()

    def opsi_abyssal(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_abyssal()

    def opsi_archive(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_archive()

    def opsi_stronghold(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_stronghold()

    def opsi_meowfficer_farming(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_meowfficer_farming()

    def opsi_hazard1_leveling(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_hazard1_leveling()

    def opsi_scheduling(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_scheduling()

    def opsi_prevent_action_point_overflow(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_prevent_action_point_overflow()

    def opsi_cross_month(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_cross_month()

    def opsi_daily_delay(self):
        from module.campaign.os_run import OSCampaignRun
        OSCampaignRun(config=self.config, device=self.device).opsi_daily_delay()

    def main(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def main2(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def main3(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def event(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def event2(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def event3(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def raid(self):
        from module.raid.run import RaidRun
        RaidRun(config=self.config, device=self.device).run()

    def raid_scuttle(self):
        from module.raid.scuttle import RaidScuttleRun
        RaidScuttleRun(config=self.config, device=self.device).run()

    def hospital(self):
        from module.event_hospital.hospital import Hospital
        Hospital(config=self.config, device=self.device).run()

    def hospital_event(self):
        from module.event_hospital.hospital_event import HospitalEvent
        HospitalEvent(config=self.config, device=self.device).run()

    def coalition(self):
        from module.coalition.coalition import Coalition
        Coalition(config=self.config, device=self.device).run()

    def coalition_sp(self):
        from module.coalition.coalition_sp import CoalitionSP
        CoalitionSP(config=self.config, device=self.device).run()

    def coalition_scuttle(self):
        from module.coalition.coalition_scuttle import CoalitionScuttleRun
        CoalitionScuttleRun(config=self.config, device=self.device).run()

    def c72_mystery_farming(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def c122_medium_leveling(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def c124_large_leveling(self):
        from module.campaign.run import CampaignRun
        CampaignRun(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def gems_farming(self):
        from module.campaign.gems_farming import GemsFarming
        GemsFarming(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def three_oil_low_cost(self):
        from module.campaign.gems_farming import GemsFarming
        GemsFarming(config=self.config, device=self.device).run(
            name=self.config.Campaign_Name, folder=self.config.Campaign_Event, mode=self.config.Campaign_Mode)

    def ambush11(self):
        from module.campaign.ambush_1_1 import Ambush11
        Ambush11(config=self.config, device=self.device).run()

    def daemon(self):
        from module.daemon.daemon import AzurLaneDaemon
        AzurLaneDaemon(config=self.config, device=self.device, task="Daemon").run()

    def opsi_daemon(self):
        from module.daemon.os_daemon import AzurLaneDaemon
        AzurLaneDaemon(config=self.config, device=self.device, task="OpsiDaemon").run()

    def event_story(self):
        from module.eventstory.eventstory import EventStory
        EventStory(config=self.config, device=self.device, task="EventStory").run()

    def box_disassemble(self):
        from module.storage.box_disassemble import StorageBox
        StorageBox(config=self.config, device=self.device, task="BoxDisassemble").run()

    def auto_equip(self):
        from module.auto_equip.auto_equip import AutoEquip
        AutoEquip(config=self.config, device=self.device, task="AutoEquip").run()

    def azur_lane_uncensored(self):
        from module.daemon.uncensored import AzurLaneUncensored
        AzurLaneUncensored(config=self.config, device=self.device, task="AzurLaneUncensored").run()

    def benchmark(self):
        from module.daemon.benchmark import run_benchmark
        run_benchmark(config=self.config)

    def ocr_benchmark(self):
        from module.daemon.ocr_benchmark import run_ocr_benchmark
        run_ocr_benchmark(config=self.config)

    def meowfficer_score(self):
        from module.meowfficer.score_task import run_meowfficer_score
        run_meowfficer_score(config=self.config, device=self.device)

    def fleet_scan(self):
        from module.retire.fleet_management import FleetManagement
        FleetManagement(config=self.config, device=self.device, task="FleetScan").run()

    def game_manager(self):
        from module.daemon.game_manager import GameManager
        GameManager(config=self.config, device=self.device, task="GameManager").run()

    def emulator_manager(self):
        import subprocess
        # 优先使用 EmulatorInfo 中的 SSH 配置
        if getattr(self.config, 'EmulatorInfo_EnableRemoteSSH', False):
            host = getattr(self.config, 'EmulatorInfo_RemoteSSHHost', '')
            port = getattr(self.config, 'EmulatorInfo_RemoteSSHPort', 22)
            user = getattr(self.config, 'EmulatorInfo_RemoteSSHUser', '')
            command = getattr(self.config, 'EmulatorInfo_RemoteStartCommand', '')
            key = getattr(self.config, 'EmulatorInfo_RemoteSSHPublicKey', '')
        else:
            # 回退到 EmulatorManager 配置
            enable = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.EnableRemoteSSH', False)
            if not enable:
                logger.warning('[Alas-SSH] 模拟器管理器设置中未启用远程SSH')
                return

            host = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteSSHHost', '')
            port = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteSSHPort', 22)
            user = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteSSHUser', '')
            command = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteStartCommand', '')
            if not command:
                command = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteCommand', '')
            key = deep_get(self.config.data, 'EmulatorManager.EmulatorManager.RemoteSSHPublicKey', '')

        if not host or not command:
            logger.warning(f'[Alas-SSH] 远程SSH主机 ({host}) 或远程启动命令 ({command}) 为空，跳过远程SSH命令')
            return

        logger.hr('远程SSH命令', level=1)
        target = f'{user}@{host}' if user else host
        clear_ssh_host_key(host, port)
        # -n: 禁用标准输入  -T: 禁用伪终端分配  BatchMode: 避免密码提示导致挂起
        cmd = [
            'ssh', '-n', '-T', '-p', str(port),
            '-o', 'StrictHostKeyChecking=no',
            '-o', f'UserKnownHostsFile={os.devnull}',
            '-o', f'GlobalKnownHostsFile={os.devnull}',
            '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
        ]
        
        key_file = None
        if key and len(key) > 50:
            import tempfile
            try:
                fd, key_file = tempfile.mkstemp()
                with os.fdopen(fd, 'w') as f:
                    f.write(key.strip() + '\n')
                
                if os.name == 'nt':
                    import subprocess
                    user_env = os.environ.get('USERNAME')
                    subprocess.run(['icacls', key_file, '/reset'], capture_output=True)
                    subprocess.run(['icacls', key_file, '/inheritance:r'], capture_output=True)
                    subprocess.run(['icacls', key_file, '/grant:r', f'{user_env}:F'], capture_output=True)
                else:
                    os.chmod(key_file, 0o600)

                cmd += ['-i', key_file]
                logger.info(f'[Alas-SSH] 使用提供的私钥进行认证')
            except Exception as e:
                logger.error(f'[Alas-SSH] 创建或保护临时密钥文件失败: {e}')

        cmd += [target, command]
        logger.info(f'[Alas-SSH] 执行远程命令: {" ".join(cmd)}')

        try:
            process = subprocess.Popen(
                cmd, 
                stdout=subprocess.PIPE, 
                stderr=subprocess.PIPE, 
                text=True, 
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            )

            # 缓存 stderr 输出，仅在失败时打印
            stderr_content = []
            import threading
            
            def collect_stderr():
                for line in process.stderr:
                    stderr_content.append(line.strip())
            
            def collect_stdout():
                for line in process.stdout:
                    logger.info(f'[Alas-SSH] 远程输出: {line.strip()}')

            stderr_thread = threading.Thread(target=collect_stderr)
            stdout_thread = threading.Thread(target=collect_stdout)
            stderr_thread.start()
            stdout_thread.start()

            try:
                # 主线程等待进程退出
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                logger.error('[Alas-SSH] 远程SSH命令超时（30秒）')
                return
            finally:
                stderr_thread.join(timeout=5)
                stdout_thread.join(timeout=5)

            if process.returncode == 0:
                logger.info('[Alas-SSH] 远程命令执行成功')
            else:
                logger.error(f'[Alas-SSH] 远程命令失败，返回码 {process.returncode}')
                for line in stderr_content:
                    logger.error(f'[Alas-SSH] 远程错误: {line}')
        except Exception as e:
            logger.error(f'[Alas-SSH] 执行远程SSH命令失败: {e}')
        finally:
            if key_file and os.path.exists(key_file):
                try:
                    os.remove(key_file)
                except:
                    pass

    def wait_until(self, future):
        """
        阻塞等待直到指定时间到达。

        等待期间每 5 秒检查一次配置文件变更和停止事件。

        Args:
            future (datetime): 目标等待时间。

        Returns:
            bool: 正常等到返回 True，检测到配置变更返回 False。
        """
        future = future + timedelta(seconds=1)
        self.config.start_watching()
        while 1:
            if current_time() > future:
                return True
            if self.stop_event is not None:
                if self.stop_event.is_set():
                    logger.info('[Alas] 检测到更新事件')
                    logger.info(f'[{self.config_name}] 已退出。原因: 更新 | Reason: Update')
                    exit(0)

            time.sleep(5)

            if self.config.should_reload():
                return False

    def get_next_task(self):
        """
        获取下一个待执行的任务。

        如果任务尚未到执行时间，根据 Optimization_WhenTaskQueueEmpty 设置
        选择等待策略（关闭游戏 / 前往主页 / 停留原地），然后阻塞等待。

        Returns:
            str: 下一个任务的方法名（如 'Restart'、'Commission'）。
        """
        while 1:
            task = self.config.get_next()
            self.config.task = task
            self.config.bind(task)

            # 任务因失败保护被自动关闭后的运行时双保险。
            # get_next() 已过滤 Enable=False 的任务，此处命中说明配置中
            # 该任务已重新启用，解除禁用即可；仅当配置仍未持久化启用状态
            # 时（异常场景）才跳过并延迟。
            if task.command in self._disabled_tasks_by_protection:
                enabled = self.config.cross_get(
                    keys=f'{task.command}.Scheduler.Enable', default=False
                )
                if enabled:
                    logger.info(
                        f'[Alas] 任务 `{task.command}` 已重新启用，解除失败保护禁用'
                    )
                    self._disabled_tasks_by_protection.discard(task.command)
                else:
                    logger.info(
                        f'[Alas] 任务 `{task.command}` 因失败保护处于禁用状态，跳过调度'
                    )
                    self.config.task_delay(task.command, target=current_time() + timedelta(hours=24))
                    del_cached_property(self, 'config')
                    continue

            from module.base.resource import release_resources
            if self.config.task.command != 'Alas':
                release_resources(next_task=task.command)

            if task.next_run > current_time():
                logger.info(f'[Alas] 等待直到 {task.next_run} 执行任务 `{task.command}`')
                self.is_first_task = False
                method = self.config.Optimization_WhenTaskQueueEmpty
                wait_duration = task.next_run - current_time()
                close_wait_minutes = self._long_wait_close_emulator_minutes()
                if (
                    self.config.Optimization_CloseEmulatorDuringLongWait
                    and wait_duration > timedelta(minutes=close_wait_minutes)
                    and 'device' in self.__dict__ and self.device.emulator_instance is not None  # 远程设备（无线 ADB / SSH）没有本地模拟器实例可管理，跳过关闭流程，走常规等待逻辑
                ):
                    logger.info(
                        f'下一个任务 `{task.command}` 将在 {wait_duration} 后运行，'
                        f'超过设定的 {close_wait_minutes} 分钟，等待期间关闭模拟器'
                    )
                    release_resources()
                    self.device.release_during_wait()
                    try:
                        if self.device.emulator_stop():
                            logger.info('[Alas] 等待期间已关闭模拟器')
                        else:
                            logger.warning('[Alas] 等待期间关闭模拟器失败，继续等待')
                    except Exception as e:
                        logger.warning(f'[Alas] 等待期间关闭模拟器失败，继续等待: {e}')
                    if 'device' in self.__dict__:
                        self.device.release_resource()
                        del_cached_property(self, 'device')
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
                    self._start_emulator_after_long_wait()
                    if task.command != 'Restart':
                        self.config.task_call('Restart')
                        del_cached_property(self, 'config')
                        continue
                elif method == 'close_game':
                    logger.info('[Alas] 等待期间关闭游戏')
                    self.device.app_stop()
                    release_resources()
                    self.device.release_during_wait()
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
                    if task.command != 'Restart':
                        self.config.task_call('Restart')
                        del_cached_property(self, 'config')
                        continue
                elif method == 'goto_main':
                    logger.info('[Alas] 等待期间前往主页面')
                    self.run('goto_main')
                    release_resources()
                    self.device.release_during_wait()
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
                elif method == 'stay_there':
                    release_resources()
                    self.device.release_during_wait()
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
                else:
                    logger.warning(f'[Alas] 无效的 Optimization_WhenTaskQueueEmpty: {method}, 回退到 stay_there')
                    release_resources()
                    self.device.release_during_wait()
                    if not self.wait_until(task.next_run):
                        del_cached_property(self, 'config')
                        continue
            break

        AzurLaneConfig.is_hoarding_task = False
        return task.command

    def loop(self):
        logger.set_file_logger(self.config_name)
        logger.info(f'[Alas] 启动调度器循环: {self.config_name}')

        from module.config.utils import is_oobe_needed

        # 调度器本身需要先加载配置；日报关闭时不创建任何附加线程或服务。
        config = self.config
        if config.DailySummary_Enable:
            self._start_daily_summary_scheduler(config)

        # 启动看门狗：守护线程在任务执行期间监测日志心跳，若主线程长时间
        # 无日志输出（如卡死在 u2 HTTP 调用或 ADB shell 中），则强制杀死
        # 模拟器进程以解除阻塞，使主线程的下次 I/O 失败并触发异常恢复。
        self._start_watchdog()

        if is_oobe_needed():
            logger.error_context(
                title='未检测到配置文件',
                reason='项目尚未完成首次配置，或 config 目录中的配置文件缺失。',
                impact='调度器无法启动。',
                action='运行 `uv run python gui.py` 打开 WebUI，完成初次设置后再启动调度器。',
                level=50,
            )
            exit(1)

        # 每日自动备份
        try:
            from module.base.backup import backup
            today = datetime.now().strftime('%Y-%m-%d')
            if getattr(self, 'last_backup_date', None) != today:
                backup(
                    enable=self.config.Backup_Enable,
                    keep_days=self.config.Backup_KeepDays,
                )
                self.last_backup_date = today
        except Exception as e:
            logger.warning(f'每日自动备份失败，已跳过本次备份：{e}')

        # 全局异常连续失败计数与阈值
        consecutive_global_failures = 0
        MAX_GLOBAL_FAILURES = 3
        RESTART_DELAY = 20
        LONG_WAIT = 300

        # 自愈：Restart 任务设计上不可关闭（GUI 中无开关）。历史版本的任务
        # 失败保护曾可能误关闭它，导致游戏永远无法启动且用户无恢复手段。
        # 启动时强制恢复启用状态，覆盖存量损坏配置。
        try:
            if not self.config.cross_get(keys='Restart.Scheduler.Enable', default=True):
                logger.warning('[Alas] 检测到 Restart 任务被禁用（设计上不可关闭），自动恢复启用')
                self.config.modified['Restart.Scheduler.Enable'] = True
                self.config.save()
                self._disabled_tasks_by_protection.discard('Restart')
        except Exception as e:
            logger.warning(f'[Alas] Restart 任务启用状态自愈失败: {e}')

        while 1:
            try:
                # 每进入一轮新调度就重置"错误现场已保存"标记：上一轮任务级异常
                # 保存过现场后，若调度停在等待里（如维护等待、长等待）没走到
                # 下一个"开始任务"，标记会一直留着，导致下一轮真正的未处理异常
                # 被当成"已保存"而丢掉堆栈（2026-11-05 10:21 EOFError 现场丢失）。
                self._error_scene_saved = False
                # 检查来自GUI的更新事件
                if self.stop_event is not None:
                    if self.stop_event.is_set():
                        logger.info('[Alas] 检测到更新事件')
                        logger.info(f"[Alas] [{self.config_name}] 已退出。原因: 更新 | Reason: Update")
                        self._stop_daily_summary_scheduler()
                        break
                # 检查游戏服务器维护（检查器降级为 None 时跳过，
                # 不能因为查不到服务器状态而阻断挂机）
                checker = self.checker
                if checker is not None:
                    if self._close_emulator_for_maintenance(checker):
                        # 维护期间关掉的模拟器已经等到开服：重置定时重启基准，
                        # 让 Restart 重新拉起模拟器并登录（等价于做过一次重启）
                        self.last_emulator_restart_time = time.monotonic()
                        del_cached_property(self, 'config')
                        self.config.task_call('Restart')
                        continue
                    checker.wait_until_available()
                if checker is not None and checker.is_recovered():
                    # 服务器恢复后强制刷新配置，修复阻塞期间配置未更新的问题
                    del_cached_property(self, 'config')
                    logger.info('[Alas] 服务器或网络已恢复。重启游戏客户端')
                    self.config.task_call('Restart')
                # 检查计划的模拟器重启（在任务之间，不会中断正在运行的任务）
                if self.config.EmulatorManagement_ScheduledEmulatorRestart:
                    elapsed_hours = (time.monotonic() - self.last_emulator_restart_time) / 3600
                    interval = self.config.EmulatorManagement_RestartIntervalHours
                    if elapsed_hours >= interval:
                        logger.hr('[Alas] 计划的模拟器重启', level=1)
                        logger.info(f'[Alas] 模拟器已运行 {elapsed_hours:.1f} 小时, '
                                    f'计划重启间隔为 {interval} 小时')
                        if self._try_restart_emulator():
                            self.last_emulator_restart_time = time.monotonic()
                            self.config.task_call('Restart')
                            del_cached_property(self, 'config')
                            continue
                        else:
                            logger.warning('[Alas] 计划的模拟器重启失败，继续正常运行')

                # 获取任务
                task = self.get_next_task()
                # 初始化设备并更改服务器
                _ = self.device
                self.device.config = self.config
                # 跳过第一次重启
                if self.is_first_task and task == 'Restart':
                    logger.info('[Alas] 调度器启动时跳过任务 `Restart`')
                    self.delay_next_restart()
                    del_cached_property(self, 'config')
                    continue

                # PrivateQuarters 守卫：当天 Restart 尚未执行时延迟 PrivateQuarters
                # 避免在每日刷新前执行导致亲密度次数读取为 0/3
                if task == 'PrivateQuarters':
                    restart_next_run = self.config.cross_get(
                        keys='Restart.Scheduler.NextRun'
                    )
                    now = current_time()
                    if (
                        isinstance(restart_next_run, datetime)
                        and restart_next_run > now
                        and restart_next_run.date() == now.date()
                    ):
                        new_run = (restart_next_run + timedelta(minutes=1))
                        logger.info('[Alas] PrivateQuarters 等待 Restart 完成')
                        logger.info(f'[Alas] 延迟 PrivateQuarters 到 {new_run}')
                        self.config.cross_set(
                            'PrivateQuarters.Scheduler.NextRun', new_run
                        )
                        del_cached_property(self, 'config')
                        continue

                # 运行
                logger.info(f'[Alas] 调度器: 开始任务 `{task}`')
                self.device.stuck_record_clear()
                self.device.click_record_clear()
                logger.hr(task, level=0)
                # 激活看门狗：任务执行期间监测日志心跳和运行时间
                # 防止主线程卡死在 I/O 调用中或陷入逻辑死循环
                self._watchdog_active = True
                self._watchdog_task_start = time.monotonic()
                self._watchdog_task_name = task
                task_started_at = current_time()
                daily_summary_run_id = None
                if self._daily_summary_enabled:
                    daily_summary_run_id = self._record_daily_summary_task_start(task)
                success = None
                # 每个任务开始前清除错误现场已保存标记；任务级异常保存后，
                # 调度器循环据此去重，避免重复落盘和重复倾倒堆栈
                self._error_scene_saved = False
                try:
                    success = self.run(inflection.underscore(task))
                finally:
                    self._watchdog_active = False
                    self._watchdog_task_start = 0.0
                    self._watchdog_task_name = ''
                    self._record_daily_summary_task_finish(
                        daily_summary_run_id, success, task_started_at
                    )
                logger.info(f'[Alas] 调度器: 结束任务 `{task}`')
                self.is_first_task = False

                # 每任务推送通知（须在 config_generated 刷新前读取）
                if success is not None:
                    try:
                        if getattr(self.config, 'Scheduler_PushNotification', False):
                            if success == True:
                                status = '成功'
                            elif success == 'recoverable':
                                status = '成功（有可恢复错误需关注）'
                            else:
                                status = '失败'
                            task_display = _get_task_display_name(task)
                            handle_notify(
                                self.config.Error_OnePushConfig,
                                title=f"[AzurPilot] <{self.config_name}> {task_display} {status}",
                                content=f"<{self.config_name}> 任务 {task_display} —— {status}",
                            )
                    except Exception:
                        logger.warning('[Alas] 每任务推送通知异常，已跳过')

                # 检查失败
                # 单个任务连续失败三次终止程序
                # 注意：可恢复错误 (success == 'recoverable') 不计入失败次数
                failed = deep_get(self.failure_record, keys=task, default=0)
                if success == True:
                    failed = 0  # 成功，重置计数
                elif success == 'recoverable':
                    # 可恢复错误（如 GameStuckError），不增加失败计数
                    # 但也不重置，保持之前的计数
                    logger.info(f'[Alas] 任务 `{task}` 遇到可恢复错误，不计入失败限制')
                else:
                    failed = failed + 1  # 不可恢复错误，增加计数
                deep_set(self.failure_record, keys=task, value=failed)

                # 任务失败保护：在时间窗口内同一错误原因累计达到阈值时自动关闭任务
                if self._check_task_failure_protection(task, success):
                    # 任务已被自动关闭，跳过后续的退出逻辑，继续调度其他任务
                    # 同时重置 failure_record，避免残留计数在用户重新启用任务后误触发退出
                    deep_set(self.failure_record, keys=task, value=0)
                    del_cached_property(self, 'config')
                    checker = self.checker
                    if checker is not None:
                        checker.check_now()
                    continue

                # 当 TaskFailureProtection 启用时，由失败保护统一控制失败次数阈值，
                # 跳过硬编码 3 次退出逻辑，避免失败保护配置大于 3 时被提前终止
                try:
                    tfp_enabled = self.config.TaskFailureProtection_Enable
                except Exception:
                    tfp_enabled = False

                strict_restart = self.config.Error_StrictRestart and failed >= 1 and self.config.cross_get(
                    keys=f'{task}.Scheduler.Sensitive', default=False
                )
                # 豁免任务（如 Restart）不允许被失败保护自动关闭，因此不能被失败
                # 保护接管失败阈值——否则会无限失败无限重启，必须保留 3 次退出逻辑
                tfp_exempt = task in PROTECTION_EXEMPT_TASKS
                if (failed >= 3 and (not tfp_enabled or tfp_exempt)) or strict_restart:
                    reason = '任务配置或使用方式不符合要求，也可能是任务本身存在问题。'
                    action = '检查任务选项帮助和错误现场；确认配置正确后再重试。'
                    if strict_restart:
                        reason += '该任务是重启敏感任务，失败后禁止自动重启。'
                        action += '如需自动恢复，请关闭对应任务的 StrictRestart；否则手动接管游戏。'
                    logger.error_context(
                        title=f'任务连续失败，需要人工介入（{task}）',
                        reason=f'该任务已连续失败 {failed} 次。{reason}',
                        impact='调度器将停止，避免继续执行造成重复操作或数据异常。',
                        action=action,
                        level=50,
                    )
                    handle_notify(
                        self.config.Error_OnePushConfig,
                        title=f"AzurPilot <{self.config_name}> crashed",
                        content=f"<{self.config_name}> RequestHumanTakeover\nTask `{task}` failed {failed} or more times.",
                    )
                    notify_webui(
                        self.config_name,
                        title=f"诶呀！{self.config_name}出现了问题喵！",
                        content=f"因为 {task} 任务失败次数过多喵！",
                    )
                    exit(1)

                if success == True:
                    del_cached_property(self, 'config')
                    consecutive_global_failures = 0 # 任务成功时重置全局失败计数器
                    self.consecutive_game_stuck = 0
                    self.consecutive_game_not_running = 0
                    self.consecutive_adb_offline = 0
                    self.consecutive_unexpected_error = 0
                    # 任务成功，清除该任务的失败保护记录
                    self.failure_tracker.clear_task_failures(task)
                    continue
                elif success == 'recoverable' or self.config.Error_HandleError:
                    # 可恢复错误或启用了错误处理，刷新配置后继续循环
                    del_cached_property(self, 'config')
                    checker = self.checker
                    if checker is not None:
                        checker.check_now()
                    continue
                else:
                    self._stop_daily_summary_scheduler()
                    break

            # 设备侧恢复失败（模拟器没能重启起来）不是脚本缺陷：退避后继续，
            # 不累计到全局失败上限而退出进程。与任务执行层的
            # EmulatorNotRunningError 恢复分支保持同一套退避口径。
            except EmulatorNotRunningError as e:
                consecutive_global_failures += 1
                self.is_first_task = False
                del_cached_property(self, 'device')
                wait_seconds = min(300, RESTART_DELAY * max(1, consecutive_global_failures))
                logger.error(
                    f'[Alas] 本轮设备恢复未成功，{wait_seconds} 秒后重试: {e}'
                )
                if consecutive_global_failures >= MAX_GLOBAL_FAILURES:
                    logger.error_context(
                        title='模拟器连续恢复失败',
                        reason=f'已连续 {consecutive_global_failures} 轮恢复未成功。',
                        impact=f'调度器不会退出，将退避 {wait_seconds} 秒后继续尝试。',
                        action='检查模拟器进程是否卡死、宿主机资源是否耗尽；'
                               '必要时手动重启模拟器或关闭崩溃保护。',
                        level=30,
                    )
                self._watchdog_active = False
                time.sleep(wait_seconds)
                continue

            # 捕获全局异常并执行重启
            except Exception as e:
                consecutive_global_failures += 1
                self.is_first_task = False
                import traceback

                # 任务失败保护：全局异常也计入失败次数
                try:
                    current_task = None
                    try:
                        current_task = task
                    except NameError:
                        pass
                    if current_task is not None:
                        if self._check_task_failure_protection(current_task, False):
                            # 任务已被自动关闭，跳过重启，继续调度其他任务
                            del_cached_property(self, 'config')
                            checker = self.checker
                            if checker is not None:
                                checker.check_now()
                            consecutive_global_failures = 0
                            continue
                except Exception:
                    logger.warning('[Alas] 失败保护检查异常，已跳过')

                already_saved = getattr(self, '_error_scene_saved', False)
                if already_saved:
                    # 任务级异常处理已保存错误现场并输出完整堆栈，这里只记
                    # 摘要，避免同一异常重复落盘、重复倾倒运行日志
                    logger.warning(
                        f'[Alas] 调度器捕获异常（错误现场已保存，详见 log/error/{self.config_name}）: '
                        f'{type(e).__name__}: {e}'
                    )
                else:
                    logger.exception_context(
                        title='调度器循环发生未处理异常',
                        exc=e,
                        impact='本轮任务中断，调度器将尝试执行 Restart 后继续运行。',
                        action='关注下方堆栈；若连续发生，请检查设备连接、配置和最近更新的资源。',
                    )
                    # 调度器级异常同样保存错误现场，避免只留在运行日志里无法回溯
                    self.save_error_scene()
                    # 即使没有达到重启或失败上限，也第一时间自动请求分析崩溃原因
                    try:
                        if hasattr(self, 'config') and getattr(self.config, 'Error_LlmAnalysis', False):
                            from module.llm import analyze_exception
                            analyze_exception(self.config, e)
                    except Exception as ex:
                        logger.error(f'[Alas] LLM错误分析失败: {ex}')
                self._error_scene_saved = False
                logger.warning(
                    f">>> 这是第 {consecutive_global_failures} 次连续全局失败，共 {MAX_GLOBAL_FAILURES} 次。"
                )

                # 检查是否达到重试上限
                if consecutive_global_failures >= MAX_GLOBAL_FAILURES:
                    logger.error_context(
                        title='调度器达到连续失败上限',
                        reason=f'全局异常已连续发生 {MAX_GLOBAL_FAILURES} 次。',
                        impact='自动恢复已停止，AzurPilot 将退出。',
                        action='查看错误现场中的 log.txt 和截图，修复根因后重新启动；提交问题时请附带该现场。',
                        exc=e,
                        level=50,
                    )
                    self.save_error_scene()
                    exit(1)

                # 尝试重启
                logger.warning("[Alas] 尝试通过强制执行 RESTART 任务来恢复...")
                try:
                    # 注入 Restart 任务
                    self.config.task_call('Restart')
                    # 重新加载配置
                    del_cached_property(self, 'config')
                    logger.info("[Alas] 已为下一个循环安排了 `Restart` 任务。")
                except Exception as restart_e:
                    logger.exception_context(
                        title='无法安排 Restart 恢复任务',
                        exc=restart_e,
                        impact='调度器无法自动恢复，本轮循环结束后仍可能再次失败。',
                        action='检查配置是否可读、Restart 任务是否启用，以及设备是否仍在线。',
                    )

                # 等待一段时间后开始下一次循环
                wait_seconds = RESTART_DELAY if consecutive_global_failures < 4 else LONG_WAIT
                logger.info(
                    f"调度器将在 {wait_seconds} 秒后从头重试。"
                )
                # 退避等待期间暂停看门狗，避免误触发（此为主动 sleep）
                self._watchdog_active = False
                time.sleep(wait_seconds)

if __name__ == '__main__':
    alas = AzurLaneAutoScript()
    alas.loop()
