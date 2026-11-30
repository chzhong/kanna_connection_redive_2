"""One-time monitor recovery policies and message formatting."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from enum import IntEnum
import json


class RecoveryStatusMode(IntEnum):
    OFF = 0
    D_CHANGED = 1
    D_ALWAYS = 2
    CHANGED = 3
    ALWAYS = 4


class RecoveryDetailMode(IntEnum):
    OFF = 0
    SUMMARY = 1
    FORWARD = 2
    TEXT = 3
    EACH = 4


DEFAULT_RECOVERY_STATUS = RecoveryStatusMode.D_CHANGED
DEFAULT_RECOVERY_DETAIL = RecoveryDetailMode.TEXT
TEXT_BYTE_LIMIT = 1500
DETAIL_HEADING = "【恢复监控 · 出刀详情】"


def status_snapshot(top, lap, stage):
    bosses = top.boss_info or []
    if not lap or not stage or len(bosses) != 5 or any(
        not boss.lap_num or not isinstance(boss.current_hp, int) or boss.current_hp < 0
        for boss in bosses
    ):
        return None
    if {boss.order_num for boss in bosses} != {1, 2, 3, 4, 5}:
        return None
    return json.dumps([lap, stage, sorted(
        (boss.order_num, boss.lap_num, boss.current_hp) for boss in bosses
    )], separators=(",", ":"))


def should_send_status(mode, *, first, stage, changed):
    if mode == RecoveryStatusMode.OFF:
        return False
    if first or mode == RecoveryStatusMode.ALWAYS:
        return True
    if mode == RecoveryStatusMode.D_ALWAYS:
        return stage == "D"
    if mode == RecoveryStatusMode.D_CHANGED:
        return stage == "D" and changed
    return mode == RecoveryStatusMode.CHANGED and changed


def record_key(record):
    return record.pcrid, record.lap, record.boss, record.time


def record_name(record):
    return " ".join(str(record.name or record.pcrid).split())[:80]


def summary_lines(records):
    # Count actual battle records, not an inferred remaining-knife balance.
    counts = Counter(record.pcrid for record in records)
    names = {record.pcrid: record_name(record) for record in records}
    return [f"{names[pcrid]}：{count} 刀" for pcrid, count in counts.items()]


def detail_lines(records, kills):
    local = timezone(timedelta(hours=8))
    flags = {0: "完整刀", 1: "尾刀", 0.5: "补偿刀"}
    lines = []
    for record in records:
        time = datetime.fromtimestamp(record.time, local).strftime("%m-%d %H:%M:%S")
        knife = flags.get(record.flag, "未知刀型")
        defeat = " 并击破" if record_key(record) in kills else ""
        lines.append(
            f"{time} {record_name(record)}｜{record.lap}周目{record.boss}王｜"
            f"{record.damage:,}伤害{defeat}｜{knife} {record.battle_time}s"
        )
    return lines


def escape_cq(text):
    return text.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")


def text_chunks(heading, lines, limit=TEXT_BYTE_LIMIT):
    """Keep each record intact; the budget applies after escaping CQ syntax."""
    batch = []
    size = len(heading.encode("utf-8"))
    heading_size = size
    for line in lines:
        safe = escape_cq(line)
        line_size = len(safe.encode("utf-8")) + 1
        if batch and size + line_size > limit:
            yield "\n".join([heading, *batch])
            batch, size = [], heading_size
        batch.append(safe)
        size += line_size
    if batch:
        yield "\n".join([heading, *batch])


async def recent_battle_logs(get_page, since, newest_first=None):
    """Find pages touching the stored watermark, even if the display order differs."""
    first = await get_page(1)
    if first.battle_list is None:
        raise RuntimeError("出刀日志尚不可用")
    if not first.battle_list:
        return [], newest_first
    last_page = first.max_page or 1
    pages = {1: first}
    if last_page > 1 and newest_first is None:
        pages[last_page] = await get_page(last_page)
        last = pages[last_page].battle_list
        if not last:
            raise RuntimeError("出刀日志分页在读取中变化")
        newest_first = max(r.battle_end_time for r in first.battle_list) >= max(
            r.battle_end_time for r in last
        )
    order = range(1, last_page + 1) if newest_first is not False else range(last_page, 0, -1)
    records = {}
    for page in order:
        result = pages.get(page) or await get_page(page)
        if not result.battle_list:
            raise RuntimeError("出刀日志分页在读取中变化")
        if max(r.battle_end_time for r in result.battle_list) < since:
            break
        for record in result.battle_list:
            if record.battle_end_time >= since:
                key = (record.battle_log_id, record.target_viewer_id, record.lap_num,
                       record.order_num, record.battle_end_time)
                records.setdefault(key, record)
    return sorted(records.values(), key=lambda r: r.battle_end_time), newest_first
