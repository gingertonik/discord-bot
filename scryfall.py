"""
Read-only client for the local Scryfall mirror (~/Projects/scryfall-local/data/cards.db).

Point SCRYFALL_DB elsewhere if the mirror lives somewhere other than the default. One
read-only connection per query: the weekly refresh cron may swap the DB file underneath a
long-lived handle, and a `LOWER(name) LIKE` scan over ~552k rows must not stall the event loop.
"""

import json
import re
import sqlite3
from dataclasses import dataclass

import aiosqlite


class ScryfallError(Exception):
    """The card database is missing, or a table it needs is mid-swap."""


@dataclass(frozen=True)
class Card:
    oracle_id: str
    name: str
    mana_cost: str | None
    type_line: str | None
    oracle_text: str | None
    image_url: str | None
    set_code: str | None
    collector_number: str | None
    released_at: str | None


@dataclass(frozen=True)
class Ruling:
    published_at: str | None
    source: str | None
    comment: str


@dataclass(frozen=True)
class RuleHit:
    rule_no: str
    title: str | None
    snippet: str


def fts_query(text: str) -> str:
    """Turn free text into an FTS5 MATCH expression: each token quoted as a phrase, joined with OR."""
    tokens = re.findall(r"[A-Za-z0-9]+", text)
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens)


def _image(uris_json: str | None) -> str | None:
    if not uris_json:
        return None
    try:
        uris = json.loads(uris_json)
    except (ValueError, TypeError):
        return None
    return uris.get("normal") or uris.get("large")


def _card(row) -> Card:
    return Card(
        oracle_id=row["oracle_id"],
        name=row["name"],
        mana_cost=row["mana_cost"],
        type_line=row["type_line"],
        oracle_text=row["oracle_text"],
        image_url=_image(row["image_uris"]),
        set_code=row["set_code"],
        collector_number=row["collector_number"],
        released_at=row["released_at"],
    )


CARD_COLS = "id, oracle_id, name, mana_cost, type_line, oracle_text, set_code, collector_number, released_at, image_uris"


class Scryfall:
    def __init__(self, db_path):
        self.path = str(db_path)

    async def _all(self, sql: str, params: tuple = ()):
        """Run one query on a fresh read-only connection. Converts connect and table errors
        (the Monday refresh wipes rulings/comp_rules mid-swap) into ScryfallError."""
        try:
            async with aiosqlite.connect(f"file:{self.path}?mode=ro", uri=True) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(sql, params) as cur:
                    return await cur.fetchall()
        except sqlite3.OperationalError as e:
            if "unable to open database file" in str(e):
                raise ScryfallError(
                    f"Can't open the card database at {self.path}. Point SCRYFALL_DB at ~/Projects/scryfall-local/data/cards.db."
                ) from None
            raise ScryfallError(
                f"Card database query failed ({e}). The Monday refresh may be mid-swap; try again shortly."
            ) from None

    async def exact(self, name: str) -> list[Card]:
        """One card per distinct oracle_id whose name matches case-insensitively, newest printing first."""
        rows = await self._all(
            f"SELECT {CARD_COLS} FROM cards WHERE LOWER(name) = LOWER(?) ORDER BY released_at DESC", (name,)
        )
        seen: set[str] = set()
        out: list[Card] = []
        for row in rows:
            if row["oracle_id"] in seen:
                continue
            seen.add(row["oracle_id"])
            out.append(_card(row))
        return out

    async def search(self, query: str, limit: int = 10) -> list[Card]:
        """Name LIKE first (exact, then prefix, then shorter name), filled by FTS on oracle text.
        Deduped by oracle_id, at most `limit`."""
        term = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{term}%"
        rows = await self._all(
            f"SELECT {CARD_COLS} FROM cards WHERE LOWER(name) LIKE ? ESCAPE '\\' "
            "ORDER BY (LOWER(name) = ?) DESC, (LOWER(name) LIKE ?) DESC, LENGTH(name), released_at DESC LIMIT ?",
            (like, query.lower(), like.lower(), limit),
        )
        seen: set[str] = set()
        out: list[Card] = []
        for row in rows:
            if row["oracle_id"] in seen:
                continue
            seen.add(row["oracle_id"])
            out.append(_card(row))
        if len(out) < limit:
            q = fts_query(query)
            if q:
                fts_rows = await self._all(
                    f"SELECT c.id, c.oracle_id, c.name, c.mana_cost, c.type_line, c.oracle_text, c.set_code, "
                    f"c.collector_number, c.released_at, c.image_uris FROM cards_fts f JOIN cards c ON c.rowid = f.rowid "
                    "WHERE cards_fts MATCH ? ORDER BY rank LIMIT ?",
                    (q, max(limit * 4, 20)),
                )
                for row in fts_rows:
                    if len(out) >= limit:
                        break
                    if row["oracle_id"] in seen:
                        continue
                    seen.add(row["oracle_id"])
                    out.append(_card(row))
        return out[:limit]

    async def rulings(self, oracle_id: str, limit: int = 5) -> list[Ruling]:
        rows = await self._all(
            "SELECT published_at, source, comment FROM rulings WHERE oracle_id = ? ORDER BY published_at DESC LIMIT ?",
            (oracle_id, limit),
        )
        return [Ruling(published_at=r["published_at"], source=r["source"], comment=r["comment"]) for r in rows]

    async def count_rulings(self, oracle_id: str) -> int:
        rows = await self._all("SELECT count(*) AS n FROM rulings WHERE oracle_id = ?", (oracle_id,))
        return rows[0]["n"]

    async def printings(self, oracle_id: str, set_code: str | None = None, cn: str | None = None) -> list[Card]:
        sql = f"SELECT {CARD_COLS} FROM cards WHERE oracle_id = ?"
        params: list = [oracle_id]
        if set_code:
            sql += " AND set_code = ?"
            params.append(set_code)
        if cn:
            sql += " AND collector_number = ?"
            params.append(cn)
        sql += " ORDER BY released_at DESC"
        rows = await self._all(sql, tuple(params))
        return [_card(r) for r in rows]

    async def rules_search(self, query: str, limit: int = 3) -> tuple[list[RuleHit], list[Ruling]]:
        q = fts_query(query)
        if not q:
            return [], []
        cr_rows = await self._all(
            "SELECT c.rule_no, c.title, snippet(comp_rules_fts, 1, '', '', ' …', 24) AS snip "
            "FROM comp_rules_fts JOIN comp_rules c ON c.rowid = comp_rules_fts.rowid "
            "WHERE comp_rules_fts MATCH ? ORDER BY rank LIMIT ?",
            (q, limit),
        )
        hits = [RuleHit(rule_no=r["rule_no"], title=r["title"], snippet=r["snip"]) for r in cr_rows]
        rul_rows = await self._all(
            "SELECT r.published_at, r.source, r.comment FROM rulings_fts JOIN rulings r ON r.id = rulings_fts.rowid "
            "WHERE rulings_fts MATCH ? ORDER BY rank LIMIT ?",
            (q, limit),
        )
        rulings = [Ruling(published_at=r["published_at"], source=r["source"], comment=r["comment"]) for r in rul_rows]
        return hits, rulings
