import asyncio
import contextlib
import time
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Optional

from loguru import logger

from ..basedata import ItemID, NoticeType, stage_dict
from ..client import (
    BaseClient,
    LoadIndexResponse,
    check_client,
)
from ..client.common import DamageHistory
from ..client.response import (
    BattleInfo,
    ClanBattleLogListResponse,
    ClanBattleTopResponse,
)
from ..database.dal import pcr_sqla
from ..database.models import Account, RecordDao
from ..errorclass import CancelledError
from ..login import run_group
from ..util.task_pool import PoolBase, PrioritizedQueryItemBase
from ..util.tools import anywhere_send, send_record_forward
from ..util.auto_boss import clan_boss_info
from .base import find_item, format_bignum, format_precent
from .boss_notice import should_send_boss_notice
from .damage_correction import DamageCorrectionTracker, history_key
from .entry_tracker import EntryTracker
from .recovery_notice import (
    DEFAULT_RECOVERY_DETAIL, DEFAULT_RECOVERY_STATUS, DETAIL_HEADING,
    RecoveryDetailMode, detail_lines, recent_battle_logs, record_key,
    should_send_status, status_snapshot, summary_lines, text_chunks,
)

from traceback import format_exc


def estimate_carry_seconds(hp, raw_damage, start_time, battle_time):
    # Only normal 90s attacks earn carryover. A short carryover cannot earn more.
    if (not isinstance(hp, int) or not isinstance(raw_damage, int)
            or not 0 < hp <= raw_damage or start_time != 90
            or not isinstance(battle_time, int) or not 0 <= battle_time <= 90):
        return None
    # ceil(110 - elapsed * hp / damage), without floating-point rounding.
    return min(90, 110 - battle_time * hp // raw_damage)


_entry_locks: Dict[int, asyncio.Lock] = {}


def entry_lock_for(group_id):
    return _entry_locks.setdefault(group_id, asyncio.Lock())


class ClanBattle:
    def __init__(self, group_id: int) -> None:
        self.rank = 0  # 会战排名
        self.lap_num = 0  # 周目（会战周目，boss可能多一周目）
        self.loop_num = 0  # 循环编号
        self.error_count = 0  # 失败计数
        self.loop_check = 0  # 循环检查(时间戳)
        self.group_id = group_id
        self.notice_dao = []
        self.notice_tree = []
        self.notice_fighter = []
        self.notice_subscribe = []
        self.boss = [Boss(), Boss(), Boss(), Boss(), Boss()]
        self.clan_name = ""
        self.period = ""
        self.dao_update_time = 0  # 网页端更新标记
        self.damage_correction = DamageCorrectionTracker()
        self.entry_lock = entry_lock_for(group_id)
        self.entries = EntryTracker('')
        self.report_timings = {}
        self.monitor_user_id: Optional[int] = None
        self.monitor_platform: Optional[int] = None
        self.monitor_viewer_id: Optional[int] = None
        self.monitor_name = ""
        self.members: Dict[int, str] = {}
        self.next_roster_refresh = 0
        self.recovery_started_at = None
        self.recovery_live_keys = set()
        self.recovery_kills = set()
        self.record_sync_ok = False
        self.battle_log_newest_first = None

    async def init(
        self, client: BaseClient, user_id: int, bot_id: int, *, account: Optional[Account] = None
    ):
        self.loop_num += 1
        loop_num = self.loop_num
        self.client = client
        self.bot_id = bot_id
        self.user_id = user_id
        for _ in range(3):
            with contextlib.suppress(Exception):
                home_index = await self.client.home_index()
                self.clan_id = home_index.user_clan.clan_id
                self.coin = await self.get_coin()
                clan_battle_top = await self.get_clanbattle_top()
                break
        else:
            home_index = await self.client.home_index()
            self.clan_id = home_index.user_clan.clan_id
            self.coin = await self.get_coin()
            clan_battle_top = await self.get_clanbattle_top()

        restarted_at = int(time.time())
        self.clan_battle_id = clan_battle_top.clan_battle_id
        async with self.entry_lock:
            self.entries = EntryTracker(
                f'{self.clan_id}:{self.clan_battle_id}',
                await pcr_sqla.get_battle_entries(self.group_id),
            )
            for history in sorted(clan_battle_top.damage_history or [], key=lambda h: h.create_time):
                self.entries.settle(history)
            await pcr_sqla.save_battle_entries(self.group_id, self.entries.dump())
        self.clan_name = clan_battle_top.user_clan.clan_name
        self.lap_num = clan_battle_top.lap_num
        self.period = clan_boss_info.lap2stage(self.lap_num)
        self.refresh_latest_time(clan_battle_top)
        self.damage_correction.reset(clan_battle_top)
        viewer_id = str(getattr(client, "viewer_id", ""))
        logged_in_id = int(viewer_id) if viewer_id.isdecimal() else None
        self.monitor_user_id = account.user_id if account else user_id
        self.monitor_platform = account.platform if account else None
        self.monitor_viewer_id = logged_in_id or (account.viewer_id if account else None)
        self.members = {}
        await self.refresh_member_roster(loop_num, force=True)
        self.monitor_name = (
            self.members.get(self.monitor_viewer_id or 0) or (account.name if account else None) or ""
        )
        self.recovery_started_at = restarted_at
        self.battle_log_newest_first = None
        self.recovery_live_keys.clear()
        self.recovery_kills = {
            history_key(history) for history in clan_battle_top.damage_history or []
            if history.kill
        }
        self.dao_update_time = int(time.time())

    async def get_coin(self) -> int:
        load_index: LoadIndexResponse = await self.client.load_index()
        return find_item(load_index.item_list, ItemID.clanbattle_coin.value)

    async def get_clanbattle_top(self) -> ClanBattleTopResponse:
        try:
            return await self.client.clan_battle_top(self.clan_id, self.coin)
        except Exception:
            self.coin = await self.get_coin()  # 更新coin
            return await self.client.clan_battle_top(self.clan_id, self.coin)

    async def refresh_fighter_num(self, lap_num: int, order: int) -> int:
        boss = self.boss[order - 1]
        try:
            if boss.current_hp:
                reload_detail_info = await self.client.clan_battle_detail_info(
                    self.clan_id, self.clan_battle_id, lap_num, order
                )
                async with self.entry_lock:
                    added = self.entries.observe(order, lap_num, reload_detail_info.fighter_num, int(time.time()))
                    await pcr_sqla.save_battle_entries(self.group_id, self.entries.dump())
                    boss.fighter_num = len(self.entries.bosses.get(str(order), {}).get('entries', []))
                    return boss.fighter_num if added else 0
        except Exception:
            logger.exception('读取或保存进刀计时失败')
            return 0
        return 0  # 0不播报，没改变不报，改变了是0也不报

    async def clear_challenges(self, entry_id=None):
        async with self.entry_lock:
            # Prepare the new snapshot separately so a failed write won't change live counters.
            saved = (
                self.entries.dump() if self.entries.period
                else await pcr_sqla.get_battle_entries(self.group_id)
            )
            entries = EntryTracker.restore(saved)
            removed = entries.clear_entries(entry_id)
            if not removed:
                return 0
            await pcr_sqla.save_battle_entries(self.group_id, entries.dump())
            self.entries = entries
            for boss in {entry["boss"] for entry in removed}:
                self.boss[boss - 1].fighter_num = len(entries.bosses[str(boss)]["entries"])
                prefix = f"{boss}王当前有"
                updated = entries.describe(boss, int(time.time()))
                self.notice_fighter[:] = [
                    updated if msg.startswith(prefix) else msg for msg in self.notice_fighter
                    if updated or not msg.startswith(prefix)
                ]
            return len(removed)

    async def get_battle_log(self, page: int) -> ClanBattleLogListResponse:
        return await self.client.clan_battle_log(page, self.clan_battle_id)

    async def add_record(self, loop_num: int) -> bool:
        try:
            latest_time = await pcr_sqla.get_latest_time(self.group_id)
            existing_keys = await pcr_sqla.get_record_keys_at(self.group_id, latest_time)
            log_list, newest_first = await recent_battle_logs(
                self.get_battle_log, latest_time, self.battle_log_newest_first
            )
            if loop_num != self.loop_num:
                raise CancelledError
            self.battle_log_newest_first = newest_first
            key_counts = Counter(
                (r.target_viewer_id, r.lap_num, r.order_num, r.battle_end_time)
                for r in log_list
            )
            self.damage_correction.invalidate_keys(
                {key for key, count in key_counts.items() if count > 1}
            )
            dao_list = []
            for record in log_list:
                if loop_num != self.loop_num:
                    raise CancelledError
                time = record.battle_end_time
                key = (record.target_viewer_id, record.lap_num, record.order_num, time)
                if time >= latest_time and key not in existing_keys:
                    record_dao = await self.general_single_record(
                        record, time, allow_damage_correction=key_counts[key] == 1
                    )
                    dao_list.append(record_dao)
            if loop_num != self.loop_num:
                raise CancelledError
            # Do not advance the database watermark past a partial timeline batch.
            if dao_list:
                await pcr_sqla.add_record(dao_list)
            return True
        except CancelledError:
            raise
        except Exception as error:
            logger.warning(f"群 {self.group_id} 同步战报未完成，将重试：{type(error).__name__}")
            return False

    async def general_single_record(
        self, record: BattleInfo, time: int, allow_damage_correction: bool = True
    ) -> RecordDao:
        pcrid = record.target_viewer_id
        time_line = await self.client.time_line_report(
            pcrid, self.clan_battle_id, record.battle_log_id
        )
        if allow_damage_correction:
            self.report_timings[(pcrid, record.lap_num, record.order_num, time)] = (
                time_line.start_remain_time, time_line.battle_time, record.total_damage,
            )
        temp_dict = {
            "group_id": self.group_id,
            "battle_log_id": time % 10000000,  # 这玩意居然会重复，受不了，直接取时间
            "name": record.user_name,
            "lap": record.lap_num,
            "boss": record.order_num,
            "damage": (
                self.damage_correction.record_damage(record)
                if allow_damage_correction else record.total_damage
            ),
            "time": time,
            "pcrid": pcrid,
            "remain_time": time_line.start_remain_time,
            "battle_time": time_line.battle_time,
            "flag": (
                1
                if time_line.battle_time < time_line.start_remain_time
                else (0.5 if time_line.start_remain_time < 90 else 0)
            ),
        }
        for i, unit in enumerate(record.units):
            temp_dict[f"unit{i+1}"] = unit.unit_id
            temp_dict[f"unit{i+1}_level"] = unit.unit_level
            temp_dict[f"unit{i+1}_damage"] = unit.damage
            temp_dict[f"unit{i+1}_rarity"] = unit.unit_rarity
            temp_dict[f"unit{i+1}_rank"] = unit.promotion_level
            temp_dict[f"unit{i+1}_unique_equip"] = (
                unit.unique_equip_slot[0].enhancement_level
                if unit.unique_equip_slot
                else 0
            )
        return RecordDao(**temp_dict)

    async def notice_text(self, order: int, lap: int, item: int) -> str:
        if not (info := await pcr_sqla.get_notice(item, self.group_id, order, lap)):
            return ""

        # 清除需通知成员
        await pcr_sqla.delete_notice(item, self.group_id, order, lap=lap)

        if item == NoticeType.apply.value:
            return ""

        notice_users = " ".join([f"[CQ:at,qq={notice.user_id}]" for notice in info])

        if item == NoticeType.subscribe.value:
            return f"{notice_users}\n你们预约的{order}王出现了"
        if item == NoticeType.tree.value:
            return "以下成员将自动下树：\n" + notice_users

    async def send_notice(self, types: List[int]):
        if NoticeType.subscribe.value in types:
            await anywhere_send(
                "\n".join(self.notice_subscribe), self.group_id, self.bot_id
            )
            self.notice_subscribe.clear()
        if NoticeType.dao.value in types:
            await anywhere_send(
                "\n".join(self.notice_dao[::-1]), self.group_id, self.bot_id
            )
            self.notice_dao.clear()
        if NoticeType.tree.value in types:
            await anywhere_send("\n".join(self.notice_tree), self.group_id, self.bot_id)
            self.notice_tree.clear()
        if NoticeType.fighter.value in types:
            await anywhere_send(
                "\n".join(self.notice_fighter), self.group_id, self.bot_id
            )
            self.notice_fighter.clear()

    async def refresh_boss(self, clan_battle_top: ClanBattleTopResponse) -> bool:
        change = False
        # 获取当前血量,当前王数
        for i, boss in enumerate(self.boss):
            current_boss = clan_battle_top.boss_info[i]
            # 通知预约
            if current_boss.current_hp and (
                subscribe_text := await self.notice_text(
                    current_boss.order_num,
                    current_boss.lap_num,
                    NoticeType.subscribe.value,
                )
            ):
                self.notice_subscribe.append(subscribe_text)
                # 查看当前出刀人数
            if (
                current_boss.current_hp != boss.current_hp
                or current_boss.lap_num != boss.lap_num
            ):
                change = True
                boss.refresh(current_boss.current_hp, current_boss.lap_num,
                             current_boss.order_num, current_boss.max_hp)
            if fighter_num := await self.refresh_fighter_num(
                current_boss.lap_num, current_boss.order_num
            ):
                self.notice_fighter.append(self.entries.describe(i + 1, int(time.time())))
        return change

    async def record_change(
        self, clan_battle_top: ClanBattleTopResponse, loop_num: int
    ) -> List[DamageHistory]:
        async with self.entry_lock:
            if loop_num != self.loop_num:
                raise CancelledError
            for history in sorted(clan_battle_top.damage_history or [], key=lambda h: h.create_time):
                self.entries.settle(history)
            await pcr_sqla.save_battle_entries(self.group_id, self.entries.dump())
            for order, boss in enumerate(self.boss, 1):
                boss.fighter_num = len(self.entries.bosses.get(str(order), {}).get('entries', []))
        if loop_num != self.loop_num:
            raise CancelledError
        histories = self.damage_correction.update(clan_battle_top)
        # Entry state only tracks in-progress attempts. Sync completed reports
        # separately before notices reuse their timings for carryover estimates.
        self.report_timings.clear()
        sync_ok = await self.add_record(loop_num)
        if loop_num != self.loop_num:
            raise CancelledError
        self.record_sync_ok = sync_ok
        if self.recovery_started_at is not None:
            self.recovery_live_keys.update(history_key(history) for history in histories)
            self.recovery_kills.update(history_key(history) for history in histories if history.kill)
        kills = []
        for history in histories:
            damage = self.damage_correction.history_damage(history)
            if history.kill:
                message = f"{history.name}对{history.lap_num}周目{history.order_num}王造成{damage}伤害并击破"
                key = history_key(history)
                timing = self.report_timings.get(key)
                seconds = None
                if timing is not None:
                    start, elapsed, raw = timing
                    seconds = estimate_carry_seconds(
                        self.damage_correction.cap_for(key), max(raw, history.damage), start, elapsed,
                    )
                if seconds is not None:
                    message += f"，预计返秒{seconds}s"
                self.notice_dao.append(message + '。')
            else:
                self.notice_dao.append(
                    f"{history.name}对{history.lap_num}周目{history.order_num}王造成了{damage}点伤害。"
                )
            # 通知挂树，清空申请出刀
            if history.kill:
                kills.append(history)
                if offtree_text := await self.notice_text(
                    history.order_num, 0, NoticeType.tree.value
                ):
                    self.notice_tree.append(offtree_text)
                await self.notice_text(history.order_num, 0, NoticeType.apply.value)

        self.dao_update_time = int(time.time())
        self.refresh_latest_time(clan_battle_top)
        return kills[::-1]

    async def finish_recovery_poll(self, top, sampled_at: int, loop_num: int):
        if not self.record_sync_ok or not self.clan_battle_id or loop_num != self.loop_num:
            return
        snapshot = status_snapshot(top, self.lap_num, self.period)
        if snapshot is None:
            return
        period_key = f"{self.clan_id}:{self.clan_battle_id}"
        if self.recovery_started_at is not None:
            saved = await pcr_sqla.get_monitor_recovery(self.group_id)
            first = not saved or saved.period_key != period_key or not saved.checked_at
            status_mode = saved.status_mode if saved else DEFAULT_RECOVERY_STATUS
            detail_mode = saved.detail_mode if saved else DEFAULT_RECOVERY_DETAIL
            changed = not first and saved.snapshot != snapshot
            records = []
            if not first and (status_mode or detail_mode) and self.recovery_started_at > saved.checked_at:
                records = [
                    record for record in await pcr_sqla.get_recovered_records(
                        self.group_id, saved.checked_at, self.recovery_started_at
                    )
                    if record_key(record) not in self.recovery_live_keys
                ]
            if loop_num != self.loop_num:
                return
            # Mark consumed before sending so notification retries cannot spam the group.
            self.recovery_started_at = None
            self.recovery_live_keys.clear()
            recovered_kills = self.recovery_kills
            self.recovery_kills = set()
            if records and detail_mode != RecoveryDetailMode.OFF:
                await self.send_recovered_records(detail_mode, records, recovered_kills)
            if loop_num == self.loop_num and should_send_status(
                status_mode, first=first, stage=self.period, changed=changed or bool(records)
            ):
                await anywhere_send(
                    f"【恢复监控 · 首领状态】\n{self.general_boss()}", self.group_id, self.bot_id
                )
        if loop_num == self.loop_num:
            await pcr_sqla.save_monitor_checkpoint(self.group_id, period_key, sampled_at, snapshot)

    async def send_recovered_records(self, mode, records, kills):
        if mode == RecoveryDetailMode.SUMMARY:
            messages = text_chunks("【恢复监控 · 出刀概要】", summary_lines(records))
        else:
            lines = detail_lines(records, kills)
            if mode == RecoveryDetailMode.FORWARD:
                try:
                    await send_record_forward(lines, self.group_id, self.bot_id)
                    return
                except Exception:
                    logger.warning(f"群 {self.group_id} 恢复战报合并转发失败，改用普通文本")
            messages = (
                (chunk for line in lines for chunk in text_chunks(DETAIL_HEADING, [line]))
                if mode == RecoveryDetailMode.EACH else text_chunks(DETAIL_HEADING, lines)
            )
        for message in messages:
            await anywhere_send(message, self.group_id, self.bot_id)

    async def send_boss_notice(
        self, previous_lap: int, previous_stage: str, kills: List[DamageHistory]
    ):
        if not kills and not (previous_lap and self.lap_num > previous_lap):
            return
        level = await pcr_sqla.get_boss_notice_level(self.group_id)
        if should_send_boss_notice(
            level, previous_lap, previous_stage, self.lap_num, self.period,
            [
                clan_boss_info.lap2stage(kill.lap_num)
                for kill in kills if kill.lap_num and kill.order_num
            ],
            bool(self.notice_subscribe or self.notice_tree),
        ):
            await anywhere_send(
                self.general_boss(include_lap=True), self.group_id, self.bot_id
            )

    async def reconcile_damage(self):
        # A detailed report can become visible after top was fetched in the
        # previous iteration. Fix that already-saved row as well as new inserts.
        pending = dict(self.damage_correction.pending_caps)
        if pending:
            await pcr_sqla.correct_kill_damage(self.group_id, pending)
            for key, cap in pending.items():
                if self.damage_correction.pending_caps.get(key) == cap:
                    del self.damage_correction.pending_caps[key]

    async def all_member(self):
        clan = await self.client.clan_info(self.clan_id)
        return {player.viewer_id: player.name for player in clan.clan.members
                if player.viewer_id and player.viewer_id > 0}

    async def refresh_member_roster(self, loop_num, *, force=False):
        now = int(time.time())
        if loop_num != self.loop_num or (not force and now < self.next_roster_refresh):
            return
        self.next_roster_refresh = now + 900
        try:
            members = await self.all_member()
            if not members or loop_num != self.loop_num:
                return
            self.members = members
            await pcr_sqla.save_clan_roster(self.group_id, self.monitor_platform, now, members)
        except Exception:
            logger.warning(f"群 {self.group_id} 刷新会战成员名单失败，将保留上次可用名单")

    def refresh_latest_time(self, clan_battle_top: ClanBattleTopResponse) -> int:
        self.latest_time = (
            clan_battle_top.damage_history[0].create_time
            if clan_battle_top.damage_history
            else 0
        )

    def general_boss(self, *, include_lap: bool = False) -> str:
        progress = f"{self.period}面{stage_dict[self.period]}阶段"
        if include_lap:
            progress += f"{self.lap_num}周目"
        return (
            f"当前进度：{progress}\n"
            + "\n".join(boss.boss_info() + ('\n' + detail if (detail := self.entries.describe(i, int(time.time()))) else '')
                        for i, boss in enumerate(self.boss, 1))
        )


class Boss:
    def __init__(self) -> None:
        self.stage = 0
        self.order = 0
        self.max_hp = 0
        self.lap_num = 0
        self.stage_num = 0
        self.current_hp = 0
        self.fighter_num = 0

    def refresh(self, current_hp, lap_num, order, max_hp):
        self.current_hp = current_hp
        self.lap_num = lap_num
        self.order = order
        self.max_hp = max_hp
        self.stage = clan_boss_info.lap2stage(lap_num)
        self.stage_num = stage_dict[self.stage]

    def boss_info(self):
        msg = f"{self.lap_num}周目{self.order}王: "
        if self.current_hp:
            msg += f"HP: {format_bignum(self.current_hp)}/{format_bignum(self.max_hp)} {format_precent(self.current_hp/self.max_hp)}"
        else:
            msg += "无法挑战"
        return msg


@dataclass
class ClanbattleItem:
    clan_info: ClanBattle
    loop_num: int


class PrioritizedQueryItem(PrioritizedQueryItemBase):
    data: ClanbattleItem


class ClanBattlePool(PoolBase):
    monitor_loop: Optional[asyncio.AbstractEventLoop] = None

    def init(self):
        self.monitor_loop = asyncio.get_running_loop()
        super().init()

    async def on_monitor_loop(self, callback, *args):
        loop = self.monitor_loop
        if loop is asyncio.get_running_loop():
            return await callback(*args)
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(callback(*args), loop))

    async def do_single(self, item: PrioritizedQueryItem):
        clan_info: ClanBattle = item.data.clan_info
        loop_num: int = item.data.loop_num
        async with ClanbattleHandle(clan_info, loop_num):
            if loop_num != clan_info.loop_num:
                raise CancelledError

            clan_info.loop_check = time.time()

            # 初始化
            sampled_at = int(time.time())
            clan_battle_top = await clan_info.get_clanbattle_top()
            if loop_num != clan_info.loop_num:
                raise CancelledError
            previous_lap, previous_stage = clan_info.lap_num, clan_info.period
            if clan_battle_top.lap_num:  # 接口偶尔不返回周目
                clan_info.lap_num = clan_battle_top.lap_num
                clan_info.period = clan_boss_info.lap2stage(clan_info.lap_num)
            clan_info.rank = clan_battle_top.period_rank

            await clan_info.refresh_boss(clan_battle_top)
            # Damage histories can change even when a snapshot's HP does not.
            kills = await clan_info.record_change(clan_battle_top, loop_num)
            await clan_info.send_notice([NoticeType.dao.value])

            async def finish_poll():
                await clan_info.reconcile_damage()
                try:
                    await clan_info.finish_recovery_poll(clan_battle_top, sampled_at, loop_num)
                except Exception:
                    logger.exception(f"群 {clan_info.group_id} 恢复通报或保存检查点失败")

            recovering = clan_info.recovery_started_at is not None
            if recovering:
                # Do not let a live boss status get ahead of the recovered battle reports.
                await finish_poll()
                if loop_num != clan_info.loop_num:
                    return
            await clan_info.send_boss_notice(previous_lap, previous_stage, kills)
            await clan_info.send_notice(
                [NoticeType.subscribe.value, NoticeType.tree.value, NoticeType.fighter.value]
            )
            if not recovering:
                await finish_poll()
            await clan_info.refresh_member_roster(loop_num)
            clan_info.error_count = 0
        asyncio.create_task(
            self.add_task(
                PrioritizedQueryItem(data=ClanbattleItem(clan_info, loop_num)),
                int(time.time() - clan_info.loop_check),
                True,
                f"会战群{str(clan_info.group_id)}",
            )
        )


