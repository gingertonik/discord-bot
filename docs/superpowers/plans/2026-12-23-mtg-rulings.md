# MTG Rulings and Rules Commands — Implementation Plan (rev 2)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `;rulings <query>` (Scryfall-style card lookup with official rulings; `set:`/`cn:`/`unique:prints`/`!"exact"` specifiers, text lists for ambiguous or fuzzy matches) and `;judge <question>` (keyword search over the Comprehensive Rules and rulings) to the Discord bot, backed by the local Scryfall mirror.

**Architecture:** An async read-only client (`scryfall.py`, aiosqlite) over `~/Projects/scryfall-local/data/cards.db`, and a cog (`cogs/mtg.py`) following the existing hybrid-command pattern from `cogs/rules.py`/`cogs/music.py`. Version selection is Scryfall-style arguments (`set:`, `cn:`, `unique:prints`), not interactive views. No LLM; retrieval only.

**Tech Stack:** Python 3.10+ (venv runs 3.14), discord.py 2.7.1, `aiosqlite` (already in requirements.txt, used by pokestore.py), FTS5. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-23-mtg-rulings-design.md`

**Name pending Dillon:** the rules-search command is `;judge` throughout this plan (recommended: thematic, short). Alternatives he may pick: `;cr`, `;mtgjudge`. `;rules` is impossible: `cogs/rules.py` already registers it, and a duplicate hybrid command name fails cog load (`ExtensionFailed` → `sys.exit`).

## Global Constraints

- Read-only DB access: `aiosqlite.connect(f"file:{path}?mode=ro", uri=True)`, one connection per query. The Monday refresh cron is assumed to swap the DB file (from the mtg-deck-analysis skill, not verified this session), so never hold a handle open across queries.
- Queries run off the event loop naturally via aiosqlite (a `LOWER(name) LIKE '%bolt%'` scan of 552k rows measured 0.33s; stalling the gateway heartbeat is not acceptable).
- All user text goes into SQL as bound parameters; into FTS5 `MATCH` only through the `fts_query` builder (each token quoted as a phrase, joined with `OR`). LIKE patterns use an explicit `ESCAPE` clause and the term's `%`/`_` are escaped.
- Dropdowns hold at most 10 options (Discord rejects the message beyond that). Embed field values ≤ 1024 chars, embed description ≤ 4096; build both against the budget, do not assume the clip widths fit.
- Test data uses the ASCII apostrophe (U+0027), not the typographic one.
- Test command: `cd ~/Projects/discord-bot && .venv/bin/python -m unittest discover -s tests -q` (suite is unittest, pytest is not installed).
- Cog loads unconditionally (unlike music, which gates on env vars); a missing DB or missing tables (Monday 06:00–06:30 ET window wipes `rulings`/`comp_rules`) is a per-command `UserError` with a hint.

## Review Focus

Failure modes the spec implies that no single command test would catch on its own; each is pinned to a task below.

1. **DB missing or `SCRYFALL_DB` wrong** → commands must answer with the one-line hint, not crash. Pinned: Task 1 (client raises `ScryfallError`), Task 2 (cog turns it into `UserError`).
2. **Tables missing mid-week** (Monday wipe window) → "no such table" at query time, not connect time; answered with a hint. Pinned: Task 1 (fixture test drops `rulings`), Task 2 (cog message).
3. **FTS5 syntax in user input** (`"`, `*`, `-`, `OR`) in `;judge` or a search term → the query builder must not crash or change semantics. Pinned: Task 1.
4. **Long result lists** → `unique:prints` caps at `PRINTS_LISTED` (20) and fuzzy match lists cap at 10, each with an "…and N more" trailer. Pinned: Task 2.
5. **Rulings field overflow** → 5 rulings at 180-char clips plus prefixes exceeds 1024; the field must be built against the budget. Pinned: Task 2 (test with 5 long rulings asserting `len(field.value) <= 1024`).
6. **Ambiguous exact name** ("Elemental" has 31 oracle_ids) → a text list of the top 10 plus a "re-run with `set:CODE`" hint, not an arbitrary pick and not a dropdown. Pinned: Task 1 (`exact` returns a list), Task 2 (`test_ambiguous_text_list`).
7. **Several printings of one name** → the exact list dedupes by `oracle_id` (one entry per card, not per printing); the embed shows the newest printing's image and set/cn. Pinned: Task 1 (dedupe in `exact`), Task 2.
8. **Query parsing** → `set:`/`s:`, `cn:`/`number:`, `unique:prints`, and `!"..."` are pulled out correctly, codes uppercased, and a multi-word name with spaces survives parsing. Pinned: Task 2 (`test_set_specifier`, `test_cn_specifier`, `test_unique_prints`, `test_exact_shows_embed` with "lightning bolt").

