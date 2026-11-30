import ast
import asyncio
import json
import time
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


ROOT = Path(__file__).resolve().parents[1]
SPEC = spec_from_file_location("entry_tracker", ROOT / "clanbattle" / "entry_tracker.py")
TRACKER = module_from_spec(SPEC)
SPEC.loader.exec_module(TRACKER)
EntryTracker = TRACKER.EntryTracker


class ChallengeEntriesTest(unittest.TestCase):
    def test_old_snapshot_has_stable_ids_even_for_entries_in_same_second(self):
        legacy = json.dumps({
            "period": "1:2",
            "bosses": {"2": {"lap": 31, "count": 2, "entries": [
                {"lap": 31, "time": 100},
                {"lap": 31, "time": 100},
            ]}},
        })
        tracker = EntryTracker.restore(legacy)
        first, second = tracker.active_entries()
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(EntryTracker.restore(legacy).active_entries(), [first, second])
        self.assertEqual(tracker.clear_entries(first["id"]), [first])
        self.assertEqual(EntryTracker.restore(tracker.dump()).active_entries(), [second])

    def test_clear_keeps_observed_counts_and_settlement_metadata(self):
        tracker = EntryTracker("1:2")
        tracker.observe(1, 31, 2, 100)
        tracker.observe(2, 30, 1, 100)
        tracker.settle(SimpleNamespace(
            history_id=90, viewer_id=17, lap_num=30, order_num=2, create_time=110, kill=True,
        ))
        first, second = tracker.active_entries()
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(tracker.clear_entries("not-found"), [])
        self.assertEqual(tracker.clear_entries(), [first, second])
        restored = EntryTracker.restore(tracker.dump())
        self.assertEqual(restored.settled, tracker.settled)
        self.assertEqual(restored.defeated, {"2:30"})
        self.assertFalse(restored.observe(1, 31, 2, 115))
        self.assertTrue(restored.observe(1, 31, 3, 120))
        self.assertEqual([(e["boss"], e["time"]) for e in restored.active_entries()], [(1, 120)])


class ChallengeMonitorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        model = ast.parse((ROOT / "clanbattle" / "model.py").read_text(encoding="utf-8"))
        clan = next(node for node in model.body if isinstance(node, ast.ClassDef) and node.name == "ClanBattle")
        method = next(node for node in clan.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "clear_challenges")
        self.tracker = EntryTracker("1:2")
        self.tracker.observe(1, 31, 2, 100)
        self.db = SimpleNamespace(
            get_battle_entries=AsyncMock(return_value=self.tracker.dump()),
            save_battle_entries=AsyncMock(),
        )
        scope = dict(EntryTracker=EntryTracker, pcr_sqla=self.db, time=time)
        exec(compile(ast.Module(body=[method], type_ignores=[]), "entry_monitor", "exec"), scope)
        self.clear = scope["clear_challenges"]
        self.monitor = SimpleNamespace(
            group_id=123, entry_lock=asyncio.Lock(), entries=self.tracker,
            boss=[SimpleNamespace(fighter_num=2)], notice_fighter=["1王当前有2人出刀", "其他通知"],
        )

    async def test_live_removal_updates_counters_and_pending_challenge_notification(self):
        entry_id = self.tracker.active_entries()[0]["id"]
        self.assertEqual(await self.clear(self.monitor, entry_id), 1)
        self.db.save_battle_entries.assert_awaited_once()
        gid, saved = self.db.save_battle_entries.await_args.args
        self.assertEqual(gid, 123)
        self.assertEqual(EntryTracker.restore(saved).active_entries(), self.monitor.entries.active_entries())
        self.assertEqual(self.monitor.boss[0].fighter_num, 1)
        self.assertTrue(self.monitor.notice_fighter[0].startswith("1王当前有1人出刀"))

        self.assertEqual(await self.clear(self.monitor, entry_id), 0)
        self.db.save_battle_entries.assert_awaited_once()
        self.assertEqual(await self.clear(self.monitor), 1)
        self.assertEqual(self.monitor.boss[0].fighter_num, 0)
        self.assertEqual(self.monitor.notice_fighter, ["其他通知"])

    async def test_uninitialized_monitor_uses_saved_state_and_write_failure_is_safe(self):
        self.monitor.entries = EntryTracker("")
        self.db.save_battle_entries.side_effect = RuntimeError("write failed")
        with self.assertRaises(RuntimeError):
            await self.clear(self.monitor)
        self.db.get_battle_entries.assert_awaited_once_with(123)
        self.assertEqual(self.monitor.entries.period, "")
        self.assertEqual(self.monitor.boss[0].fighter_num, 2)
        self.assertEqual(self.monitor.notice_fighter, ["1王当前有2人出刀", "其他通知"])
