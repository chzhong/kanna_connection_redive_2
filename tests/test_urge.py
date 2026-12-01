import importlib
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "urge_fixture"
for key, directory in ((PACKAGE, ROOT), (PACKAGE + ".clanbattle", ROOT / "clanbattle")):
    package = ModuleType(key)
    package.__path__ = [str(directory)]
    sys.modules[key] = package
BEIJING = timezone(timedelta(hours=8))


def pcr_date(stamp):
    return ((datetime.fromtimestamp(stamp, BEIJING) - timedelta(hours=5))
            .replace(hour=5, minute=0, second=0, microsecond=0))


dal = ModuleType(PACKAGE + ".database.dal")
dal.pcr_date = pcr_date
sys.modules[dal.__name__] = dal
urge = importlib.import_module(PACKAGE + ".clanbattle.urge")


def local(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=BEIJING)


class UrgeRulesTest(unittest.TestCase):
    def test_opening_thresholds_and_d_stage(self):
        base = dict.fromkeys(range(15), 0)
        self.assertEqual(urge.reminder_policy(1, 8, "C", 3, base), [
            ("all", "会战开始了，请各位记得出刀。当前3阶段3周目。"),
        ])
        self.assertEqual(urge.reminder_policy(1, 8, "C", 3, {**base, 1: 1})[0][0], "zero")
        on_d = {**dict.fromkeys(range(11), 0), **dict.fromkeys(range(11, 30), 1)}
        self.assertEqual([kind for kind, _ in urge.reminder_policy(1, 8, "D", 23, on_d)], ["zero", "partial"])

    def test_middle_days_and_final_day_twenty_hour_override(self):
        base = {**dict.fromkeys(range(14), 3), 15: 1, 16: 0}
        enough = {**base, 14: 3}
        for day in (2, 3, 4):
            self.assertEqual(urge.reminder_policy(day, 10, "D", 31, base)[0][0], "all")
            self.assertEqual([kind for kind, _ in urge.reminder_policy(day, 10, "D", 31, enough)],
                             ["zero", "partial"])
        self.assertEqual(urge.reminder_policy(5, 19, "D", 31, base)[0][0], "all")
        self.assertEqual([kind for kind, _ in urge.reminder_policy(5, 19, "D", 31, enough)], ["zero", "partial"])
        for counts in (base, enough):
            self.assertEqual(urge.reminder_policy(5, 20, "D", 31, counts)[0][0], "unfinished")
        self.assertEqual(urge.reminder_policy(5, 20, "D", 31, {1: 3}), [])

    def test_calendar_uses_0500_and_ends_at_midnight(self):
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "master.db")
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE clan_battle_period (clan_battle_id INT, start_time TEXT, end_time TEXT);"
                    "INSERT INTO clan_battle_period VALUES (101, '2026/11/25 5:00:00', '2026/11/29 23:59:59');"
                )
                with patch.dict("os.environ", {"KCRR_CLAN_BATTLE_MASTER": path}):
                    window = urge.master_window(101, 1, local(29, 20))
            finally:
                conn.close()
        for now, expected in ((local(25, 4, 59), None), (local(25, 5), 1),
                              (local(26, 4, 59), 1), (local(26, 5), 2),
                              (local(29, 20), 5), (local(30, 0), None)):
            with self.subTest(now=now):
                self.assertEqual(urge.battle_day(now, window, [], 99), expected)
        self.assertEqual(urge.battle_day(local(25, 6), None, [], 1), 1)
        self.assertIsNone(urge.battle_day(local(25, 12), None, [NS(lap=2, time=local(25, 6).timestamp())], 2))
        self.assertEqual(urge.battle_day(
            local(26, 4), None, [NS(lap=1, time=local(25, 6).timestamp())], 21,
        ), 1)


class UrgeMappingTest(unittest.IsolatedAsyncioTestCase):
    async def test_late_day_uses_group_mapping_and_deduplicates_qq(self):
        today = local(29, 20).timestamp()
        db = NS(
            get_all_records=AsyncMock(),
            get_day_rcords=AsyncMock(return_value=[
                *[NS(pcrid=102, time=today - 5, flag=0) for _ in range(3)],
                NS(pcrid=103, time=today - 5, flag=0.5),
                NS(pcrid=104, time=local(29, 4, 59).timestamp(), flag=0),
                NS(pcrid=105, time=today + 10, flag=0),
            ]),
            query_accounts_by_users=AsyncMock(return_value=[
                NS(user_id=1, platform=1, viewer_id=101), NS(user_id=2, platform=1, viewer_id=102),
            ]),
            get_clan_player_links=AsyncMock(return_value=[
                NS(user_id=1, viewer_id=103), NS(user_id=3, viewer_id=103),
                NS(user_id=4, viewer_id=104), NS(user_id=5, viewer_id=105),
            ]),
        )
        current = NS(clan_battle_id=101, record_sync_ok=True, lap_num=41, period="D",
                     members=dict.fromkeys(range(101, 106), "成员"), monitor_platform=1, loop_check=today - 5)
        with patch.object(urge, "master_window", return_value=(local(25, 5), local(29, 23, 59))):
            messages = await urge.prepare_reminders(db, current, 55, AsyncMock(return_value=[1, 2, 3, 4]),
                                                    timestamp=today)
        self.assertEqual(messages, ["[CQ:at,qq=1] [CQ:at,qq=3] [CQ:at,qq=4] 今天是会战最后一天，时间不早了，请抽空把刀出完。"])
        db.get_clan_player_links.assert_awaited_once_with(55, [1, 2, 3, 4])
        db.get_all_records.assert_not_awaited()

    def test_user_with_zero_and_partial_accounts_is_not_tagged_twice(self):
        counts = {101: 0, 102: 0.5, 103: 3}
        rules = urge.reminder_policy(1, 9, "D", 30, counts)
        messages = urge.render_reminders(rules, counts, {1: [101, 102], 2: [102], 3: [103]})
        self.assertEqual(messages, [
            "[CQ:at,qq=1] D面了，尽快来出刀。",
            "[CQ:at,qq=2] D面了，记得把剩余的刀出完。满补的注意协商避免撞刀。",
        ])
