from enum import IntEnum


class BossNoticeLevel(IntEnum):
    MANUAL = 0
    REMINDER = 1
    STAGE = 2
    D_LAP = 3
    D_KILL = 4
    LAP = 5
    KILL = 6


BOSS_NOTICE_NAMES = (
    "手动", "需要通知时", "阶段切换", "D面新周目", "D面首领击杀", "新周目", "首领击杀",
)


def parse_boss_notice_level(value):
    value = value.strip()
    if value in BOSS_NOTICE_NAMES:
        return BOSS_NOTICE_NAMES.index(value)
    value = value.removesuffix("级")
    if len(value) == 1 and value.isdecimal() and int(value) < len(BOSS_NOTICE_NAMES):
        return int(value)
    return None


def should_send_boss_notice(level, previous_lap, previous_stage, lap, stage, kills, has_reminders):
    """Determine whether to send a snapshot; kills carry their own stages."""
    if any(
        level >= BossNoticeLevel.KILL
        or (level >= BossNoticeLevel.D_KILL and kill_stage == "D")
        or (level >= BossNoticeLevel.REMINDER and has_reminders)
        for kill_stage in kills
    ):
        return True
    return bool(previous_lap and lap > previous_lap and (
        (level >= BossNoticeLevel.STAGE and previous_stage and stage != previous_stage)
        or level >= BossNoticeLevel.LAP
        or (level >= BossNoticeLevel.D_LAP and stage == "D")
    ))