---

### Task 1: `scryfall.py` client

**Files:**
- Create: `scryfall.py`
- Test: `tests/test_scryfall.py`

**Interfaces:**
- Produces (Task 2 and 3 consume these; all methods are `async`):
  - `class ScryfallError(Exception)`
  - `@dataclass(frozen=True) Card: oracle_id: str, name: str, mana_cost: str | None, type_line: str | None, oracle_text: str | None, image_url: str | None, set_code: str | None, collector_number: str | None, released_at: str | None`
  - `@dataclass(frozen=True) Ruling: published_at: str | None, source: str | None, comment: str`
  - `@dataclass(frozen=True) RuleHit: rule_no: str, title: str | None, snippet: str`
  - `class Scryfall: def __init__(self, db_path: str | Path)`; methods:
    - `async exact(name: str) -> list[Card]` — one card per distinct `oracle_id` matching the name case-insensitively, newest printing per oracle_id; empty list when nothing matches.
    - `async search(query: str, limit: int = 10) -> list[Card]` — deduped by `oracle_id`, at most `limit`.
    - `async rulings(oracle_id: str, limit: int = 5) -> list[Ruling]`
    - `async count_rulings(oracle_id: str) -> int`
    - `async printings(oracle_id: str, set_code: str | None = None, cn: str | None = None) -> list[Card]` — printings of that oracle_id, optionally filtered to one set and/or collector number, ordered `released_at DESC` (Lightning Bolt has 168 printings across 47 sets in the mirror).
    - `async rules_search(query: str, limit: int = 3) -> tuple[list[RuleHit], list[Ruling]]`
  - `def fts_query(text: str) -> str` — tokenizes, drops empties, quotes each token as a phrase, joins with `OR`; returns `""` when no tokens survive.

- [ ] **Step 1: Write the failing tests** in `tests/test_scryfall.py` (class `ScryfallCase(unittest.IsolatedAsyncioTestCase)`).

Fixture builder `build_fixture_db(path) -> Path` creates the real schema (copy DDL from `~/Projects/scryfall-local/data/cards.db`: `cards` with `idx_name_lower`, `cards_fts` external-content FTS5 over `oracle_text, type_line` with the insert trigger, `rulings`, `rulings_fts` over `comment`, `comp_rules`, `comp_rules_fts` over `title, body`) and inserts:
- Two printings of "Lightning Bolt" (same `oracle_id`; one `set_code="slc"` `collector_number="123"` with the newer `released_at` and `image_uris` JSON `{"normal": "https://img/bolt.png"}`, one `set_code="4ed"` `collector_number="123"` older), one printing of "Lightning Hydra" (different oracle_id, oracle text mentioning "bolt"), "Mizzix's Mastery" (ASCII apostrophe in name), and three cards named "Elemental" with three distinct oracle_ids (ambiguity fixture).
- Rulings: 7 for Bolt's oracle_id (dates 2011-01-01 … 2025-02-07, sources "wotc"), 1 for Hydra, 1 "energy counters" ruling (wotc, 2024-06-18) on Bolt's oracle_id so the rules-search ruling test has a hit.
- comp_rules rows: `("100", "General", "A player may ...")`, `("704.5d", "Damage", "... damage ...")`.

