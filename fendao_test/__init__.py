import re

from nonebot import MessageSegment

from hoshino import Service
from hoshino.modules.priconne import chara
from hoshino.modules.priconne._pcr_data import CHARA_NAME
from hoshino.typing import CQEvent, HoshinoBot
from hoshino.util import pic2b64

from ..basedata import FilePath
from ..util.text2img import image_draw
from ..util.tools import load_config, name2id, write_config
from .create_img import team2pic
from .data_model import work_location
from .timeaxis import (
    MAX_QUERY, MAX_SINGLE_BOSS, MERGE_D_E_STAGES, MissingStageRate, TimaAxis,
    clanbattle_work, type2chinese,
)

USER_DATA = FilePath.data.value / "fendao" / "user"
PREFERENCE_FILES = {
    "角色缺失": "unit_loss.json",
    "角色黑名单": "unit_black.json",
    "作业黑名单": "work_black.json",
}

helpText1 = """
查轴指令帮助：
查轴 [阶段] [类型] [BOSS] [作业序号]

阶段：ABCDE，以作业网实际收录为准
类型：T 代表自动刀，W 代表尾刀，S代表手动刀，填写多个代表都行，留空表示我全要
BOSS：1-5，对应公会战的一至五王
作业序号：花舞作业的序号，如‘A101’

指令示例：
查轴 A 
(查询一阶段的所有作业信息)
查轴 A101 
(详细查询特定作业)
查轴 A S
(查询一阶段的手动作业信息)
查轴 A 1 
(查询一阶段一王的所有作业信息)
查轴 A T 1 
(查询一阶段一王的AUTO刀作业信息)
查轴 A TS 1 
(查询一阶段一王的AUTO刀和手动刀作业信息)
注：指令示例中的空格均不可省略。

=============================================
数据来源于: https://www.caimogu.cc/gzlj.html
""".strip()
if MERGE_D_E_STAGES:
    helpText1 += "\n\nD/E 合并：查轴 D 同时显示 D、E 原编号作业；查轴 E 只显示 E 原编号作业。"

helpText2 = """
分刀指令帮助：
分刀 [阶段] [毛分/毛伤] (类型) (BOSS) 
阶段：ABCDE，支持跨面，如‘CCD’，和后面的王号一一对应；只写一个阶段时，所有刀都查该阶段
类型：T 代表自动刀，W 代表尾刀，S代表手动刀，可组合，默认 ST（不含尾刀）
BOSS：1-5，对应公会战的一至五王，可以‘123’或者‘12’,也可以‘555’,留空表示哪个boss无所谓
作业序号：列表中作业的序号

指令示例：
分刀 A 毛分
(查询一阶段的所有分刀可能，按分数排序)
分刀 A 毛分 T 
(查询一阶段所有王的 AUTO 刀组合，按分数排序)
分刀 A 毛分 T 123
(查询一阶段的1,2,3王所有AUTO刀分刀可能，按分数排序)
分刀 D 毛分 T 1
(查 D 面一王的一刀方案，D/E 合并开启时也纳入 E 编号作业)
注：指令示例中的空格均不可省略。

【添加角色黑名单】 + 角色名称
（支持多角色，例如春环环奈，无空格）
【添加角色缺失】 + 角色名称
（支持多角色，例如春环环奈，无空格）
【删除角色黑名单】 + 角色名称
（支持多角色，例如春环环奈，无空格）
【删除角色缺失】 + 角色名称
（支持多角色，例如春环环奈，无空格）
【删除作业黑名单】 + 作业id
【添加作业黑名单】 + 作业id
【查看角色缺失】（查看哪些角色缺失）
【查看角色黑名单】（查看哪些角色是黑名单）
【查看作业黑名单】（查看哪些作业是黑名单）
【清空角色缺失】（清空角色缺失）
【清空角色黑名单】（清空角色黑名单）
【清空作业黑名单】（清空作业黑名单）

=============================================
数据来源于: https://www.caimogu.cc/gzlj.html
""".strip()

