"""Tests for the read-only Scryfall mirror client (scryfall.py)."""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scryfall import Scryfall, ScryfallError, fts_query

BOLT = "bolt-oid"
HYDRA = "hydra-oid"
MIZZIX = "mizzix-oid"
ELEMS = ["elem-1", "elem-2", "elem-3"]

# 7 rulings on Bolt, newest 2025-02-07; one is the energy-counters ruling.
BOLT_RULINGS = [
    ("2011-01-01", "wotc", "Lightning Bolt deals 3 damage to any target."),
    ("2013-05-01", "wotc", "Damage dealt by Lightning Bolt is fire damage."),
    ("2015-06-01", "wotc", "Lightning Bolt can target a player."),
    ("2017-07-01", "wotc", "Energy counters are a kind of counter a player may have."),
    ("2019-08-01", "wotc", "Lightning Bolt's damage is not prevented by protection from red."),
    ("2024-06-18", "wotc", "Energy counters are a kind of counter that a player may have."),
    ("2025-02-07", "wotc", "If Lightning Bolt targets a creature with protection, damage still applies."),
]

SCHEMA = """
CREATE TABLE cards (
    id TEXT PRIMARY KEY,
    oracle_id TEXT,
    name TEXT NOT NULL,
    mana_cost TEXT,
    type_line TEXT,
    oracle_text TEXT,
    set_code TEXT,
    collector_number TEXT,
    released_at TEXT,
    image_uris TEXT
);
CREATE INDEX idx_name_lower ON cards(LOWER(name));
CREATE VIRTUAL TABLE cards_fts USING fts5(oracle_text, type_line, content='cards', content_rowid='rowid');
CREATE TRIGGER cards_ai AFTER INSERT ON cards BEGIN
    INSERT INTO cards_fts(rowid, oracle_text, type_line) VALUES (NEW.rowid, NEW.oracle_text, NEW.type_line);
END;
CREATE TABLE rulings (
    id INTEGER PRIMARY KEY,
    oracle_id TEXT NOT NULL,
    source TEXT,
    published_at TEXT,
    comment TEXT NOT NULL
);
CREATE VIRTUAL TABLE rulings_fts USING fts5(comment, content='rulings', content_rowid='id');
CREATE TABLE comp_rules (
    rule_no TEXT PRIMARY KEY,
    title TEXT,
    body TEXT
);
CREATE VIRTUAL TABLE comp_rules_fts USING fts5(title, body, content='comp_rules', content_rowid='rowid');
"""


def build_fixture_db(path: Path) -> Path:
    """Create the real schema and a small fixture set. Returns the path."""
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    cards = [
        # id, oracle_id, name, mana_cost, type_line, oracle_text, set_code, cn, released_at, image_uris
        ("b1", BOLT, "Lightning Bolt", "{R}", "Instant", "Lightning Bolt deals 3 damage to any target.", "slc", "123", "2026-11-02", json.dumps({"normal": "https://img/bolt.png"})),
        ("b2", BOLT, "Lightning Bolt", "{R}", "Instant", "Lightning Bolt deals 3 damage to any target.", "4ed", "123", "1993-07-01", None),
        ("h1", HYDRA, "Lightning Hydra", "{2}{R}", "Creature — Hydra", "Lightning Hydra deals bolt damage.", "slc", "124", "2026-11-02", None),
        ("m1", MIZZIX, "Mizzix's Mastery", "{2}{U}{R}", "Sorcery", "Exile top cards.", "c19", "127", "2019-05-03", None),
        ("e1", ELEMS[0], "Elemental", "{1}{R}", "Creature — Elemental", "An elemental.", "core", "1", "2020-01-01", None),
        ("e2", ELEMS[1], "Elemental", "{2}{G}", "Creature — Elemental", "An elemental.", "core", "2", "2020-01-01", None),
        ("e3", ELEMS[2], "Elemental", "{3}{W}", "Creature — Elemental", "An elemental.", "core", "3", "2020-01-01", None),
    ]
    con.executemany(
        "INSERT INTO cards (id, oracle_id, name, mana_cost, type_line, oracle_text, set_code, collector_number, released_at, image_uris) VALUES (?,?,?,?,?,?,?,?,?,?)",
        cards,
    )
    rid = 0
    for oid, (date, source, comment) in zip([BOLT] * len(BOLT_RULINGS), BOLT_RULINGS):
        rid += 1
        con.execute("INSERT INTO rulings (id, oracle_id, source, published_at, comment) VALUES (?,?,?,?,?)", (rid, oid, source, date, comment))
    rid += 1
    con.execute("INSERT INTO rulings (id, oracle_id, source, published_at, comment) VALUES (?,?,?,?,?)", (rid, HYDRA, "wotc", "2026-01-01", "Lightning Hydra's ability triggers."))
    con.execute("INSERT INTO rulings_fts(rowid, comment) SELECT id, comment FROM rulings")
    con.executemany("INSERT INTO comp_rules (rule_no, title, body) VALUES (?,?,?)", [
        ("100", "General", "A player may do things."),
        ("704.5d", "Damage", "Some continuous effects use damage. Damage is dealt."),
    ])
    con.execute("INSERT INTO comp_rules_fts(rowid, title, body) SELECT rowid, title, body FROM comp_rules")
    con.commit()
    con.close()
    return path


class ScryfallCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = build_fixture_db(Path(self.tmp.name) / "cards.db")
        self.client = Scryfall(self.db)

    async def test_exact_finds_card(self):
        cards = await self.client.exact("lightning bolt")
        self.assertEqual(len(cards), 1)
        # newest printing (slc, 2026-11-02) wins; image from its image_uris.normal
        self.assertEqual(cards[0].set_code, "slc")
        self.assertEqual(cards[0].image_url, "https://img/bolt.png")

    async def test_exact_case_and_apostrophe(self):
        cards = await self.client.exact("MIZZIX'S MASTERY")  # ASCII apostrophe
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].name, "Mizzix's Mastery")

    async def test_exact_ambiguous(self):
        cards = await self.client.exact("elemental")
        self.assertEqual(len(cards), 3)
        self.assertEqual(len({c.oracle_id for c in cards}), 3)

    async def test_exact_miss(self):
        self.assertEqual(await self.client.exact("black lotus"), [])

    async def test_search_dedupes_printings(self):
        cards = await self.client.search("bolt", limit=10)
        bolts = [c for c in cards if c.name == "Lightning Bolt"]
        self.assertEqual(len(bolts), 1)  # one entry per oracle_id, not per printing
        self.assertTrue(any(c.name == "Lightning Hydra" for c in cards))
        self.assertEqual(cards[0].name, "Lightning Bolt")  # name LIKE beats FTS rank

    async def test_search_caps_at_limit(self):
        con = sqlite3.connect(self.db)
        con.executemany("INSERT INTO cards (id, oracle_id, name, type_line, released_at) VALUES (?,?,?,?,?)",
                        [(f"w{i}", f"w-oid-{i}", f"Widget {i}", "Creature", "2020-01-01") for i in range(12)])
        con.commit(); con.close()
        cards = await self.client.search("widget", limit=10)
        self.assertEqual(len(cards), 10)

    async def test_rulings_newest_first_and_capped(self):
        rulings = await self.client.rulings(BOLT, limit=5)
        self.assertEqual(len(rulings), 5)
        self.assertEqual(rulings[0].published_at, "2025-02-07")
        self.assertEqual(await self.client.count_rulings(BOLT), 7)

    async def test_printings_ordered(self):
        printings = await self.client.printings(BOLT)
        self.assertEqual(len(printings), 2)
        self.assertEqual(printings[0].set_code, "slc")   # newest first
        self.assertEqual(printings[1].set_code, "4ed")

    async def test_printings_set_filter(self):
        only = await self.client.printings(BOLT, set_code="slc")
        self.assertEqual([c.set_code for c in only], ["slc"])
        self.assertEqual(await self.client.printings(BOLT, set_code="nope"), [])

    async def test_rules_search_both_tables(self):
        hits, ruling_hits = await self.client.rules_search("damage", limit=3)
        self.assertTrue(any(h.rule_no == "704.5d" for h in hits))
        _, energy = await self.client.rules_search("energy counters", limit=3)
        self.assertTrue(len(energy) >= 1)

    async def test_fts_query_syntax_safe(self):
        q = fts_query('bolt "x" -y OR*')
        self.assertNotIn("-", q)  # the dash is stripped, not passed through
        # querying with it must not raise
        await self.client.rules_search('bolt "x" -y OR*', limit=3)

    async def test_missing_db_raises(self):
        with self.assertRaises(ScryfallError) as ctx:
            await Scryfall("/nonexistent/x.db").exact("x")
        self.assertIn("/nonexistent/x.db", str(ctx.exception))

    async def test_missing_table_raises(self):
        con = sqlite3.connect(self.db)
        con.execute("DROP TABLE rulings"); con.commit(); con.close()
        with self.assertRaises(ScryfallError):
            await self.client.rulings(BOLT)

    async def test_search_fts_bounded(self):
        # A broad term matches every card via FTS; the fetch must be bounded, not all of them.
        con = sqlite3.connect(self.db)
        con.executemany(
            "INSERT INTO cards (id, oracle_id, name, oracle_text, released_at) VALUES (?,?,?,?,?)",
            [(f"q{i}", f"q-oid-{i}", f"Q Card {i}", "quantum energy flux", "2020-01-01") for i in range(40)],
        )
        con.commit(); con.close()
        calls = []
        orig = self.client._all

        async def spy(sql, params=()):
            rows = await orig(sql, params)
            calls.append((sql, len(rows)))
            return rows

        self.client._all = spy
        cards = await self.client.search("quantum", limit=5)
        self.assertEqual(len(cards), 5)
        fts_rows = [n for sql, n in calls if "cards_fts MATCH" in sql]
        self.assertTrue(fts_rows)
        self.assertLessEqual(max(fts_rows), 20)  # bounded well below the 40 matches


if __name__ == "__main__":
    unittest.main()