Tests (async, via `IsolatedAsyncioTestCase`):
- `test_exact_finds_card`: `await exact("lightning bolt")` returns one Card, the newest printing (higher `released_at`), `image_url == "https://img/bolt.png"`.
- `test_exact_case_and_apostrophe`: `await exact("MIZZIX'S MASTERY")` finds it (ASCII apostrophe).
- `test_exact_ambiguous`: `await exact("elemental")` returns 3 cards with 3 distinct oracle_ids.
- `test_exact_miss`: `await exact("black lotus")` is `[]`.
- `test_search_dedupes_printings`: `await search("bolt", limit=10)` returns one Bolt entry (not two) and Hydra; Bolt first (name LIKE beats FTS rank).
- `test_search_caps_at_limit`: fixture with 12 name-matching cards, `await search("card", limit=10)` returns 10.
- `test_rulings_newest_first_and_capped`: `await rulings(bolt_oracle_id, limit=5)` returns 5, first is 2025-02-07; `await count_rulings(bolt_oracle_id)` returns 7.
- `test_printings_ordered`: `await printings(bolt_oracle_id)` returns both Bolt printings, newest `released_at` first, each with its own `set_code`.
- `test_printings_set_filter`: `await printings(bolt_oracle_id, set_code="slc")` returns only the SLC printing; `set_code="nope"` returns `[]`.
- `test_rules_search_both_tables`: `await rules_search("damage", limit=3)` returns the 704.5d RuleHit with `rule_no == "704.5d"`; `await rules_search("energy counters", limit=3)` returns a ruling hit.
- `test_fts_query_syntax_safe`: `fts_query('bolt "x" -y OR*')` produces quoted phrases only; querying with it does not raise.
- `test_missing_db_raises`: `Scryfall("/nonexistent/x.db").exact("x")` raises `ScryfallError` mentioning the path.
- `test_missing_table_raises`: fixture DB with `rulings` table dropped → `await rulings(...)` raises `ScryfallError` mentioning the table (Monday-window case).

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_scryfall -v`
Expected: ERROR/FAIL, `ModuleNotFoundError: scryfall` (or fixture errors).

- [ ] **Step 3: Implement `scryfall.py`**

Module docstring in the style of `navidrome.py` (what it is, the env var, read-only, aiosqlite). `Scryfall.__init__` stores the path; each method opens a fresh read-only connection via an async `_connect()` helper raising `ScryfallError(f"Can't open the card database at {path}. Point SCRYFALL_DB at ~/Projects/scryfall-local/data/cards.db.")` on `aiosqlite.OperationalError`. Every query runs inside a helper that also converts `sqlite3.OperationalError` ("no such table") into `ScryfallError` with a hint that the Monday refresh may be mid-swap.

- `exact`: `SELECT ... FROM cards WHERE LOWER(name) = LOWER(?) ORDER BY released_at DESC`, parameterized; dedupe by `oracle_id` in Python keeping the first (newest) per oracle_id; build `Card` from the row, `image_url` from `json.loads(image_uris or "{}")` picking `"normal"` then `"large"`.
- `search`: step 1 `SELECT ... WHERE LOWER(name) LIKE ? ESCAPE '\' ORDER BY (LOWER(name) = ?) DESC, (LOWER(name) LIKE ?) DESC, LENGTH(name), released_at DESC LIMIT ?` with the escaped term bound (replace `\`, `%`, `_` with escaped forms); step 2 fills up to `limit` from `SELECT c.* FROM cards_fts f JOIN cards c ON c.rowid = f.rowid WHERE cards_fts MATCH ? ORDER BY rank` using `fts_query(query)`; dedupe by `oracle_id` in Python preserving order; return at most `limit`.
- `rulings`: `SELECT published_at, source, comment FROM rulings WHERE oracle_id = ? ORDER BY published_at DESC LIMIT ?`.
- `count_rulings`: `SELECT count(*) FROM rulings WHERE oracle_id = ?`.
- `printings`: `SELECT ... FROM cards WHERE oracle_id = ?` + optional `AND set_code = ?` / `AND collector_number = ?` (bound), `ORDER BY released_at DESC`, each row built into a `Card` (same row→Card helper as `exact`, also carrying `collector_number`).
- `rules_search`: CR half `SELECT c.rule_no, c.title, snippet(comp_rules_fts, 1, '', '', ' …', 24) FROM comp_rules_fts JOIN comp_rules c ON c.rowid = comp_rules_fts.rowid WHERE comp_rules_fts MATCH ? ORDER BY rank LIMIT ?`; rulings half `SELECT r.published_at, r.source, r.comment FROM rulings_fts JOIN rulings r ON r.id = rulings_fts.rowid WHERE rulings_fts MATCH ? ORDER BY rank LIMIT ?`. Empty `fts_query` → return `([], [])`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_scryfall -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add scryfall.py tests/test_scryfall.py
git commit -m "feat: async read-only Scryfall mirror client (exact, search, rulings, rules FTS)"
```

---

### Task 2: `cogs/mtg.py` — the `;rulings` command (Scryfall-style arguments)

**Files:**
- Create: `cogs/mtg.py`
- Modify: `bot.py:45` (`COGS` list: append `"cogs.mtg"`) and the `bot.py` docstring feature list
- Modify: `tests/test_commands.py` (`BotCase.asyncSetUp`: build a fixture DB with `build_fixture_db` from `tests.test_scryfall` into the temp dir, add `"SCRYFALL_DB": str(fixture)` to the env patch; after cog loading, grab `self.mtg = self.bot.get_cog("Mtg")` and `self.mtgmod = vars(sys.modules[self.mtg.__class__.__module__])` like the other cogs)
- Test: `tests/test_commands.py` (new `MtgRulings` test class, appended after the existing classes)

**Interfaces:**
- Consumes: `scryfall.Scryfall`, `Card`, `ScryfallError` from Task 1 (async methods); `common.UserError`, `clean`, `clip`.
- Produces (Task 3 consumes): `cogs/mtg.py` module with `Mtg(commands.Cog)`, `RULINGS_SHOWN = 5`, `PRINTS_LISTED = 20`, `@dataclass(frozen=True) ParsedQuery: name: str, set_code: str | None, cn: str | None, unique_prints: bool, exact: bool`, `def parse_query(text: str) -> ParsedQuery`, `def match_list(cards: list[Card]) -> str`, `def rulings_field(rulings: list[Ruling]) -> tuple[str, int]` (field value + shown count, built against the 1024 budget), and `def card_embed(card: Card, rulings: list[Ruling], total: int) -> discord.Embed`.

- [ ] **Step 1: Write the failing command tests**

New class `MtgRulings(BotCase)` in `tests/test_commands.py`, using the existing `say_one()` harness helper (no views in this design):
- `test_exact_shows_embed`: `;rulings lightning bolt` → one message, embed titled "Lightning Bolt", image set, description carries `slc · 123 · <date>` (newest printing), rulings field first line carries 2025-02-07, footer "2 more rulings not shown".
- `test_set_specifier`: `;rulings lightning bolt set:4ed` → embed description carries `4ed · 123`.
- `test_cn_specifier`: `;rulings lightning bolt set:slc cn:123` → embed is the slc printing.
- `test_unique_prints`: `;rulings lightning bolt unique:prints` → a plain text message listing both printings (`slc — 123 — date` and `4ed — 123 — date`), no embed.
- `test_ambiguous_text_list`: `;rulings elemental` (3 oracle_ids) → text message listing the 3 matches (`name — set — date`) plus a "re-run with `set:CODE`" hint, no embed.
- `test_fuzzy_text_list`: `;rulings hydra` (no exact match) → text list containing "Lightning Hydra".
- `test_rulings_field_within_budget`: fixture with 5 rulings of 400-char comments → embed's Rulings field value ≤ 1024 chars.
- `test_no_results`: `;rulings zzqq` → ⚠️ "No cards found" message.
- `test_missing_db_hint`: `self.mtg.client = Scryfall("/nonexistent/x.db")` → ⚠️ message contains "SCRYFALL_DB".

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_commands.MtgRulings -v`
Expected: FAIL (no `Mtg` cog / no command).