sv = Service("分刀2", enable_on_default=True, help_=f"{helpText1}\n\n{helpText2}")


@sv.on_fullmatch("查轴帮助")
async def help1(bot: HoshinoBot, ev: CQEvent):
    await bot.send(ev, image_draw(helpText1))


@sv.on_fullmatch("分刀帮助")
async def help2(bot: HoshinoBot, ev: CQEvent):
    await bot.send(ev, image_draw(helpText2))


@sv.on_prefix("查轴")
async def query_timeaxis(bot: HoshinoBot, ev: CQEvent):
    content: str = ev.message.extract_plain_text().strip()
    msg = ""

    if re.match(r"^[A-Za-z][A-Za-z]?\d{3}$", content):
        work_id = content.upper()
        result = clanbattle_work.get_work_by_id(work_id)
        if result is None:
            await bot.send(ev, f"当前缓存没有作业 {work_id}，可先发送【更新作业网缓存】。")
            return
        info = result["info"]
        detail = MessageSegment.text(f"{work_id[0]}面{work_id[-3]}王作业" + (f"\n{info}" if info else ""))
        detail += MessageSegment.image(
            pic2b64(
                await team2pic([(work_id, str(result["damage"]), result["unit"])])
            )
        )

        for video in result["video"]:
            text = video["text"]
            url = video["url"]
            note = video["note"]
            detail += MessageSegment.text(
                "\n" + "\n".join(line for line in (text, note, url) if line)
            )
        await bot.send(ev, detail)
        return

    stage = "A"
    dao_type = "STW"
    boss = "12345"

    args = content.split()
    for arg in args:
        token = arg.upper()
        if len(token) == 1 and token in "ABCDE":
            stage = token
        elif set(token) <= set("STW"):
            dao_type = token
        elif set(token) <= set("12345"):
            boss = arg
        else:
            await bot.send(ev, "出现无效参数，爬爬")
            return

    msg += f"{stage}面{type2chinese(dao_type)}作业"

    for single in boss:
        works = clanbattle_work.get_boss_work(stage, single, dao_type)
        if not works:
            msg += f"\n{single}王：暂无作业"
            continue
        entries = [(work_id, str(work["damage"]), work["unit"]) for work_id, work in works.items()]
        image = await team2pic(entries, max_query=MAX_SINGLE_BOSS if len(boss) > 1 else MAX_QUERY)
        msg += f"\n{single}王作业：\n" + MessageSegment.image(
            pic2b64(image)
        )

    await bot.send(ev, msg)


def parse_split_args(content):
    stage = "A"
    dao_type = "ST"
    arrange = "毛分"
    bosses = []
    seen = set()
    for token in content.upper().split():
        if re.fullmatch(r"[A-E]{1,3}", token) and "stage" not in seen:
            stage = token
            seen.add("stage")
        elif token in ("毛分", "毛伤") and "arrange" not in seen:
            arrange = token
            seen.add("arrange")
        elif re.fullmatch(r"[STW]{1,3}", token) and "type" not in seen:
            dao_type = token
            seen.add("type")
        elif (re.fullmatch(r"[1-5]{1,3}", token) or token == "12345") and "bosses" not in seen:
            bosses = [] if token == "12345" else [int(number) for number in token]
            seen.add("bosses")
        else:
            raise ValueError("参数无效或重复，请发送【分刀帮助】。")
    if len(stage) not in (1, len(bosses) or 3):
        raise ValueError("跨面分刀时，阶段数应和王号数一致；不指定王号时默认三刀。")
    return stage, arrange, dao_type, bosses


def preference_path(user_id, kind):
    return USER_DATA / str(int(user_id)) / PREFERENCE_FILES[kind]


