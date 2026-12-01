from dataclasses import dataclass
from loguru import logger
import json
import itertools
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict, List, Optional, Tuple, Union
import httpx
from pydantic import ValidationError
from .data_model import (
    HomeWorkData, HomeWorkDictItem, build_work_cache, restore_work_cache, work_location,
)
from ..basedata import FilePath, stage_dict
from ..util.tools import load_config
from ..util.auto_boss import clan_boss_info
from hoshino.modules.priconne._pcr_data import CHARA_NAME

clanbattlework_path = FilePath.homework_cache.value

MAX_CALCULATE_LIMIT = 114514  # 最大计算量
MAX_RESULT = 3  # 最大获取结果数
MAX_QUERY = 8  # 一个boss显示几个作业
MAX_SINGLE_BOSS = 3  # 一个阶段中一个boss显示几个作业
# 当前会战 D/E 合并；关闭后作业查询和计分均按原阶段。
MERGE_D_E_STAGES = True


class ClanBattleWorkManage:
    def __init__(self, cache_path=clanbattlework_path):
        self.cache_path = Path(cache_path)
        self.clanbattle_work = restore_work_cache(load_config(self.cache_path))

    def get_work_by_id(self, work_id: str) -> Optional[HomeWorkDictItem]:
        location = work_location(work_id)
        if location is None:
            return None
        boss, stage = location
        return self.clanbattle_work[boss].get(stage, {}).get(work_id.upper())

    def filter_by_boss(self, boss: Union[int, str]) -> Dict[str, Dict[str, HomeWorkDictItem]]:
        try:
            order = int(boss)
        except (TypeError, ValueError):
            return {}
        return self.clanbattle_work[order - 1] if 1 <= order <= 5 else {}

    def filter_by_stage(
        self, stage: Union[int, str], show_dict: Dict[str, Dict[str, HomeWorkDictItem]]
    ) -> Dict[str, HomeWorkDictItem]:
        key = str(stage).upper()
        if not key.isdecimal():
            key = str(stage_dict.get(key, ""))
        if MERGE_D_E_STAGES and key == "4":
            # Keep source IDs and cache keys intact so explicit E queries still work.
            return {**show_dict.get("4", {}), **show_dict.get("5", {})}
        return show_dict.get(key, {})

    def filter_by_type(
        self, dao_type: str, show_list: Dict[str, HomeWorkDictItem]
    ) -> Dict[str, HomeWorkDictItem]:
        dao_type = dao_type.upper()
        return {
            work_id: work
            for work_id, work in show_list.items()
            if self.judge_type(work_id, dao_type)
        }

    def judge_type(self, work_id: str, dao_type: str) -> bool:
        if "T" in dao_type and "T" in work_id:
            return True
        if "W" in dao_type and "W" in work_id:
            return True
        return "S" in dao_type and len(work_id[:-3]) == 1

    def query_work_by_units(self, units: List[int], stage: str, boss: int) -> List[str]:
        works = self.filter_by_stage(stage, self.filter_by_boss(boss))
        return [
            work_id for work_id in works if set(units) <= set(works[work_id]["unit"])
        ]

    def work_id2units(self, work_id: str) -> List[int]:
        work = self.get_work_by_id(work_id)
        return work["unit"] if work else []

    def get_boss_work(
        self, stage: Union[int, str], boss: Union[int, str], dao_type="TWS"
    ) -> Dict[str, HomeWorkDictItem]:  # type,T自动，W尾刀，S手动

        return self.filter_by_type(
            dao_type, self.filter_by_stage(stage, self.filter_by_boss(boss))
        )

    def _write_cache(self, cache):
        temp_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.cache_path.parent, delete=False,
            ) as file:
                temp_path = Path(file.name)
                json.dump(cache, file, ensure_ascii=False)
            os.replace(temp_path, self.cache_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    async def get_clanbattlework(self):
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                res = await client.get(
                    "https://www.caimogu.cc/gzlj/data?date=&lang=zh-cn",
                    headers={"x-requested-with": "XMLHttpRequest"},
                )
                res.raise_for_status()
                data = HomeWorkData.parse_obj(res.json())
            cache = build_work_cache(data)
            if not any(cache):
                logger.info("作业网暂未返回作业，保留现有缓存")
                return False
            self._write_cache(cache)
            self.clanbattle_work = cache
            return True
        except ValidationError as error:
            errors = error.errors()
            first = errors[0]
            location = " -> ".join(map(str, first["loc"]))
            logger.warning(f"作业数据校验失败（{len(errors)} 项），首项 {location}: {first['msg']}；保留现有缓存")
        except (httpx.HTTPError, ValueError, OSError) as error:
            logger.warning(f"刷新 Caimogu 作业失败：{error}；保留现有缓存")
        return False


clanbattle_work = ClanBattleWorkManage()


def type2chinese(type: str):
    msg = ""
    type_edit = type.upper()
    if "S" in type_edit:
        msg += "手动"
    if "T" in type_edit:
        msg += "自动"
    if "W" in type_edit:
        msg += "尾刀"
    return "" if msg == "手动自动尾刀" else msg


def letter2stageid(stage_letter: str):
    return str(stage_dict[stage_letter.upper()])


@dataclass
class BossWorkDetailData:
    unit: List[int]
    damage: int
    score: int
    work_id: str


@dataclass
class TeamData:
    damage: int
    score: int
    teamid_list: List[str]


class MissingStageRate(ValueError):
    pass


class TimaAxis:

    def __init__(
        self, stage: str, arrange: str, set_type: str = "TS", all_boss: List[int] = None
    ):
        if all_boss is None:
            all_boss = []
        self.set_stage = stage.upper()
        self.set_arrange = arrange
        self.set_type = set_type.upper()
        self.all_boss = all_boss

    def set_black(self, loss_units=None, black_units=None, black_work=None):
        if loss_units is None:
            loss_units = []
        if black_units is None:
            black_units = []
        if black_work is None:
            black_work = []
        self.loss_units = loss_units
        self.black_units = black_units
        self.black_work = black_work
        self.box = set(CHARA_NAME) - set(loss_units)

    def judge2team(self, x, y):
        return len(set(x + y)) > 8

    def same_chara(self, x, y):
        return 10 - len(x | y)

    def have_chara(self, x):
        return len(x & self.box)

    def have_84(self, x, y):
        return self.have_chara(x) >= 8 and self.have_chara(y) >= 4

    def check_available(self, perm: Tuple[BossWorkDetailData]):

        knife = len(perm)

        check = False

        # 五个角色里有4个可用即可
        if knife == 1 and self.have_chara(set(perm[0].unit)) >= 4:
            check = True

        elif knife == 2:  # 剩2刀没出
            x, y = set(perm[0].unit), set(perm[1].unit)
            if self.same_chara(x, y) == 0:  # 如果没有重复
                if self.have_chara(x) >= 4 and self.have_chara(y) >= 4:
                    # 这两队中每队的5个角色要有4个
                    check = True
                elif (
                    self.same_chara(x, y) <= 2 and self.have_chara(x | y) >= 8
                ):  # 有1~2个重复
                    # 这两队中出现的角色要有8个
                    check = True

        elif knife == 3:  # 剩3刀没出
            x, y, z = set(perm[0].unit), set(perm[1].unit), set(perm[2].unit)
            jxy, jyz, jxz = (
                self.same_chara(x, y),
                self.same_chara(y, z),
                self.same_chara(x, z),
            )  # 获取两两之间重复角色
            if jxy < 3 and jyz < 3 and jxz < 3 and jxy + jxz + jyz <= 3:
                # print("无冲，接下来判断当前账号是否可用")
                if jxy + jxz + jyz == 3:  # 210/111
                    if set(x | y | z).issubset(self.box):  # 三队中出现的所有角色都要有
                        check = True
                elif (jxy == 0) + (jxz == 0) + (jyz == 0) == 2:  # 200/100:  # 200/100
                    # 重复的两队有8个角色 另一队有4个
                    if (
                        jxy
                        and self.have_84(x | y, z)
                        or jxz
                        and self.have_84(x | z, y)
                        or jyz
                        and self.have_84(y | z, x)
                    ):
                        check = True
                elif jxy + jxz + jyz == 0:  # 000
                    if (
                        self.have_chara(x) >= 4
                        and self.have_chara(y) >= 4
                        and self.have_chara(z) >= 4
                    ):  # 每队有4个
                        check = True
                else:  # 110:
                    if self.have_chara(x | y | z) >= 12:
                        # 三队中出现的所有角色（13个）要有任意12个
                        check = True
        if not check:
            return False, 0, 0, []

        total_damage = 0
        total_score = 0
        teamid_list = []
        for data in perm:
            total_damage += data.damage
            total_score += data.score
            teamid_list.append(data.work_id)
        teamid_list.sort()
        return True, TeamData(total_damage, total_score, teamid_list)

    def get_result(self, work_list: List[List[BossWorkDetailData]]):
        res = []
        seen = set()
        for perm in itertools.product(*work_list):
            data = self.check_available(perm)
            if data[0]:
                _, team = data
                key = tuple(team.teamid_list)
                if key not in seen:
                    seen.add(key)
                    res.append(team)
                    if len(res) >= MAX_CALCULATE_LIMIT:
                        break
        result = self.arrange_fen_dao(res, arrange=self.set_arrange)
        return result[:MAX_RESULT]

    def check_black_unit(self, units):
        return len(set(units) | set(self.black_units)) == len(units + self.black_units)

    def arrange_fen_dao(
        self, res: List[Union[BossWorkDetailData, TeamData]], arrange: str
    ):
        if arrange == "毛分":
            res.sort(key=lambda x: x.score, reverse=True)
        else:
            res.sort(key=lambda x: x.damage, reverse=True)
        return res

    def filter_black_work_id(self, works: Dict[str, HomeWorkDictItem]):
        return {
            work_id: work
            for work_id, work in works.items()
            if work_id not in self.black_work
        }

    def get_work_list(self, works, boss, stage):
        works = {code: work for code, work in self.filter_black_work_id(works).items()
                 if self.check_black_unit(work["unit"])}
        if not works:
            return []
        score_stage = int(stage)
        if MERGE_D_E_STAGES and score_stage == 5:
            score_stage = 4
        try:
            rate = clan_boss_info.get_boss_rate_by_stage(score_stage, int(boss))
        except IndexError as error:
            if self.set_arrange == "毛分":
                label = stage_dict[score_stage]
                raise MissingStageRate(f"缺少 {label} 面{boss}王计分倍率，请更新首领数据或改用【毛伤】。") from error
            rate = 0
        return self.arrange_fen_dao(
            [
                BossWorkDetailData(
                    work["unit"], work["damage"], work["damage"] * rate,
                    work_id,
                )
                for work_id, work in works.items()
            ],
            self.set_arrange,
        )

    async def fen_dao(self) -> List[TeamData]:
        # 默认不计算尾刀
        boss_choices = [[boss] for boss in self.all_boss] or [range(1, 6)] * 3
        if len(self.set_stage) == 1:
            stages = self.set_stage * len(boss_choices)
        elif len(self.set_stage) >= len(boss_choices):
            stages = self.set_stage
        else:
            return []

        work_list = []
        for stage_letter, bosses in zip(stages, boss_choices):
            stage = letter2stageid(stage_letter)
            candidates = []
            for boss in bosses:
                candidates.extend(self.get_work_list(
                    clanbattle_work.get_boss_work(stage, boss, self.set_type),
                    boss,
                    stage,
                ))
            work_list.append(candidates)
        return self.get_result(work_list)