class ClanbattleHandle:
    def __init__(self, clan_info: ClanBattle, loop_num: int) -> None:
        self.clan_info = clan_info
        self.loop_num = loop_num

    async def __aenter__(self):
        run_group[self.clan_info.group_id] = self.clan_info.bot_id
        self.clan_info.loop_check = time.time()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            return

        self.clan_info.loop_check = 0
        if self.clan_info.group_id in run_group:
            del run_group[self.clan_info.group_id]

        if self.loop_num != self.clan_info.loop_num:
            self.clan_info.dao_update_time = int(time.time())
            await anywhere_send(
                f"#编号HN000{self.loop_num}监控已关闭",
                self.clan_info.group_id,
                self.clan_info.bot_id,
            )
            return

        if not await check_client(self.clan_info.client):
            self.clan_info.dao_update_time = int(time.time())
            await anywhere_send(
                "当前账号被顶号，出刀监控已退出",
                self.clan_info.group_id,
                self.clan_info.bot_id,
            )
            return

        if self.clan_info.error_count > 3:
            self.clan_info.error_count = 0
            self.clan_info.dao_update_time = int(time.time())
            await anywhere_send(
                f"超过最大重试次数，出刀监控已退出,{exc_value}: {traceback}",
                self.clan_info.group_id,
                self.clan_info.bot_id,
            )
            return

        logger.error(
            f"公会战{self.clan_info.user_id}发生错误，{exc_value}: {traceback}"
        )
        print(format_exc())
        self.clan_info.loop_check = time.time()
        self.clan_info.error_count += 1
        run_group[self.clan_info.group_id] = self.clan_info.bot_id
        return True