def read_preference(user_id, kind):
    values = load_config(preference_path(user_id, kind))
    if not isinstance(values, list):
        return []
    if kind == "作业黑名单":
        return sorted({value.upper() for value in values if isinstance(value, str) and work_location(value)})
    return sorted({int(value) for value in values if str(value).isascii() and str(value).isdecimal()})


def describe_preference(kind, values):
    if kind == "作业黑名单":
        return "、".join(values)
    return "、".join(CHARA_NAME.get(unit, [str(unit)])[0] for unit in values)


@sv.on_prefix("分刀")
async def fen_dao(bot, ev):
    try:
        stage, arrange, dao_type, bosses = parse_split_args(ev.message.extract_plain_text())
    except ValueError as error:
        await bot.send(ev, str(error))
        return
    loss = read_preference(ev.user_id, "角色缺失")
    black_units = read_preference(ev.user_id, "角色黑名单")
    black_work = read_preference(ev.user_id, "作业黑名单")
    engine = TimaAxis(stage, arrange, set_type=dao_type, all_boss=bosses)
    engine.set_black(loss, black_units, black_work)
    try:
        results = await engine.fen_dao()
    except MissingStageRate as error:
        await bot.send(ev, str(error))
        return
    if not results:
        await bot.send(ev, "没有符合条件的分刀方案，请核对阶段、黑名单或先更新作业网缓存。")
        return
    boss_text = f"{''.join(map(str, bosses))}王" if bosses else ""
    msg = MessageSegment.text(f"{stage}面{boss_text}分刀参考")
    for kind, values in (("角色缺失", loss), ("角色黑名单", black_units), ("作业黑名单", black_work)):
        if values:
            msg += MessageSegment.text(f"\n{kind}：{describe_preference(kind, values)}")

    # Resolve all work IDs before the image renderer yields to the cache refresh job.
    plans = [
        (answer, [(code, str(work["damage"]), work["unit"]) for code in answer.teamid_list
                  if (work := clanbattle_work.get_work_by_id(code)) is not None])
        for answer in results
    ]
    for index, (answer, entries) in enumerate(plans, 1):
        total = f"伤害总计：{answer.damage}W" if arrange == "毛伤" else f"分数总计：{answer.score:.2f}W"
        image = await team2pic(entries, borrow=True, unit_loss=loss)
        msg += MessageSegment.text(f"\n第{index}种方案，{total}\n") + MessageSegment.image(pic2b64(image))

    await bot.send(ev, msg)


@sv.on_rex(r"^(添加|删除|清空|查看)(角色黑名单|角色缺失|作业黑名单)\s*(.*)$")
async def edit_split_preference(bot: HoshinoBot, ev: CQEvent):
    action, kind, text = ev["match"].groups()
    text = text.strip()
    existing = read_preference(ev.user_id, kind)
    if action in ("查看", "清空") and text:
        await bot.send(ev, f"【{action}{kind}】不需要额外参数。")
        return
    if action == "查看":
        await bot.send(ev, f"{kind}：" + (describe_preference(kind, existing) or "无"))
        return
    updated = []
    if action in ("添加", "删除"):
        if kind == "作业黑名单":
            selected = re.split(r"[\s,，、]+", text.upper()) if text else []
            if not selected or any(not work_location(code) for code in selected):
                await bot.send(ev, "请输入有效作业编号，例如 ET101。")
                return
        else:
            selected, error = name2id(text) if text else ([], "")
            if error or not selected or any(unit <= 0 for unit in selected):
                await bot.send(ev, error or "请输入具体角色名称。")
                return
        updated = sorted(set(existing) | set(selected) if action == "添加" else set(existing) - set(selected))
    path = preference_path(ev.user_id, kind)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_config(path, updated)
    except OSError:
        await bot.send(ev, f"无法保存{kind}，请检查插件数据目录权限。")
        return
    await bot.send(ev, f"{kind}已更新：" + (describe_preference(kind, updated) or "无"))


@sv.scheduled_job("interval", minutes=60)
async def renew_worklist():
    await clanbattle_work.get_clanbattlework()


