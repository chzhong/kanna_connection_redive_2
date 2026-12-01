import ast
import importlib
import json
import logging
import re
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "caimogu_fixture"
HAS_DEPS = all(importlib.util.find_spec(name) for name in ("pydantic", "httpx"))
UNITS = [1346, 1812, 1295, 1330, 1351]


def load_axis():
    for key, directory in ((PACKAGE, ROOT), (PACKAGE + ".fendao_test", ROOT / "fendao_test")):
        package = ModuleType(key)
        package.__path__ = [str(directory)]
        sys.modules[key] = package

    def load_config(path):
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    tools = NS(load_config=load_config)
    boss = NS(clan_boss_info=NS())
    with patch.dict(sys.modules, {
        PACKAGE + ".util.tools": tools,
        PACKAGE + ".util.auto_boss": boss,
        "hoshino.modules.priconne._pcr_data": NS(CHARA_NAME={}),
        "loguru": NS(logger=logging.getLogger(PACKAGE)),
    }):
        return importlib.import_module(PACKAGE + ".fendao_test.timeaxis")


def work(work_id):
    return {"sn": work_id, "unit": UNITS, "damage": 41466, "info": "测试说明",
            "video": [{"text": "参考视频", "url": "https://example.com/test", "note": "测试备注"}]}


def group(stage, boss_id, *jobs):
    return {"id": boss_id, "stage": stage, "detail": [["等级", 100], ["生命值", 42000000]],
            "part": [{"name": "部位", "detail": [["等级", 100]]}], "homework": list(jobs)}