- [ ] **Step 3: Implement `cogs/mtg.py`**

Docstring in the style of `cogs/rules.py` (what the cog does, the `SCRYFALL_DB` env var, the Scryfall-style query syntax). `SCRYFALL_DB = os.environ.get("SCRYFALL_DB")` or default `Path.home() / "Projects/scryfall-local/data/cards.db"` resolved at cog `__init__`; store the client as `self.client = Scryfall(path)` (tests swap it directly, so the attribute name is fixed).

- `parse_query(text) -> ParsedQuery`: split on whitespace; pull `set:CODE`/`s:CODE` → `set_code`, `cn:NUM`/`number:NUM` → `cn`, `unique:prints` → `unique_prints`, `!"..."` → `exact=True` with the quoted text as the name; remaining tokens joined form `name`. Set/cn codes uppercased for matching.
- `match_list(cards) -> str`: lines `**{clean(name)}** — {set_code} {collector_number} — {released_at}`, capped at `PRINTS_LISTED`, with a trailing "…and N more" when truncated.
- `rulings_field(rulings)`: `- **{date}** ({source}): {comment}` lines newest-first, each comment clipped so the whole field value ≤ 1024 chars (start 180, shrink as needed); return `(value, shown_count)`.
- `card_embed(card, rulings, total)`: title = card name; description = mana cost, type line, clipped oracle text, and a `{set_code} · {collector_number} · {released_at}` line, whole description ≤ 4096; `set_image(url=card.image_url)` when present; one field "Rulings" from `rulings_field`; footer `f"{total - shown} more rulings not shown"` when truncated. Color `discord.Color.dark_teal()`.
- Command: `@commands.hybrid_command(name="rulings", description="Look up a card and its official rulings (Scryfall-style: set:, cn:, unique:prints, !\"exact\")")`, `@commands.guild_only()`, `@app_commands.describe(query="Card name, optionally with set:/cn:/unique:prints")`, signature `async def rulings(self, ctx, *, query: str)`.
- Flow: `q = parse_query(query)`. Resolve: `cards = await self.client.exact(q.name)` (when `q.exact`, this is the only path; when not exact and `cards` is empty, fall through to fuzzy). If `len(cards) > 1` and no `set_code` given → send `match_list(cards)` + the re-run hint. If exactly one (or one after `set_code` filter): `printings = await self.client.printings(card.oracle_id, q.set_code, q.cn)`; pick `printings[0]` (newest) or the `cn` match; `rulings = await self.client.rulings(oid, RULINGS_SHOWN)`, `total = await self.client.count_rulings(oid)`; send `card_embed`. If `q.unique_prints` → `printings = await self.client.printings(oid)` (no set/cn filter) → send `match_list(printings)`. If nothing resolved and no fuzzy hits → `UserError(f"No cards found for **{clean(q.name)}**.")`.
- Wrap `ScryfallError` into `UserError(str(e))` at every client call.
- `setup(bot)`: `await bot.add_cog(Mtg(bot))` unconditionally. Add `"cogs.mtg"` to `bot.py` `COGS` and one line to its docstring.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_commands.MtgRulings -v`, then the full suite.
Expected: all PASS (98 existing + new).

- [ ] **Step 5: Commit**

```bash
git add cogs/mtg.py bot.py tests/test_commands.py
git commit -m "feat: ;rulings command — Scryfall-style card lookup with rulings and version specifiers"
```

---

### Task 3: the `;judge` command

**Files:**
- Modify: `cogs/mtg.py`
- Test: `tests/test_commands.py` (new `MtgJudge` test class)

**Interfaces:**
- Consumes: `Scryfall.rules_search` from Task 1; `fts_query` for keyword extraction.
- Produces: `def extract_keywords(text: str) -> list[str]` in `cogs/mtg.py` (lowercase, keep alphanumeric tokens length ≥ 2, drop a small English stopword set: the, a, an, is, are, was, were, can, could, do, does, did, not, no, if, then, that, this, with, what, when, how, why, and, or, you, your, it, its, on, in, of, to, for), and `@commands.hybrid_command(name="judge")`.

- [ ] **Step 1: Write the failing command tests**

New class `MtgJudge(BotCase)`:
- `test_judge_question_returns_cr_hit`: `;judge what is damage in combat` → embed contains "704.5d" and a quoted snippet; no view.
- `test_judge_returns_ruling_hit`: `;judge energy counters` → embed shows the dated wotc ruling.
- `test_no_keywords`: `;judge ???` → ⚠️ "name a rule topic" style message, no crash.
- `test_syntax_safe`: `;judge "damage" OR* -bolt` → embed or ⚠️, no exception in `self.errors`.
- `test_empty_results`: `;judge zzzqqq` → ⚠️ nothing-found message.
- `test_judge_field_within_budget`: fixture rulings with long comments → embed field values ≤ 1024.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_commands.MtgJudge -v`
Expected: FAIL (no `judge` command).