@sv.on_fullmatch("更新作业网缓存")
async def refresh_worklist(bot: HoshinoBot, ev: CQEvent):
    check = await clanbattle_work.get_clanbattlework()
    await bot.send(ev, "更新作业网缓存成功" if check else "刷新失败或作业网暂无新作业，已保留现有缓存")


async def get_proper_team(knife: int, box: set = None, boss=[1, 2, 3, 4, 5], stage=4, axistype=[1, 2]) -> str:
    '''
    剩余刀数 
    可用box set(int)
    筛选：boss(int|list[int]) 周目(int|list[int]) 轴类型（手动/auto/尾刀）(int|list[int])
    '''

    # 简要流程（不考虑补偿刀尾刀）
    if box == None:
        box = set([i for i in range(1000, 2000)])
    box = set(box)

    from .clanbattle_timeaxis import get_timeaxis
    battle_array = await get_timeaxis(boss, stage, axistype)
    # [
    #     {
    #         "sn": "A107",
    #         "units": [int],
    #         "damage": int,
    #         "videos": [
    #             {"text":str, "url":str, "note":str},
    #             {...}
    #         ]
    #     },
    #     {
    #         ...
    #     }
    # ]

    def same_chara(x, y):
        return 10 - len(x | y)

    def have_chara(x):
        return len(x & box)

    def have_84(x, y):
        return have_chara(x) >= 8 and have_chara(y) >= 4

    proper_team = []

    battle_array_set = []
    for homework in battle_array:
        battle_array_set.append(set(homework["units"]))

    cnt = len(battle_array)

    if knife == 1:  # 剩1刀没出
        for i in range(cnt):
            x = battle_array_set[i]
            if have_chara(x) >= 4:  # 五个角色里有4个可用即可
                proper_team.append([i])
    elif knife == 2:  # 剩2刀没出
        for i in range(cnt - 1):
            x = battle_array_set[i]
            for j in range(i + 1, cnt):
                y = battle_array_set[j]
                if same_chara(x, y) == 0:  # 如果没有重复
                    if have_chara(x) >= 4 and have_chara(y) >= 4:  # 这两队中每队的5个角色要有4个
                        proper_team.append([i, j])
                elif same_chara(x, y) <= 2:  # 有1~2个重复
                    if have_chara(x | y) >= 8:  # 这两队中出现的角色要有8个
                        proper_team.append([i, j])

    elif knife == 3:  # 剩3刀没出
        for i in range(cnt - 2):
            x = battle_array_set[i]
            for j in range(i + 1, cnt - 1):
                y = battle_array_set[j]
                for k in range(j + 1, cnt):
                    z = battle_array_set[k]

                    jxy, jyz, jxz = same_chara(x, y), same_chara(
                        y, z), same_chara(x, z)  # 获取两两之间重复角色
                    if jxy < 3 and jyz < 3 and jxz < 3 and jxy + jxz + jyz <= 3:
                        # print("无冲，接下来判断当前账号是否可用")
                        if jxy + jxz + jyz == 3:  # 210/111
                            if set(x | y | z).issubset(box):  # 三队中出现的所有角色都要有
                                proper_team.append([i, j, k])
                        elif (jxy == 0) + (jxz == 0) + (jyz == 0) == 2:  # 200/100
                            # 重复的两队有8个角色 另一队有4个
                            if jxy and have_84(x | y, z) or jxz and have_84(x | z, y) or jyz and have_84(y | z, x):
                                proper_team.append([i, j, k])
                        elif jxy + jxz + jyz == 0:  # 000
                            if have_chara(x) >= 4 and have_chara(y) >= 4 and have_chara(z) >= 4:  # 每队有4个
                                proper_team.append([i, j, k])
                        else:  # 110:
                            if have_chara(x | y | z) >= 12:  # 三队中出现的所有角色（13个）要有任意12个
                                proper_team.append([i, j, k])

    import heapq
    proper_team = heapq.nlargest(6, proper_team, lambda x: sum(
        [battle_array[y]["damage"] for y in x]))
    # proper_team = sorted(proper_team, key=lambda x: sum([battle_array[y]["damage"] for y in x]), reverse=True)

    proper_team_str = []
    sn2videostr = {}
    for team_indexs in proper_team:  # [i,j]
        team_str = []
        for team_index in team_indexs:  # i
            team_info = battle_array[team_index]  # {}
            team_str.append(
                f'{team_info["sn"]:<5s} {team_info["damage"]:5d}w {" ".join([chara.fromid(unit).name for unit in team_info["units"]])}')
            # for video in team_info["videos"]:
            #     team_str.append(f'{video["text"]} {video["url"]} {video["note"]}')
            # if team_info["sn"] not in sn2videostr:
            #     videostr = []
            #     for video in team_info["videos"]:
            #         videostr.append(f'{video["text"]} {video["url"]} {video["note"]}')
            #     sn2videostr[team_info["sn"]] = '\n'.join(videostr)
        proper_team_str.append('\n'.join(team_str))

    # proper_team_videostr = []
    # for sn, videostr in sn2videostr.items():
    #     if '\n' in videostr:
    #         proper_team_videostr.append(f'{sn:<5s}\n{videostr}')
    #     else:
    #         proper_team_videostr.append(f'{sn:<5s} {videostr}')
    #
    # team_outp = '\n\n'.join(proper_team_str)
    # video_outp = '\n'.join(proper_team_videostr)
    # with open(join(curpath, "timeline_status_temp.txt"), "w", encoding='utf-8') as fp:
    #     print(f'自动配刀：\n{team_outp}\n\n阵容信息：\n{video_outp}', file=fp)
    # return team_outp, video_outp

    team_outp = ('\n\n' if (knife > 1) else "\n").join(proper_team_str)

    # with open(join(curpath, "timeline_status_temp.txt"), "w", encoding='utf-8') as fp:
    #    print(f'自动配刀：\n{team_outp}', file=fp)

    if len(team_outp):
        return f'自动配刀：\n{team_outp}\n\n发送“查轴[轴号]”以获取链接等详细信息。例：查轴{battle_array[proper_team[0][0]]["sn"]}'
    else:
        return '无推荐配刀'


