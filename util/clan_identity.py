"""Group-local PCR identities. Login credentials are never a link or a candidate."""

import json
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Player:
    name: str = ""
    observed_at: int = 0
    dao_count: float = 0
    last_dao_time: int = 0
    names: set = field(default_factory=set)

    def observe(self, name, when):
        if not name:
            return
        self.names.add(name)
        if not self.name or when >= self.observed_at:
            self.name, self.observed_at = name, when


@dataclass
class ClanPlayers:
    players: dict[int, Player]
    platform: Optional[int] = None

    def describe(self, uid):
        player = self.players.get(uid) or Player()
        return dict(viewer_id=str(uid), name=player.name, dao_count=player.dao_count,
                    last_dao_time=player.last_dao_time)

    def linked(self, accounts, manual_ids):
        verified = {
            account.viewer_id for account in accounts
            if account.viewer_id in self.players
            and (self.platform is None or self.platform == account.platform)
        }
        return [
            dict(self.describe(uid), source="login" if uid in verified else "group",
                 manual=uid in manual_ids)
            for uid in sorted(verified | manual_ids, key=lambda uid: (uid not in verified, uid))
        ]

    def candidates(self, accounts, manual_ids, group_names):
        verified_ids = {account.viewer_id for account in accounts}
        names = {normalize_name(name) for name in group_names if name} - {""}
        candidates = []
        for uid, player in self.players.items():
            if uid in verified_ids or uid in manual_ids:
                continue
            candidates.append(dict(self.describe(uid), recommended=normalize_name(player.name) in names))
        return sorted(candidates, key=lambda item: (
            not item["recommended"], normalize_name(item["name"]), int(item["viewer_id"]),
        ))

    def named_ids(self, name):
        return sorted(uid for uid, player in self.players.items() if name in player.names)


def normalize_name(name):
    return "".join(unicodedata.normalize("NFKC", name).casefold().split())


async def group_players(db, group_id, records):
    roster = await db.get_clan_roster(group_id)
    players = defaultdict(Player)
    for row in sorted(records, key=record_order):
        if row.pcrid and row.pcrid > 0:
            player = players[row.pcrid]
            player.observe(row.name, row.time)
            player.dao_count += 1 if row.flag == 0 else 0.5
            player.last_dao_time = max(player.last_dao_time, row.time)
    if roster:
        for uid, name in json.loads(roster.members).items():
            players[int(uid)].observe(name, roster.observed_at)
    return ClanPlayers(dict(players), roster.platform if roster else None)


def record_order(row):
    return row.time, row.id or 0


def records_by_player(records):
    result = defaultdict(list)
    for row in sorted(records, key=record_order):
        result[row.pcrid].append(row)
    return result
