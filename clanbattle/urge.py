"""Choose explicit reminder messages without changing the existing 催刀 report."""

import asyncio
import json
import os
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..basedata import Platform, stage_dict
from ..database.dal import pcr_date
from ..util.clan_identity import ClanPlayers, Player

BEIJING = timezone(timedelta(hours=8))
ALL = "all"
LAST_DAY = "今天是会战最后一天，23:59就结束"


class UrgeUnavailable(ValueError):
    pass


def reminder_policy(day, hour, stage, lap, counts):
    """Return (recipient class, text), in priority order."""
    if not counts or all(count >= 3 for count in counts.values()):
        return []
    full = sum(count >= 3 for count in counts.values())
    zero = sum(count == 0 for count in counts.values())
    if day == 1:
        if stage_dict.get(stage, 0) >= stage_dict["D"]:
            return [
                ("zero", "D面了，尽快来出刀。"),
                ("partial", "D面了，记得把剩余的刀出完。满补的注意协商避免撞刀。"),
            ]
        return [(ALL if zero >= 15 else "zero",
                 f"会战开始了，请各位记得出刀。当前{stage_dict[stage]}阶段{lap}周目。")]
    if day == 5:
        if hour >= 20:
            return [("unfinished", "今天是会战最后一天，时间不早了，请抽空把刀出完。")]
        if full < 15:
            return [(ALL, f"{LAST_DAY}，得空都早点来出刀。")]
        return [("zero", f"{LAST_DAY}，有空就早点来出刀。"), ("partial", "请尽快出完。")]
    if 2 <= day <= 4:
        if full < 15:
            return [(ALL, "大家得空都早点来出刀。")]
        return [("zero", "来出刀。"), ("partial", "记得出完。")]
    return []


def render_reminders(rules, counts, recipients):
    by_class = defaultdict(set)
    for qq, uids in recipients.items():
        relevant = [counts[uid] for uid in uids if uid in counts]
        if relevant and min(relevant) < 3:
            by_class["zero" if min(relevant) == 0 else "partial"].add(qq)
            by_class["unfinished"].add(qq)
    messages = []
    for kind, text in rules:
        if kind == ALL:
            messages.append(f"[CQ:at,qq=all] {text}")
        elif members := by_class[kind]:
            ats = " ".join(f"[CQ:at,qq={qq}]" for qq in sorted(members))
            messages.append(f"{ats} {text}")
    return messages


def master_window(battle_id, platform, now):
    configured = os.environ.get("KCRR_CLAN_BATTLE_MASTER")
    paths = [Path(configured).expanduser()] if configured else []
    if platform in (Platform.b_id.value, Platform.qu_id.value):
        modules = Path(__file__).resolve().parents[2]
        paths += sorted((modules / "pcrdata/cache/db").glob("*.db"), reverse=True)[:3]
        paths += sorted((Path.home() / ".hoshino/pcr_roster").glob("master-*.db"), reverse=True)[:3]
        paths += sorted((modules / "autopcr/cache/db").glob("*.db"), reverse=True)[:3]
    for path in paths:
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                rows = conn.execute(
                    "SELECT start_time, end_time FROM clan_battle_period WHERE clan_battle_id=?",
                    (battle_id,),
                ).fetchall()
            windows = [
                tuple(datetime.strptime(v, "%Y/%m/%d %H:%M:%S").replace(tzinfo=BEIJING) for v in row)
                for row in rows
            ]
        except (OSError, sqlite3.Error, TypeError, ValueError):
            continue
        if windows:
            return next((window for window in windows if window[0] <= now <= window[1]),
                        max(windows))
    return None


def battle_day(now, window, records, lap):
    if window:
        start, end = window
        if not start <= now <= end:
            return None
        day = (pcr_date(now.timestamp()) - pcr_date(start.timestamp())).days + 1
        return day if 1 <= day <= 5 else None
    current = pcr_date(now.timestamp())
    oldest = (current - timedelta(days=4)).timestamp()
    # Without a calendar, infer the opening day only from a known start (lap 1),
    # not from the monitor's restart date or an arbitrary mid-battle record.
    openings = [row.time for row in records if row.lap == 1 and oldest <= row.time <= now.timestamp()]
    if not openings:
        return 1 if lap == 1 and not any(oldest <= row.time <= now.timestamp() for row in records) else None
    start = pcr_date(min(openings))
    day = (current - start).days + 1
    return day if 1 <= day <= 5 and (day < 5 or now.date() == current.date()) else None


async def prepare_reminders(db, current, group_id, get_qq_ids, *, timestamp=None):
    if (not current or not current.record_sync_ok or not current.lap_num
            or not isinstance(stage_dict.get(current.period), int)):
        raise UrgeUnavailable("请先启动会战监控并等待战报同步，再发送催刀提醒。")
    timestamp = time.time() if timestamp is None else timestamp
    if not current.loop_check or timestamp - current.loop_check > 180:
        raise UrgeUnavailable("会战监控未运行或战报可能已过期，请恢复监控后再发送催刀提醒。")
    roster = current.members
    if not roster:
        saved = await db.get_clan_roster(group_id)
        roster = {int(uid): name for uid, name in json.loads(saved.members).items()} if saved else {}
    if not roster:
        raise UrgeUnavailable("没有本公会游戏成员名单，暂不能发送催刀提醒。")
    now = datetime.fromtimestamp(timestamp, BEIJING)
    window = await asyncio.to_thread(master_window, current.clan_battle_id, current.monitor_platform, now)
    records = [] if window else await db.get_all_records(group_id)
    day = battle_day(now, window, records, current.lap_num)
    if day is None:
        raise UrgeUnavailable("无法确认当前处于会战第几天，未发送 @ 提醒。可使用普通催刀，或检查游戏主数据库是否已更新。")
    start = pcr_date(timestamp).timestamp()
    counts = dict.fromkeys(roster, 0.0)
    for row in await db.get_day_rcords(int(timestamp), group_id):
        if row.pcrid in counts and start <= row.time <= timestamp:
            counts[row.pcrid] += 1 if row.flag == 0 else 0.5
    rules = reminder_policy(day, now.hour, current.period, current.lap_num, counts)
    if not rules:
        return []
    if rules[0][0] == ALL:
        return render_reminders(rules, counts, {})
    kinds = {kind for kind, _ in rules}
    if not kinds.intersection("zero" if count == 0 else "partial"
                              for count in counts.values() if count < 3) and "unfinished" not in kinds:
        raise UrgeUnavailable("没有符合当前催刀规则的成员。")

    qq_ids = sorted({int(uid) for uid in await get_qq_ids() if str(uid).isascii() and str(uid).isdecimal() and int(uid) > 0})
    if not qq_ids:
        raise UrgeUnavailable("无法获取当前 QQ 群成员，未发送定向提醒。")
    accounts, manual = defaultdict(list), defaultdict(set)
    for account in await db.query_accounts_by_users(qq_ids):
        accounts[account.user_id].append(account)
    for link in await db.get_clan_player_links(group_id, qq_ids):
        manual[link.user_id].add(link.viewer_id)
    players = ClanPlayers({uid: Player(name=name) for uid, name in roster.items()}, current.monitor_platform)
    recipients = {
        qq: [int(link["viewer_id"]) for link in players.linked(accounts[qq], manual[qq])]
        for qq in qq_ids
    }
    messages = render_reminders(rules, counts, recipients)
    if not messages:
        raise UrgeUnavailable("没有找到符合条件且已关联游戏号的 QQ 群成员，未发送定向提醒。")
    return messages
