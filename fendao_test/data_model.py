import re
from typing import Dict, List, TypedDict

from pydantic import BaseModel, Field, ValidationError


class VideoItem(BaseModel):
    text: str = ""
    url: str = ""
    note: str = ""


class HomeworkItem(BaseModel):
    sn: str
    unit: List[int]
    damage: int
    info: str = ""
    video: List[VideoItem] = Field(default_factory=list)


class DataItem(BaseModel):
    stage: int
    # Boss-detail/part metadata is unrelated to homework and has its own schema.
    homework: List[HomeworkItem]


class HomeWorkData(BaseModel):
    status: int
    data: List[DataItem]


class VideoDictItem(TypedDict):
    text: str
    url: str
    note: str


class HomeWorkDictItem(TypedDict):
    unit: List[int]
    damage: int
    info: str
    video: List[VideoDictItem]


WorkCache = List[Dict[str, Dict[str, HomeWorkDictItem]]]
WORK_ID = re.compile(r"([A-Z])(?:[TW])?([1-5])[0-9]{2}")


def work_location(work_id: str):
    match = WORK_ID.fullmatch(work_id.upper())
    if match is None:
        return None
    stage = str(ord(match[1]) - ord("A") + 1)
    return int(match[2]) - 1, stage


def empty_work_cache() -> WorkCache:
    return [{} for _ in range(5)]


def _add_work(cache: WorkCache, work: HomeworkItem, location):
    boss_index, stage = location
    cache[boss_index].setdefault(stage, {})[work.sn.upper()] = work.dict(exclude={"sn"})


def build_work_cache(payload: HomeWorkData) -> WorkCache:
    if payload.status != 1:
        raise ValueError(f"作业网返回非成功状态：{payload.status}")
    cache = empty_work_cache()
    for group in payload.data:
        for work in group.homework:
            location = work_location(work.sn)
            if location is None or location[1] != str(group.stage):
                raise ValueError(f"作业编号与阶段不符：{work.sn!r}（阶段 {group.stage}）")
            _add_work(cache, work, location)
    return cache


def restore_work_cache(raw) -> WorkCache:
    """Read canonical caches and the previous unit_id/video_link form."""
    cache = empty_work_cache()
    if not isinstance(raw, list):
        return cache
    for boss in raw:
        if not isinstance(boss, dict):
            continue
        for stage in boss.values():
            if not isinstance(stage, dict):
                continue
            for work_id, entry in stage.items():
                location = work_location(work_id)
                if not isinstance(entry, dict) or location is None:
                    continue
                try:
                    work = HomeworkItem(
                        sn=work_id, damage=entry.get("damage"), info=entry.get("info", ""),
                        unit=entry.get("unit", entry.get("unit_id")),
                        video=entry.get("video", entry.get("video_link", [])),
                    )
                except ValidationError:
                    continue
                _add_work(cache, work, location)
    return cache
