import ast
import importlib
import json
import re
import sys
import unittest
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "clan_identity_fixture"
for key, directory in (
    (PACKAGE, ROOT), (PACKAGE + ".clanbattle", ROOT / "clanbattle"),
    (PACKAGE + ".webui", ROOT / "webui"),
):
    package = ModuleType(key)
    package.__path__ = [str(directory)]
    sys.modules[key] = package
identity = importlib.import_module(PACKAGE + ".util.clan_identity")


def functions(path, names, scope, keep_decorators=False):
    parsed = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    nodes = [node for node in parsed.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name in names]
    assert {node.name for node in nodes} == set(names)
    if not keep_decorators:
        for node in nodes:
            node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), path, "exec"), scope)


def row(uid, name, when, flag=0, row_id=1):
    return NS(id=row_id, pcrid=uid, name=name, time=when, flag=flag)


class IdentityTest(unittest.IsolatedAsyncioTestCase):
    async def test_sources_rename_and_recommendation_without_deducing_links(self):
        db = NS(get_clan_roster=AsyncMock(return_value=NS(
            platform=1, observed_at=20, members=json.dumps({1: "已改名", 3: "ＣＡＴ", 4: "Cat"}),
        )))
        catalog = await identity.group_players(db, 123, [
            row(1, "原名", 10), row(1, "最新名", 30, 0.5), row(2, "只有战报", 12),
        ])
        self.assertEqual(catalog.named_ids("原名"), [1])
        self.assertEqual(catalog.describe(1)["name"], "最新名")
        self.assertEqual(catalog.describe(1)["dao_count"], 1.5)
        accounts = [
            NS(account="3", viewer_id=1, platform=1), NS(viewer_id=2, platform=2),
            NS(viewer_id=900, platform=1),
        ]
        self.assertEqual([(link["viewer_id"], link["source"], link["manual"])
                          for link in catalog.linked(accounts, {1})], [("1", "login", True)])
        self.assertEqual(catalog.linked([], set()), [])
        self.assertEqual(
            [(candidate["viewer_id"], candidate["recommended"])
             for candidate in catalog.candidates(accounts, set(), (" C a t ", ""))],
            [("3", True), ("4", True)],
        )

    async def test_enroll_in_an_enabled_guild_without_a_game_login(self):
        db = NS(
            get_group_member=AsyncMock(return_value=[NS(group_name="公会")]),
            query_account=AsyncMock(return_value=[]), add_member=AsyncMock(),
        )
        scope = dict(HoshinoBot=object, CQEvent=object, pcr_sqla=db,
                     get_qid=lambda ev: (ev.user_id, False), ClanBattleMember=NS)
        functions("member/__init__.py", {"bind_clan"}, scope)
        bot = NS(send=AsyncMock(), get_group_info=AsyncMock(return_value={"group_name": "公会"}))
        event = NS(user_id=40, group_id=123)
        await scope["bind_clan"](bot, event)
        db.query_account.assert_not_awaited()
        db.add_member.assert_awaited_once_with(NS(user_id=40, group_id=123, group_name="公会"))
        db.get_group_member.return_value = []
        db.add_member.reset_mock()
        await scope["bind_clan"](bot, event)
        db.query_account.assert_awaited_once_with(40)
        db.add_member.assert_not_awaited()

    async def test_qq_report_target_explicit_nickname_and_pcr_day_boundary(self):
        start = int(datetime(2026, 11, 30, 5, tzinfo=timezone(timedelta(hours=8))).timestamp())
        current_time = start + 42
        current = [row(1, "同名", start), row(2, "同名", start + 86400)]
        previous = [row(1, "旧昵称", start - 1), row(2, "同名", start)]
        db = NS(
            get_clan_roster=AsyncMock(return_value=None),
            get_all_records=AsyncMock(return_value=[*previous, *current]),
            query_account=AsyncMock(return_value=[]),
            get_clan_player_links=AsyncMock(return_value=[NS(viewer_id=1), NS(viewer_id=2)]),
            get_day_rcords=AsyncMock(side_effect=lambda day, _: current if day >= start else previous),
        )
        render = AsyncMock(return_value="[report]")
        scope = dict(
            HoshinoBot=object, CQEvent=object, pcr_sqla=db, time=NS(time=lambda: current_time),
            MessageSegment=NS(text=lambda text: text), get_plyerreport=render,
            pcr_date=lambda day: datetime.fromtimestamp(
                start if day >= start else start - 86400, tz=timezone.utc),
            group_players=identity.group_players, records_by_player=identity.records_by_player,
        )
        functions("clanbattle/__init__.py", {"player_report"}, scope)

        class Message(list):
            def extract_plain_text(self):
                return self.text

        message = Message()
        message.text = ""
        event = NS(group_id=123, user_id=40, self_id=99, prefix="今日战报", message=message)
        bot = NS(send=AsyncMock(), get_group_member_info=AsyncMock(return_value={"user_id": 41}))
        await scope["player_report"](bot, event)
        db.get_clan_player_links.assert_awaited_with(123, [40])
        render.assert_awaited_once_with([current[0]])
        self.assertIn("UID 2", bot.send.await_args.args[1])
        render.reset_mock()
        message.append(NS(type="at", data={"qq": "41"}))
        event.prefix = "昨日战报"
        await scope["player_report"](bot, event)
        db.get_clan_player_links.assert_awaited_with(123, [41])
        render.assert_awaited_once_with([previous[0]])
        render.reset_mock()
        message.clear()
        message.text = "同名"
        await scope["player_report"](bot, event)
        self.assertIn("出现重名", bot.send.await_args.args[1])
        render.assert_not_awaited()
        message.text = "1"
        await scope["player_report"](bot, event)
        render.assert_awaited_once_with([previous[0]])