- [ ] **Step 3: Implement the command**

`@commands.hybrid_command(name="judge", description="Search the Comprehensive Rules and official rulings")`, `@commands.guild_only()`, `@app_commands.describe(question="What do you want to know?")`, signature `async def judge(self, ctx, *, question: str)`.

Flow: `extract_keywords(question)` → empty → `UserError("Name a rule topic, e.g. `;judge damage in combat`.")`. `hits, ruling_hits = await self.client.rules_search(" ".join(keywords), limit=3)` → both empty → `UserError(f"Nothing found for **{clean(question)}**.")`. Embed: title "Rules search", description = CR hits as `**{rule_no}** {title}\n{snippet}` lines (clip each ~300, description ≤ 4096), then a "Rulings" field built against the 1024 budget with `- **{date}** ({source}): {comment}` lines. Color `discord.Color.dark_blue()`. Wrap `ScryfallError` as in Task 2.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_commands.MtgJudge -v`, then the full suite.
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add cogs/mtg.py tests/test_commands.py
git commit -m "feat: ;judge command — keyword search over CR and official rulings"
```

---

### Task 4: `!rewind` — restart the current track

**Files:**
- Modify: `cogs/music.py` (refactor `play_next`, add `GuildPlayer.rewind`, `_rewind` flag, `_advance` branch, `rewind` command)
- Test: `tests/test_commands.py` (extend the `Music` class)