@unittest.skipUnless(HAS_DEPS, "requires the plugin's dependencies")
class CaimoguHomeworkTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.axis = load_axis()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "homework_cache.json"
        self.manager = self.axis.ClanBattleWorkManage(self.path)

    async def refresh(self, *, status=200, payload=None, raw=None):
        import httpx

        def send(request):
            self.assertEqual(request.url.host, "www.caimogu.cc")
            self.assertEqual(request.url.params["date"], "")
            self.assertEqual(request.headers["x-requested-with"], "XMLHttpRequest")
            return httpx.Response(status, json=payload) if raw is None else httpx.Response(status, content=raw)

        def client(**kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(send), **kwargs)

        with patch.object(self.axis, "httpx", NS(AsyncClient=client, HTTPError=httpx.HTTPError)):
            return await self.manager.get_clanbattlework()

    async def test_e_and_d_without_stage_a_and_out_of_order_boss_ids(self):
        self.assertTrue(await self.refresh(payload={"status": 1, "data": [
            group(5, "30", work("EW501")),
            group(2, "43"),
            group(5, "43", work("ET101")),
            group(4, "30", work("DT501")),
        ]}))
        self.assertEqual(self.manager.get_work_by_id("et101")["unit"], UNITS)
        self.assertEqual(self.manager.work_id2units("DT501"), UNITS)
        self.assertEqual(list(self.manager.get_boss_work("D", 5)), ["DT501", "EW501"])
        self.assertEqual(list(self.manager.get_boss_work(4, 1, "T")), ["ET101"])
        self.assertEqual(list(self.manager.get_boss_work("E", "5", "W")), ["EW501"])
        self.assertEqual(list(self.manager.get_boss_work(5, 1, "T")), ["ET101"])
        self.assertEqual(list(self.manager.get_boss_work("5", 1, "T")), ["ET101"])
        self.assertEqual(self.manager.get_boss_work("A", 1), {})
        self.assertIsNone(self.manager.get_work_by_id("E999"))
        cache = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(cache[0]["5"]["ET101"]["video"][0]["note"], "测试备注")
        self.assertNotIn("unit_id", cache[0]["5"]["ET101"])
        restarted = self.axis.ClanBattleWorkManage(self.path)
        self.assertEqual(restarted.clanbattle_work, self.manager.clanbattle_work)
        await self.exercise_query_commands(restarted)
        with patch.object(self.axis, "MERGE_D_E_STAGES", False):
            self.assertEqual(list(restarted.get_boss_work("D", 5)), ["DT501"])
            self.assertEqual(list(restarted.get_boss_work("E", 5)), ["EW501"])
            self.assertEqual(restarted.get_boss_work("D", 1), {})

    async def test_split_uses_d_multiplier_for_e_works_only_when_merged(self):
        other_units = [1101, 1102, 1103, 1104, 1105]
        self.assertTrue(await self.refresh(payload={"status": 1, "data": [
            group(4, "30", work("DT501")),
            group(5, "43", {**work("ET101"), "unit": other_units}),
        ]}))
        rate = Mock(side_effect=lambda stage, boss: {4: 2, 5: 3}[stage])
        with patch.multiple(
            self.axis, clanbattle_work=self.manager, CHARA_NAME=set(UNITS + other_units),
            clan_boss_info=NS(get_boss_rate_by_stage=rate),
        ):
            engine = self.axis.TimaAxis("DE", "毛分", set_type="T", all_boss="51")
            engine.set_black()
            choices = await engine.fen_dao()
            self.assertEqual(choices[0].teamid_list, ["DT501", "ET101"])
            self.assertEqual(choices[0].score, 41466 * 4)
            self.assertEqual(rate.call_args_list, [call(4, 5), call(4, 1)])

            rate.reset_mock()
            engine = self.axis.TimaAxis("D", "毛分", set_type="T", all_boss=[1])
            engine.set_black()
            self.assertEqual((await engine.fen_dao())[0].teamid_list, ["ET101"])
            rate.assert_called_once_with(4, 1)

            rate.reset_mock()
            with patch.object(self.axis, "MERGE_D_E_STAGES", False):
                engine = self.axis.TimaAxis("DE", "毛分", set_type="T", all_boss="51")
                engine.set_black()
                self.assertEqual((await engine.fen_dao())[0].score, 41466 * 5)
            self.assertEqual(rate.call_args_list, [call(4, 5), call(5, 1)])

    async def test_bad_payload_or_http_error_does_not_replace_cache(self):
        self.assertTrue(await self.refresh(payload={"status": 1, "data": [group(5, "43", work("ET101"))]}))
        old_bytes = self.path.read_bytes()
        old_cache = self.manager.clanbattle_work
        for response in (
            {"payload": {"status": 0, "data": []}},
            {"payload": {"status": 1, "data": [group(5, "43")]}},
            {"payload": {"status": 1, "data": [group(5, "43", {"sn": "ET101", "unit": "bad"})]}},
            {"payload": {"status": 1, "data": [group(5, "43", work("DT101"))]}},
            {"status": 503, "raw": "<html>Unavailable</html>"},
            {"raw": "<html>Unavailable</html>"},
        ):
            with self.subTest(response=response):
                self.assertFalse(await self.refresh(**response))
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.manager.clanbattle_work, old_cache)
        with patch.object(self.axis.os, "replace", side_effect=OSError("no write access")):
            self.assertFalse(await self.refresh(payload={"status": 1, "data": [group(5, "2", work("E201"))]}))
        self.assertEqual(self.path.read_bytes(), old_bytes)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_previous_cache_fields_are_read_and_normalized(self):
        self.path.write_text(json.dumps([{"5": {"ET101": {
            "unit_id": UNITS, "damage": 41466, "video_link": [{"url": "https://example.com/test"}],
        }}}]), encoding="utf-8")
        manager = self.axis.ClanBattleWorkManage(self.path)
        self.assertEqual(manager.work_id2units("ET101"), UNITS)
        self.assertEqual(manager.get_work_by_id("ET101")["video"][0]["url"], "https://example.com/test")

    async def test_real_response_round_trip_and_query_commands(self):
        sample = ROOT / "logs" / "caimogu.json"
        if not sample.is_file():
            self.skipTest("optional local captured response is not present")
        self.assertTrue(await self.refresh(raw=sample.read_bytes()))
        manager = self.axis.ClanBattleWorkManage(self.path)
        entries = [row for boss in manager.clanbattle_work for stage in boss.values() for row in stage]
        raw = json.loads(sample.read_bytes())
        expected = {job["sn"].upper(): job for row in raw["data"] for job in row["homework"]}
        self.assertTrue(expected)
        self.assertEqual(set(entries), expected.keys())
        for code, job in expected.items():
            survived = manager.get_work_by_id(code)
            self.assertEqual((survived["unit"], survived["damage"]), (job["unit"], job["damage"]))
        d_candidates = sum(len(manager.get_boss_work("D", boss)) for boss in range(1, 6))
        self.assertEqual(d_candidates, sum(code[0] in "DE" for code in expected))
        print(f"真实 Caimogu 响应：读回 {len(entries)} 条作业，合并后 D 面可查询 {d_candidates} 条")
        if e_auto := next((code for code in expected if code.startswith("ET")), None):
            chara_names = {unit: [str(unit)] for job in expected.values() for unit in job["unit"]}
            command = self.split_commands(manager, chara_names)
            boss = int(e_auto[-3])
            event = self.event(f"D 毛分 T {boss}")
            bot = NS(send=AsyncMock())
            boss_stage = Mock(return_value=4.5)
            with patch.multiple(self.axis, CHARA_NAME=chara_names, clanbattle_work=manager,
                                clan_boss_info=NS(get_boss_rate_by_stage=boss_stage)):
                await command["fen_dao"](bot, event)
            self.assertIn(f"D面{boss}王分刀参考", bot.send.await_args.args[1])
            picks = [render.args[0][0][0] for render in command["team2pic"].await_args_list]
            self.assertTrue(picks)
            self.assertTrue(all(code.startswith((f"DT{boss}", f"ET{boss}")) for code in picks))
            boss_stage.assert_called_once_with(4, boss)

    @staticmethod
    def event(text, user_id=100):
        return NS(message=NS(extract_plain_text=lambda: text), user_id=user_id)

    def split_commands(self, manager, chara_names):
        source = ast.parse((ROOT / "fendao_test" / "__init__.py").read_text(encoding="utf-8"))
        names = {"parse_split_args", "preference_path", "read_preference", "describe_preference",
                 "fen_dao", "edit_split_preference"}
        nodes = [node for node in source.body if getattr(node, "name", "") in names]
        for node in nodes:
            node.decorator_list = []

        def write_config(path, values):
            path.write_text(json.dumps(values), encoding="utf-8")

        scope = dict(
            HoshinoBot=object, CQEvent=object, re=re, USER_DATA=self.path.parent / "user",
            PREFERENCE_FILES={"角色缺失": "unit_loss.json", "角色黑名单": "unit_black.json",
                              "作业黑名单": "work_black.json"},
            TimaAxis=self.axis.TimaAxis, MissingStageRate=self.axis.MissingStageRate,
            clanbattle_work=manager, CHARA_NAME=chara_names, team2pic=AsyncMock(return_value="配刀图片"),
            MessageSegment=NS(text=str, image=lambda value: value), pic2b64=lambda value: value,
            work_location=self.axis.work_location, load_config=self.axis.load_config,
            write_config=write_config, name2id=lambda text: ([UNITS[0]], "") if text == "测试角色" else ([], "无法识别"),
        )
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "split_commands", "exec"), scope)
        return scope

    async def test_split_preferences_apply_to_only_one_qq(self):
        spare = [1201, 1202, 1203, 1204, 1205]
        third = [1211, 1212, 1213, 1214, 1215]
        payload = {"status": 1, "data": [group(5, "43", work("ET101"),
                    {**work("ET102"), "unit": spare}, {**work("EW103"), "unit": third})]}
        self.assertTrue(await self.refresh(payload=payload))
        chara_names = {unit: ["测试角色" if unit == UNITS[0] else str(unit)]
                       for unit in UNITS + spare + third}
        scope = self.split_commands(self.manager, chara_names)
        bot = NS(send=AsyncMock())

        def pref_event(action, kind, text):
            match = re.fullmatch(r"(添加|删除|清空|查看)(角色黑名单|角色缺失|作业黑名单)\s*(.*)", action + kind + " " + text)
            return {"match": match}

        async def edit(action, kind, text=""):
            class PrefEvent(dict):
                user_id = 100
            await scope["edit_split_preference"](bot, PrefEvent(pref_event(action, kind, text)))

        with patch.multiple(self.axis, CHARA_NAME=chara_names, clanbattle_work=self.manager,
                            clan_boss_info=NS(get_boss_rate_by_stage=lambda stage, boss: 2)):
            await edit("添加", "作业黑名单", "et101")
            self.assertEqual(scope["read_preference"](100, "作业黑名单"), ["ET101"])
            self.assertEqual(scope["read_preference"](101, "作业黑名单"), [])
            await scope["fen_dao"](bot, self.event("d 毛伤 t 1"))
            self.assertIn("伤害总计：41466W", bot.send.await_args.args[1])
            self.assertEqual(scope["team2pic"].await_args.args[0][0][0], "ET102")
            await scope["fen_dao"](bot, self.event("D 毛伤 W 1"))
            self.assertEqual(scope["team2pic"].await_args.args[0][0][0], "EW103")
            await edit("删除", "作业黑名单", "ET101")
            await edit("添加", "角色黑名单", "测试角色")
            await scope["fen_dao"](bot, self.event("D 毛伤 T 1"))
            self.assertEqual(scope["team2pic"].await_args.args[0][0][0], "ET102")
            await edit("清空", "角色黑名单")
            await edit("添加", "角色缺失", "测试角色")
            await edit("查看", "角色缺失")
            self.assertIn("角色缺失：测试角色", bot.send.await_args.args[1])
            await scope["fen_dao"](bot, self.event("D 毛分 T 1"))
            self.assertEqual(scope["team2pic"].await_args.kwargs["unit_loss"], [UNITS[0]])
            await edit("清空", "角色缺失")
            self.assertEqual(scope["read_preference"](100, "角色缺失"), [])

    async def test_split_missing_rate_and_invalid_arguments_are_reported(self):
        self.assertTrue(await self.refresh(payload={"status": 1, "data": [group(5, "43", work("ET101"))]}))
        names = {unit: [str(unit)] for unit in UNITS}
        scope = self.split_commands(self.manager, names)
        bot = NS(send=AsyncMock())
        with patch.multiple(self.axis, CHARA_NAME=names, clanbattle_work=self.manager,
                            clan_boss_info=NS(get_boss_rate_by_stage=Mock(side_effect=IndexError))):
            await scope["fen_dao"](bot, self.event("D T 1"))
            self.assertIn("缺少 D 面1王计分倍率", bot.send.await_args.args[1])
            await scope["fen_dao"](bot, self.event("D 毛伤 T 1"))
            self.assertIn("伤害总计：41466W", bot.send.await_args.args[1])
            await scope["fen_dao"](bot, self.event("D 19"))
            self.assertIn("参数无效", bot.send.await_args.args[1])
            await scope["fen_dao"](bot, self.event("DE 1"))
            self.assertIn("阶段数应和王号数一致", bot.send.await_args.args[1])

    async def exercise_query_commands(self, manager):
        source = ast.parse((ROOT / "fendao_test" / "__init__.py").read_text(encoding="utf-8"))
        methods = [node for node in source.body if isinstance(node, ast.AsyncFunctionDef)
                   and node.name in {"query_timeaxis", "refresh_worklist"}]
        for method in methods:
            method.decorator_list = []
        bot = NS(send=AsyncMock())
        team2pic = AsyncMock(return_value="渲染图片")
        scope = dict(
            HoshinoBot=object, CQEvent=object, re=re, clanbattle_work=manager, team2pic=team2pic,
            MessageSegment=NS(text=str, image=lambda value: value), pic2b64=lambda value: value,
            type2chinese=self.axis.type2chinese, MAX_QUERY=8, MAX_SINGLE_BOSS=3,
        )
        exec(compile(ast.Module(body=methods, type_ignores=[]), "homework_commands", "exec"), scope)

        def event(text):
            return NS(message=NS(extract_plain_text=lambda: text))

        await scope["query_timeaxis"](bot, event("et101"))
        self.assertIn("E面1王作业", bot.send.await_args.args[1])
        self.assertEqual(team2pic.await_args.args[0][0][0], "ET101")
        await scope["query_timeaxis"](bot, event("e t 1"))
        self.assertTrue(all(row[0].startswith("ET1") for row in team2pic.await_args.args[0]))
        await scope["query_timeaxis"](bot, event("D T 1"))
        self.assertEqual([row[0] for row in team2pic.await_args.args[0]], ["ET101"])
        await scope["query_timeaxis"](bot, event("A 1"))
        self.assertIn("暂无作业", bot.send.await_args.args[1])
        await scope["query_timeaxis"](bot, event("A199"))
        self.assertIn("当前缓存没有作业", bot.send.await_args.args[1])
        manager.get_clanbattlework = AsyncMock(return_value=True)
        await scope["refresh_worklist"](bot, event(""))
        self.assertEqual(bot.send.await_args.args[1], "更新作业网缓存成功")