@unittest.skipUnless(all(importlib.util.find_spec(name) for name in ("sqlmodel", "aiosqlite", "fastapi", "httpx")),
                     "requires the plugin's SQLite and Web dependencies")
class ClanIdentityApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_edits_dual_source_reports_and_no_account_privileges(self):
        from fastapi import Depends, FastAPI, HTTPException, status
        from httpx import ASGITransport, AsyncClient

        dal = importlib.import_module(PACKAGE + ".database.dal")
        forms = importlib.import_module(PACKAGE + ".webui.web_model")
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "test.db")
        db = dal.SQALA(db_path)
        self.addAsyncCleanup(db.engine.dispose)
        # Mimic an existing install with an account table but no identity tables.
        async with db.engine.begin() as connection:
            await connection.run_sync(dal.Account.__table__.create)
        await db.add_account(40, {"platform": 1, "viewer_id": 900, "account": "102", "password": "login-secret"})
        await db.create_all()
        self.assertEqual((await db.query_account(40))[0].viewer_id, 900)
        await db.update_clan_member_role(123, 40, 21, "旧群名")
        await db.add_member(dal.ClanBattleMember(group_id=123, user_id=40, group_name="公会"))
        self.assertEqual((await db.get_clan_member(123, 40)).priority, 21)
        latest = 1796010000
        await db.save_clan_roster(123, 1, latest, {101: "同名", 102: "同名", 103: "未出刀"})
        await db.save_clan_roster(456, 1, latest, {101: "其他公会的名单", 999: "其他公会"})
        await db.save_clan_roster(123, 1, latest - 60, {101: "过时快照"})
        records = []
        for i, (uid, name, flag) in enumerate(((101, "旧昵称", 0), (101, "旧昵称", 0.5), (102, "同名", 0)), 1):
            fields = {key: 0 for key, field in dal.RecordDao.__fields__.items() if field.required}
            fields.update(group_id=123, pcrid=uid, battle_log_id=i, name=name, flag=flag,
                          time=latest - 60 + i, damage=100)
            records.append(dal.RecordDao(**fields))
        await db.add_record(records)
        app = FastAPI()
        actor = NS(uid=40, level=1)

        async def authorized_group(group_id, token, minimum=1):
            if actor.level < minimum or group_id not in (123, 456):
                raise HTTPException(403)
            return actor.level, None, {"user_id": actor.uid, "card": " 同 名 "}

        async def member_lookup(group, uid):
            return {"user_id": uid} if uid in (40, 41, 42) else None

        async def members_lookup(group_id):
            return [{"user_id": uid, "role": "member", "card": f"成员{uid}"} for uid in (40, 41)], {
                "group_id": group_id, "group_name": "公会",
            }

        scope = dict(
            api_app=app, pcr_sqla=db, Depends=Depends, HTTPException=HTTPException, status=status,
            ROLE_FOREMAN=21, ROLE_CHAIRMAN=999, re=re, CookieCache=dal.CookieCache,
            ROLE_EMPLOYEE=1, ROLE_MANAGER=22, QQ_ROLE_LEVELS={"member": 1}, defaultdict=defaultdict,
            verify_cookie=lambda: NS(user_id=actor.uid),
            verify_group_access=lambda: NS(priority=actor.level),
            require_game_login_confirmation=lambda: True, require_group_role=authorized_group,
            connected_group=AsyncMock(return_value={"self_id": 20}), bot_member_info=member_lookup,
            live_group_members=members_lookup, role_name=lambda level: "工头" if level >= 21 else "员工",
            is_hoshino_superuser=lambda _: False, effective_web_priority=lambda *_: 0,
            LoginLinkConflict=dal.LoginLinkConflict, report_versions={},
            group_players=identity.group_players, record_order=identity.record_order,
            records_by_player=identity.records_by_player,
            clan_boss_info=NS(get_boss_rate=lambda *_: 2), daoflag2str=str,
        )
        for name in ("ClanPlayerLinkInfo", "ClanPlayerLinkForm", "ReportResponse", "DaoInfo",
                     "CorrectDaoInfo", "MonitorStartForm", "ClanManagementResponse", "GroupSummary",
                     "ClanMemberInfo"):
            scope[name] = getattr(forms, name)
        from typing import List, Union
        scope.update(List=List, Union=Union, RecordDao=dal.RecordDao)
        functions("clanbattle/base.py", {"float2int", "clanbattle_report"}, scope)
        functions("webui/api.py", {"dao_weight", "require_clan_link_editor", "clan_link_candidates",
                  "parse_clan_link_ids", "update_clan_links", "clan_report", "correct_dao", "start_clan_monitor"},
                  scope, keep_decorators=True)
        functions("webui/api.py", {"clan_management"}, scope, keep_decorators=True)

        path = "/groups/123/members/40/pcr-links"
        other_player = "/groups/123/members/41/pcr-links"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            initial = (await client.get(path)).json()
            self.assertEqual(initial["links"], [])
            self.assertEqual([(p["viewer_id"], p["recommended"]) for p in initial["candidates"]],
                             [("101", True), ("102", True), ("103", False)])
            self.assertNotIn("login-secret", json.dumps(initial))
            self.assertEqual((await client.patch(other_player, json={"add": ["102"]})).status_code, 403)
            self.assertEqual((await client.get("/groups/999/members/40/pcr-links")).status_code, 403)
            self.assertEqual((await client.patch(path, json={"add": ["101", "102", "102"]})).status_code, 200)
            management = (await client.get("/groups/123/management")).json()
            displayed = {item["user_id"]: item for item in management["members"]}
            self.assertTrue(displayed[40]["can_edit_pcr_links"])
            self.assertFalse(displayed[41]["can_edit_pcr_links"])
            self.assertEqual([link["dao_count"] for link in displayed[40]["pcr_links"]], [1.5, 1])
            self.assertIsNone(displayed[40]["viewer_id"])  # Out-of-group login is not exposed.
            self.assertEqual((await client.patch(path, json={"add": ["999"], "remove": ["101"]})).status_code, 422)
            self.assertEqual((await client.patch(path, json={"add": [103]})).status_code, 422)
            self.assertEqual((await client.get(path.replace("/123/", "/456/"))).json()["links"], [])
            actor.level = 21
            self.assertEqual((await client.patch(other_player, json={"add": ["101"]})).status_code, 200)
            self.assertEqual((await client.patch(path.replace("/40/", "/88/"), json={"add": ["101"]})).status_code, 404)
            actor.uid, actor.level = 41, 1
            report = (await client.get("/123/report")).json()
            self.assertEqual([r["viewer_id"] for r in report["me"]], ["101", "101"])
            self.assertEqual([r["dao"] for r in report["me"]], [1.5, 1])
            self.assertEqual(sum(r["damage"] for r in report["all"]), 300)
            self.assertFalse(report["me"][0]["can_correct"])
            self.assertEqual((await client.post("/correct_dao", json={
                "group_id": 123, "dao_id": 1, "type": "尾刀",
            })).status_code, 403)
            self.assertEqual((await client.post("/groups/123/monitor/start",
                             json={"account_user_id": 41, "platform": 1})).status_code, 403)
            actor.level = 21
            self.assertEqual((await client.post("/groups/123/monitor/start",
                             json={"account_user_id": 41, "platform": 1})).status_code, 404)
            actor.uid, actor.level = 40, 1
            await db.add_account(40, {"platform": 1, "viewer_id": 101, "account": "998", "password": "login-secret"})
            self.assertEqual((await client.patch(path.replace("/123/", "/456/"),
                                                 json={"add": ["101"]})).status_code, 409)
            self.assertEqual((await client.patch(path, json={"add": ["101"], "remove": ["102"]})).status_code, 409)
            current = (await client.get(path)).json()["links"]
            self.assertEqual([(p["viewer_id"], p["source"], p["manual"]) for p in current],
                             [("101", "login", True), ("102", "group", True)])
            report = (await client.get("/123/report")).json()
            self.assertEqual([r["dao"] for r in report["me"]], [1, 1.5, 1])
            self.assertEqual([r["can_correct"] for r in report["me"]], [False, True, True])
            self.assertEqual((await client.patch(path, json={"add": ["103"], "remove": ["101"]})).status_code, 200)
            current = (await client.get(path)).json()["links"]
            self.assertEqual([(p["viewer_id"], p["source"], p["manual"]) for p in current],
                             [("101", "login", False), ("102", "group", True), ("103", "group", True)])
        restarted = dal.SQALA(db_path)
        self.addAsyncCleanup(restarted.engine.dispose)
        self.assertEqual({r.viewer_id for r in await restarted.get_clan_player_links(123, [40])}, {102, 103})
        roster = await identity.group_players(restarted, 123, await restarted.get_all_records(123))
        self.assertEqual(roster.describe(103)["name"], "未出刀")