**Interfaces:**
- Consumes: nothing from Tasks 1-3 (independent feature).
- Produces: `GuildPlayer.rewind() -> Track | None`, `GuildPlayer.play_track(track: Track, *, announce: bool = True) -> None`, `GuildPlayer._rewind: Track | None`, and the `rewind` hybrid command.

**Spec:** `docs/superpowers/specs/2026-12-23-rewind-design.md`

- [ ] **Step 1: Write the failing tests** (extend `Music(BotCase)` in `tests/test_commands.py`):
  - `test_rewind_with_nothing_playing`: `!rewind` → "⚠️ I'm not playing anything."
  - `test_rewind_sets_flag_and_keeps_queue`: build a `GuildPlayer`, set `player.current = Track(song, "Alice")`, `player.queue.append(Track(song1, "Alice"))`, stub `player.vc` with a fake exposing `stop()`; `!rewind` → "⏪ Rewound {line}", `player._rewind is player.current`, queue still has 1 track.
  - `test_advance_replays_rewind_track`: unit-style — set `player._rewind = trackA`, `player.queue = [trackB]`, stub `play_track`/`play_next` with AsyncMocks; `await player._advance(player._gen)` → `play_track` called with trackA, `play_next` not called, queue intact.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_commands.Music -v`
Expected: FAIL (no `rewind` command / no `_rewind`).

- [ ] **Step 3: Implement in `cogs/music.py`**

- Refactor `play_next`: extract the play logic (build `FFmpegPCMAudio`, bump `_gen`, set `current`/`started_at`/`idle_since`, `vc.play`, announce) into `async def play_track(self, track, *, announce=True) -> None`. `play_next` keeps the vc/empty-queue guards, pops, then `await self.play_track(track, announce=announce)`.
- Add `self._rewind: Track | None = None` in `GuildPlayer.__init__`.
- `def rewind(self) -> Track | None`: `track = self.current`; if None return None; `self._rewind = track`; `vc = self.vc`; if vc: `vc.stop()`; return track.
- In `_advance`, before the warning/`play_next` logic: `rewind_track = self._rewind; self._rewind = None`; if `rewind_track is not None`: `await self.play_track(rewind_track, announce=False); return`.
- Command: `@commands.hybrid_command(name="rewind", description="Restart the current track")`, `@commands.guild_only()`, `async def rewind(self, ctx)`: `player = self._control_player(ctx)`; `track = player.rewind()`; if None `raise UserError("Nothing is playing.")`; `await ctx.send(f"⏪ Rewound {track.line}")`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_commands.Music -v`, then the full suite.
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add cogs/music.py tests/test_commands.py
git commit -m "feat: !rewind restarts the current track without touching the queue"
```

---

### Task 5: docs and final verification

**Files:**
- Modify: `README.md` (feature list, commands table, env table)
- Modify: `.env.example` (add `SCRYFALL_DB=` with a comment)

**Interfaces:** none (docs only).

- [ ] **Step 1: Update `README.md`**

Add MTG to the feature list; a `;rulings` / `;judge` commands section mirroring the music table's format; `SCRYFALL_DB` row in the settings table (optional, default `~/Projects/scryfall-local/data/cards.db`); note the DB is read-only and refreshed weekly by cron (Monday early ET, rulings/rules tables briefly missing during the swap). Add `!rewind` to the music commands table.

- [ ] **Step 2: Update `.env.example`**

Add `SCRYFALL_DB=` with a one-line comment (default path, only needed when the mirror lives elsewhere).

- [ ] **Step 3: Run the full suite**

Run: `.venv/bin/python -m unittest discover -s tests -q`
Expected: all PASS, no errors.

- [ ] **Step 4: Smoke-test against the real DB**

Run: `.venv/bin/python -c "import asyncio; from scryfall import Scryfall; s = Scryfall('/home/nooj/Projects/scryfall-local/data/cards.db'); c = asyncio.run(s.exact('Lightning Bolt'))[0]; print(c); print(asyncio.run(s.rulings(c.oracle_id, 3)))"`
Expected: a Card and ruling rows print, proving the client works against the live mirror, not just fixtures. Also check `;judge`-shaped input against the real DB once: `asyncio.run(s.rules_search('damage', 3))`.

- [ ] **Step 5: Commit**

```bash
git add README.md .env.example
git commit -m "docs: MTG rulings/judge commands"
```
