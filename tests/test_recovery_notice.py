import ast
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = spec_from_file_location("recovery_notice", ROOT / "clanbattle" / "recovery_notice.py")
notice = module_from_spec(SPEC)
SPEC.loader.exec_module(notice)


def record(timestamp, name="成员", pcrid=1):
    return NS(pcrid=pcrid, lap=30, boss=2, time=timestamp, name=name,
              damage=100000000, flag=0.5, battle_time=60)


def top(hp=900):
    return NS(boss_info=[NS(order_num=i, lap_num=30, current_hp=hp) for i in range(1, 6)])


class RecoveryPolicyTest(unittest.TestCase):
    def test_modes_and_first_monitor(self):
        situations = (("C", True), ("C", False), ("D", True), ("D", False))
        rules = ([], [2], [2, 3], [0, 2], [0, 1, 2, 3])
        for mode, expected in enumerate(rules):
            for index, (stage, changed) in enumerate(situations):
                self.assertEqual(notice.should_send_status(mode, first=False, stage=stage, changed=changed),
                                 index in expected)
                self.assertEqual(notice.should_send_status(mode, first=True, stage=stage, changed=changed),
                                 mode != 0)

    def test_text_chunks_are_bounded_and_escape_cq(self):
        lines = ["长中文" * 12 + "[CQ:at,qq=all]"] * 50
        messages = list(notice.text_chunks(notice.DETAIL_HEADING, lines))
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(msg.encode()) <= notice.TEXT_BYTE_LIMIT for msg in messages))
        self.assertEqual(sum(msg.count("&#91;CQ:") for msg in messages), len(lines))


class RecoveryPollTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = ast.parse((ROOT / "clanbattle" / "model.py").read_text(encoding="utf-8"))
        methods = [node for cls in source.body if isinstance(cls, ast.ClassDef) and cls.name == "ClanBattle"
                   for node in cls.body if isinstance(node, ast.AsyncFunctionDef)
                   and node.name in ("finish_recovery_poll", "send_recovered_records", "add_record")]
        self.db = NS(get_monitor_recovery=AsyncMock(), get_recovered_records=AsyncMock(),
                     save_monitor_checkpoint=AsyncMock(), get_latest_time=AsyncMock(return_value=10),
                     get_record_keys_at=AsyncMock(return_value=set()), add_record=AsyncMock())
        self.send, self.forward = AsyncMock(), AsyncMock()
        scope = vars(notice).copy()
        scope.update(pcr_sqla=self.db, anywhere_send=self.send, send_record_forward=self.forward,
                     logger=Mock(), CancelledError=type("CancelledError", (Exception,), {}))
        exec(compile(ast.Module(body=methods, type_ignores=[]), "recovery_methods", "exec"), scope)
        self.clan = type("ClanStub", (), {method.name: scope[method.name] for method in methods})()
        self.clan.__dict__.update(
            record_sync_ok=True, clan_battle_id=42, loop_num=1, group_id=55, bot_id=66, clan_id=77,
            lap_num=30, period="D", recovery_started_at=20, recovery_live_keys=set(),
            recovery_kills=set(), general_boss=lambda: "首领状态",
        )

    async def test_first_or_new_battle_never_dumps_history(self):
        self.db.get_monitor_recovery.return_value = NS(period_key="77:41", checked_at=10,
                                                       status_mode=1, detail_mode=3)
        self.clan.period = "C"
        await self.clan.finish_recovery_poll(top(), 22, 1)
        self.send.assert_awaited_once_with("【恢复监控 · 首领状态】\n首领状态", 55, 66)
        self.db.get_recovered_records.assert_not_awaited()
        self.db.save_monitor_checkpoint.assert_awaited_once()

    async def test_recovery_excludes_live_messages_is_once_and_waits_for_sync(self):
        self.db.get_monitor_recovery.return_value = NS(
            period_key="77:42", checked_at=10, status_mode=1, detail_mode=3,
            snapshot=notice.status_snapshot(top(), 30, "D"),
        )
        overdue, live = record(13, "仅补报"), record(18, "实时已报", 2)
        self.db.get_recovered_records.return_value = [overdue, live]
        self.clan.recovery_live_keys.add(notice.record_key(live))
        self.clan.recovery_kills.add(notice.record_key(overdue))
        self.clan.record_sync_ok = False
        await self.clan.finish_recovery_poll(top(), 22, 1)
        self.send.assert_not_awaited()
        self.db.save_monitor_checkpoint.assert_not_awaited()
        self.clan.record_sync_ok = True
        await self.clan.finish_recovery_poll(top(), 23, 1)
        await self.clan.finish_recovery_poll(top(), 28, 1)
        self.db.get_recovered_records.assert_awaited_once_with(55, 10, 20)
        contents = [call.args[0] for call in self.send.await_args_list]
        self.assertEqual(len(contents), 2)
        self.assertIn("仅补报", contents[0])
        self.assertIn("并击破", contents[0])
        self.assertNotIn("实时已报", contents[0])
        self.assertEqual(contents[1], "【恢复监控 · 首领状态】\n首领状态")
        self.assertEqual(self.db.save_monitor_checkpoint.await_count, 2)

    async def test_forwarded_details_arrive_before_status_and_stop_cancels_status(self):
        self.db.get_monitor_recovery.return_value = NS(
            period_key="77:42", checked_at=10, status_mode=1, detail_mode=2,
            snapshot=notice.status_snapshot(top(), 30, "D"),
        )
        self.db.get_recovered_records.return_value = [record(13), record(14, "另一成员", 2)]
        order = Mock()
        order.attach_mock(self.forward, "forward")
        order.attach_mock(self.send, "send")
        await self.clan.finish_recovery_poll(top(), 22, 1)
        self.assertEqual([call[0] for call in order.mock_calls], ["forward", "send"])
        self.assertEqual(len(self.forward.await_args.args[0]), 2)
        self.assertIn("首领状态", self.send.await_args.args[0])

        async def stop_during_forward(*args):
            self.clan.loop_num += 1

        self.clan.recovery_started_at = 20
        self.forward.side_effect = stop_during_forward
        self.send.reset_mock()
        self.db.save_monitor_checkpoint.reset_mock()
        await self.clan.finish_recovery_poll(top(), 22, 1)
        self.send.assert_not_awaited()
        self.db.save_monitor_checkpoint.assert_not_awaited()

    async def test_summary_each_and_forward_fallback(self):
        entries = [record(15), record(16), record(16, "另一成员", 2)]
        await self.clan.send_recovered_records(1, entries, set())
        summary = self.send.await_args.args[0]
        self.assertIn("成员：2 刀", summary)
        self.assertIn("另一成员：1 刀", summary)
        self.assertNotIn("伤害", summary)
        self.send.reset_mock()
        await self.clan.send_recovered_records(4, entries, set())
        self.assertEqual(self.send.await_count, 3)
        self.send.reset_mock()
        self.forward.side_effect = RuntimeError
        await self.clan.send_recovered_records(2, entries, set())
        self.forward.assert_awaited_once()
        self.assertEqual(len(self.forward.await_args.args[0]), 3)
        self.send.assert_awaited_once()

    async def test_failed_timeline_does_not_commit_a_partial_batch(self):
        sample = lambda timestamp: NS(battle_end_time=timestamp, battle_log_id=timestamp, target_viewer_id=1,
                                      lap_num=30, order_num=2)
        self.clan.battle_log_newest_first = None
        self.clan.get_battle_log = AsyncMock(return_value=NS(max_page=1, battle_list=[sample(12), sample(11)]))
        self.clan.damage_correction = Mock()
        self.clan.general_single_record = AsyncMock(side_effect=[record(11), RuntimeError()])
        self.assertFalse(await self.clan.add_record(1))
        self.db.add_record.assert_not_awaited()

    async def test_pagination_finds_missed_records_in_either_order(self):
        rows = lambda *times: [NS(battle_end_time=t, battle_log_id=t, target_viewer_id=1,
                                  lap_num=30, order_num=2) for t in times]
        pages = [rows(20, 19), rows(18, 17), rows(16, 15)]
        for ordered in (pages, pages[::-1]):
            async def get_page(index):
                return NS(max_page=len(ordered), battle_list=ordered[index - 1])
            records, _ = await notice.recent_battle_logs(get_page, 17)
            self.assertEqual([r.battle_end_time for r in records], [17, 18, 19, 20])


class MonitorStartNoticeTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def handler(path, name, scope):
        source = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        fn = next(node for node in source.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
        fn.decorator_list = []
        exec(compile(ast.Module(body=[fn], type_ignores=[]), path, "exec"), scope)
        return scope[name]

    def stubs(self, order):
        async def send(message, *_):
            order.append(message)

        async def login(account, *_):
            order.append("query")
            return account

        async def initialize(*_, **kwargs):
            order.append("init")

        async def enqueue(_):
            order.append("queue")

        async def on_monitor_loop(callback):
            return await callback()

        return dict(
            query=login, ClanBattle=lambda _: NS(loop_num=1, init=initialize),
            clanbattle_info={}, clanbattle_pool=NS(add_task=enqueue, on_monitor_loop=on_monitor_loop),
            ClanbattleItem=lambda *args: args, PrioritizedQueryItem=NS, anywhere_send=send,
        )

    async def test_qq_start_announces_before_queue(self):
        order = []
        scope = self.stubs(order)
        scope.update(HoshinoBot=object, CQEvent=object, Account=object)
        handler = self.handler("clanbattle/__init__.py", "clanbattle_monitor", scope)

        async def qq_send(_, message):
            order.append(message)

        await handler(NS(send=qq_send), NS(group_id=55, self_id=66), NS(name="监控人"), 123)
        self.assertIn("正在登录", order[0])
        self.assertEqual(order[1:3], ["query", "init"])
        self.assertIn("登录成功，开始监控", order[3])
        self.assertEqual(order[4:], ["queue"])

    async def test_web_start_announces_before_queue(self):
        order = []
        scope = self.stubs(order)
        account = NS(platform=1, name="监控人")
        scope.update(
            MonitorStartForm=object, CookieCache=object, Depends=lambda _: None,
            verify_cookie=None, require_game_login_confirmation=None, ROLE_FOREMAN=21, ROLE_CHAIRMAN=999,
            require_group_role=AsyncMock(return_value=(21, None, None)),
            pcr_sqla=NS(query_account=AsyncMock(return_value=[account])),
            connected_group=AsyncMock(return_value={"self_id": 66}), group_display_name=AsyncMock(),
            publish_group_notification=AsyncMock(),
        )
        handler = self.handler("webui/api.py", "start_clan_monitor", scope)
        await handler(55, NS(account_user_id=123, platform=1), NS(user_id="123"))
        self.assertIn("正在登录", order[0])
        self.assertEqual(order[1:3], ["query", "init"])
        self.assertIn("登录成功，出刀监控已启动", order[3])
        self.assertEqual(order[4:], ["queue"])