async def _get_clan_battle_info(account_info, boss, stage, worktype) -> str:
    try:
        info = await query.get_clan_battle_info(account_info)
    except Exception as e:
        return f'Fail. {e}'
    else:
        s = []
        s.append(f'今日体力点：{info.get("point", "unknown")}/900')
        s.append(
            f'未出整刀数：{info.get("remaining_count", "unknown")}刀/共{info.get("point", 900)//300}刀'
        )

        knife_left = info.get("remaining_count", 0) + 3 - \
            info.get("point", 900) // 300
        used_unit_id = info.get("used_unit", [])

        used_unit_str = " ".join(
            [chara.fromid(int(unit) // 100).name for unit in used_unit_id])
        s.append(f'已用角色：{used_unit_str if used_unit_str != "" else "无"}')

        using_unit_id = info.get("using_unit", [])
        using_unit_str = " ".join(
            [chara.fromid(int(unit) // 100).name for unit in using_unit_id])
        if using_unit_str == "":
            s.append(f'补偿刀：无')
        else:
            s.append(f'补偿刀：{info.get("carry_over_time", "unknown")}秒')
            s.append(f'补偿角色：{using_unit_str}')

        s = '\n'.join(s)
        if knife_left:
            from ...autobox import _get_box_id_list_from_pcrid
            user_box = set(_get_box_id_list_from_pcrid(account_info["pcrid"]))
            # print(f'该账号拥有的角色\n{user_box}')
            used_box = set(int(uid) // 100 for uid in used_unit_id)
            # print(f'今日出刀已用角色 {used_unit_str}\n{used_box}')
            avail_box = user_box - used_box
            # print(f'该账号当前实际可用角色\n{avail_box}')
            if len(avail_box):
                team_str = await get_proper_team(knife_left, avail_box, boss, stage, worktype)
                return f'{s}\n{team_str}\n发送“自动配刀帮助”获取详细筛选方式'

        return s

team_match_auto_help_str = '''
自动获取该账号今日当前可用角色（会上号）。
随后给出可选配刀组合，按伤害降序排序，输出前6套。
可以按boss号、周目、刀型筛选。

指令：
# 自动配刀
# 自动配刀@somebody
# 自动配刀@somebody [boss号] [周目] [刀型]

boss号：默认为12345
周目：默认为4（D面）
刀型：默认为12（1为手动刀，2为auto刀，3为尾刀）

例：查询ellye当前可出的，目标boss为D2D3的尾刀轴：
# 自动配刀@ellye 23 4 3
'''.strip()


@sv.on_prefix(("自动配刀帮助"))
async def team_match_auto_help(bot, ev):
    await bot.send(ev, team_match_auto_help_str)


async def get_team_match_params(bot, ev):
    msg = ev.message.extract_plain_text().strip().split()

    def preprocess(st: str, mi: int, ma: int):
        lis = list(sorted(list(set([int(i) if i.isdigit() and int(
            i) >= mi and int(i) <= ma else 0 for i in st]) - set([0]))))
        return lis if len(lis) else [i for i in range(mi, ma + 1)]
    boss = [1, 2, 3, 4, 5]
    stage = [4]
    worktype = [1, 2]
    stagename = {1: 'A', 2: 'B', 3: 'C', 4: 'D'}
    worktypename = {1: "手动", 2: "auto", 3: "尾"}
    if len(msg) >= 3:
        boss = preprocess(msg[-3], 1, 5)
        stage = preprocess(msg[-2], 1, 4)
        worktype = preprocess(msg[-1], 1, 3)
    # elif len(msg) == 2:
    #     await bot.send(ev, f"参数数量错误！\n\n{team_match_auto_help_str}")
    #     raise RuntimeError("Number of Params Error")
    ss = f'筛选{"".join([stagename[k] for k in stage])}面{"".join([str(l) for l in boss])}号boss的{"/".join([worktypename[j] for j in worktype])}刀'
    return boss, stage, worktype, ss

team_match_help_str = '''
根据指定给出可选配刀组合，按伤害降序排序，输出前6套。

指令：
配刀 [刀数] [boss号] [周目] [刀型]
boss号：1~5 周目：1~4
刀型：1为手动刀，2为auto刀，3为尾刀

例：查询C面三刀组合阵容：
配刀 3 12345 3 12
'''.strip()


@sv.on_prefix(("配刀帮助"))
async def team_match_help(bot, ev):
    await bot.send(ev, team_match_help_str)


@sv.on_prefix(("配刀"))
async def get_team_match(bot, ev):
    try:
        knife = max(
            1, min(3, int(ev.message.extract_plain_text().strip().split()[0])))
    except:
        await bot.send(ev, f'参数错误！\n\n{team_match_help_str}')
    boss, stage, worktype, ss = await get_team_match_params(bot, ev)
    ss = ss.strip() + f' {knife}刀组合'
    ret = await get_proper_team(knife, None, boss, stage, worktype)
    await bot.send(ev, f'{ss}\n{ret}\n发送“配刀帮助”获取详细筛选方式')


@sv.on_prefix(("#自动配刀"))
# 自动配刀<@人> 不ata默认自己
async def get_team_match_auto(bot, ev):
    try:
        account_info, qqid, nam = await get_target_account(bot, ev, True)
    except:
        return

    boss, stage, worktype, ss = await get_team_match_params(bot, ev)
    clan_battle_info = await _get_clan_battle_info(account_info, boss, stage, worktype)
    await bot.send(ev, f'{nam}\n{ss}\n{clan_battle_info}')
