# MTG Rulings and Rules Commands — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `;rulings <name>` (card lookup with official rulings, search-and-pick when the name is not exact) and `;rules <question>` (keyword search over the Comprehensive Rules and rulings) to the Discord bot, backed by the local Scryfall mirror.

**Architecture:** A thin read-only SQLite client (`scryfall.py`) over `~/Projects/scryfall-local/data/cards.db`, and a cog (`cogs/mtg.py`) following the existing hybrid-command and search-dropdown patterns from `cogs/music.py`. No LLM; retrieval only.

**Tech Stack:** Python 3.10+ (venv runs 3.14), discord.py 2.7.1, stdlib `sqlite3`, FTS5. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-23-mtg-rulings-design.md`

## Global Constraints

- Read-only DB access: open with `sqlite3.connect(f"file:{path}?mode=ro", uri=True)`, one connection per query (the Monday refresh cron swaps the DB file atomically, so never hold a handle open).
- All user text goes into SQL as bound parameters; into FTS5 `MATCH` only through the `fts_query` builder (each token quoted as a phrase, joined with `OR`).
- Dropdowns hold at most 10 options (Discord rejects the message beyond that). Embed field values ≤ 1024 chars.
- Test data uses the ASCII apostrophe (U+0027), not the typographic one.
- Test command: `cd ~/Projects/discord-bot && .venv/bin/python -m unittest discover -s tests -q` (suite is unittest, pytest is not installed).
- Cog loads unconditionally (unlike music, which gates on env vars); a missing DB is a per-command `UserError` with a setup hint.

## Review Focus

Failure modes the spec implies that no single command test would catch on its own; each is pinned to a task below.

1. **DB missing or `SCRYFALL_DB` wrong** → commands must answer with the one-line hint, not crash. Pinned: Task 1 (client raises `ScryfallError`), Task 2 (cog turns it into `UserError`).
2. **FTS5 syntax in user input** (`"`, `*`, `-`, `OR`) in `;rules` or a search term → the query builder must not crash or change semantics. Pinned: Task 1.
3. **More than 10 search results** → dropdown caps at 10. Pinned: Task 2.
4. **More than 5 rulings on a card** → embed shows the newest 5 plus a count of the rest. Pinned: Task 2.
5. **Several printings of one name** → one dropdown entry per `oracle_id` (not per printing); the embed uses the newest printing's image. Pinned: Task 1 (dedupe in `search`), Task 2 (view built from deduped list).

---

### Task 1: `scryfall.py` client

**Files:**
- Create: `scryfall.py`
- Test: `tests/test_scryfall.py`

**Interfaces:**
- Produces (Task 2 and 3 consume these):
  - `class ScryfallError(Exception)`
  - `@dataclass(frozen=True) Card: oracle_id: str, name: str, mana_cost: str | None, type_line: str | None, oracle_text: str | None, image_url: str | None, set_code: str | None, released_at: str | None`
  - `@dataclass(frozen=True) Ruling: published_at: str | None, source: str | None, comment: str`
  - `@dataclass(frozen=True) RuleHit: rule_no: str, title: str | None, snippet: str`
  - `class Scryfall: def __init__(self, db_path: str | Path)`; methods `exact(name: str) -> Card | None`, `search(query: str, limit: int = 10) -> list[Card]`, `rulings(oracle_id: str, limit: int = 5) -> list[Ruling]`, `rules_search(query: str, limit: int = 3) -> tuple[list[RuleHit], list[Ruling]]`
  - `def fts_query(text: str) -> str` — tokenizes, drops empties, quotes each token as a phrase, joins with `OR`; returns `""` when no tokens survive.

- [ ] **Step 1: Write the failing tests** in `tests/test_scryfall.py`.

Fixture builder `build_fixture_db(path) -> Path` creates the real schema (copy DDL from `~/Projects/scryfall-local/data/cards.db`: `cards` with `idx_name_lower`, `cards_fts` external-content FTS5 over `oracle_text, type_line` with the insert trigger, `rulings`, `rulings_fts` over `comment`, `comp_rules`, `comp_rules_fts` over `title, body`) and inserts:
- Two printings of "Lightning Bolt" (same `oracle_id`, different `set_code`/`released_at`, one with `image_uris` JSON `{"normal": "https://img/bolt.png"}`), one printing of "Lightning Hydra" (different oracle_id, oracle text mentioning "bolt"), plus "Mizzix's Mastery" (ASCII apostrophe in name).
- Rulings: 7 for Bolt's oracle_id (dates 2011-01-01 … 2025-02-07, sources "wotc"), 1 for Hydra.
- comp_rules rows: `("100", "General", "A player may ...")`, `("704.5d", "Damage", "... damage ...")`.

Tests (each asserts via `unittest`):
- `test_exact_finds_card`: `exact("lightning bolt")` returns the newest printing (higher `released_at`), `image_url == "https://img/bolt.png"`.
- `test_exact_case_and_apostrophe`: `exact("MIZZIX'S MASTERY")` finds it (ASCII apostrophe).
- `test_exact_miss`: `exact("black lotus")` is `None`.
- `test_search_dedupes_printings`: `search("bolt", limit=10)` returns one Bolt entry (not two) and Hydra; Bolt first (name LIKE beats FTS rank).
- `test_search_caps_at_limit`: fixture with 12 name-matching cards, `search("card", limit=10)` returns 10.
- `test_rulings_newest_first_and_capped`: `rulings(bolt_oracle_id, limit=5)` returns 5, first is 2025-02-07.
- `test_rules_search_both_tables`: `rules_search("damage", limit=3)` returns the 704.5d RuleHit with `rule_no == "704.5d"`; `rules_search("energy counters", limit=3)` returns a ruling hit.
- `test_fts_query_syntax_safe`: `fts_query('bolt "x" -y OR*')` produces quoted phrases only; querying with it does not raise.
- `test_missing_db_raises`: `Scryfall("/nonexistent/x.db").exact("x")` raises `ScryfallError` mentioning the path.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_scryfall -v`
Expected: ERROR/FAIL, `ModuleNotFoundError: scryfall` (or fixture errors).

- [ ] **Step 3: Implement `scryfall.py`**

Module docstring in the style of `navidrome.py` (what it is, the env var, read-only). `Scryfall.__init__` stores the path; each method opens a fresh read-only connection via a small `_connect()` helper that raises `ScryfallError(f"Can't open the card database at {path}. Point SCRYFALL_DB at ~/Projects/scryfall-local/data/cards.db.")` on `sqlite3.OperationalError`.

- `exact`: `SELECT ... FROM cards WHERE LOWER(name) = LOWER(?) ORDER BY released_at DESC LIMIT 1`, parameterized; build `Card` from the row, `image_url` from `json.loads(image_uris or "{}")` picking `"normal"` then `"large"`.
- `search`: step 1 `SELECT ... WHERE LOWER(name) LIKE '%'||LOWER(?)||'%' ORDER BY released_at DESC` (bind the term, escape `%`/`_` in the term by replacing with escaped forms); step 2 fills up to `limit` from `SELECT c.* FROM cards_fts f JOIN cards c ON c.rowid = f.rowid WHERE cards_fts MATCH ? ORDER BY rank` using `fts_query(query)`; dedupe by `oracle_id` in Python preserving order; return at most `limit`.
- `rulings`: `SELECT published_at, source, comment FROM rulings WHERE oracle_id = ? ORDER BY published_at DESC LIMIT ?`.
- `rules_search`: CR half `SELECT c.rule_no, c.title, snippet(comp_rules_fts, 1, '', '', ' …', 24) FROM comp_rules_fts JOIN comp_rules c ON c.rowid = comp_rules_fts.rowid WHERE comp_rules_fts MATCH ? ORDER BY rank LIMIT ?`; rulings half `SELECT r.published_at, r.source, r.comment FROM rulings_fts JOIN rulings r ON r.id = rulings_fts.rowid WHERE rulings_fts MATCH ? ORDER BY rank LIMIT ?`. Empty `fts_query` → return `([], [])`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_scryfall -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add scryfall.py tests/test_scryfall.py
git commit -m "feat: read-only Scryfall mirror client (exact, search, rulings, rules FTS)"
```

---

### Task 2: `cogs/mtg.py` — the `;rulings` command

**Files:**
- Create: `cogs/mtg.py`
- Modify: `bot.py:45` (`COGS` list: append `"cogs.mtg"`) and the `bot.py` docstring feature list
- Modify: `tests/test_commands.py` (`BotCase.asyncSetUp`: build a fixture DB with `build_fixture_db` from `tests.test_scryfall` into the temp dir, add `"SCRYFALL_DB": str(fixture)` to the env patch; after cog loading, grab `self.mtg = self.bot.get_cog("Mtg")` and `self.mtgmod = vars(sys.modules[self.mtg.__class__.__module__])` like the other cogs)
- Test: `tests/test_commands.py` (new `MtgRulings` test class, appended after the existing classes)

**Interfaces:**
- Consumes: `scryfall.Scryfall`, `Card`, `ScryfallError` from Task 1; `common.UserError`, `clean`, `clip`; the `SearchView` pattern from `cogs/music.py:184-235` (select ≤ 10 options, requester-only `interaction_check`, 90s timeout, disable on timeout).
- Produces (Task 3 consumes): `cogs/mtg.py` module with `Mtg(commands.Cog)`, `RULINGS_SHOWN = 5`, `SEARCH_RESULTS = 10`, `CardSearchView(discord.ui.View)`, and `card_embed(card: Card, rulings: list[Ruling], total: int) -> discord.Embed`.

- [ ] **Step 1: Write the failing command tests**

New class `MtgRulings(BotCase)` in `tests/test_commands.py`, using the existing `say_one()`/`tap()`/`pick()` harness helpers:
- `test_exact_shows_embed`: `;rulings lightning bolt` sends one message with an embed titled with the card name, image set, and a rulings field whose first line carries 2025-02-07; footer counts the 2 unseen rulings ("2 more").
- `test_search_dropdown_then_pick`: `;rulings hydra` (no exact match) sends a view with a select of ≤ 10 options; `pick()` the Hydra option → followup embed for Lightning Hydra.
- `test_dropdown_caps_at_ten`: build a second fixture DB (same `build_fixture_db` helper, extended with 12 cards whose names contain "card"), swap the cog's client (`self.mtg.client = Scryfall(str(second_db))` — the cog stores its client as `self.client`, read from env at `__init__`, so env patches after load do nothing) → select has exactly 10 options.
- `test_no_results`: `;rulings zzqq` → `UserError`-style ⚠️ message, no view.
- `test_missing_db_hint`: `self.mtg.client = Scryfall("/nonexistent/x.db")` → ⚠️ message contains "SCRYFALL_DB".
- `test_other_user_cannot_pick`: BOB taps ALICE's dropdown → ephemeral refusal, nothing traded.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_commands.MtgRulings -v`
Expected: FAIL (no `Mtg` cog / no command).

- [ ] **Step 3: Implement `cogs/mtg.py`**

Docstring in the style of `cogs/rules.py` (what the cog does, the `SCRYFALL_DB` env var). `SCRYFALL_DB = os.environ.get("SCRYFALL_DB")` or default `Path.home() / "Projects/scryfall-local/data/cards.db"` resolved at cog `__init__`; store the client as `self.client = Scryfall(path)` (tests swap it directly, so the attribute name is fixed).

- `@commands.hybrid_command(name="rulings", description="Look up a card and show its official rulings")`, `@commands.guild_only()`, `@app_commands.describe(name="Card name")`, signature `async def rulings(self, ctx, *, name: str)`.
- Flow: `client.exact(name)` → if found, `rulings = client.rulings(card.oracle_id, RULINGS_SHOWN)`, `total = len(all rulings for the count)` — add a `count_rulings(oracle_id) -> int` method to the client in this task if the count needs it (then note it in Task 1's interface as an amendment) — send `card_embed`. Else `search(name, SEARCH_RESULTS)`; empty → `UserError(f"No cards found for **{clean(name)}**.")`; else post `CardSearchView` (copy the `SearchView` shape: select options `label=clip(card.name, 100)`, `description=clip(card.type_line or "", 100)`, `value=str(i)`), on pick defer and send `card_embed`.
- `card_embed`: title = card name, description = mana cost + type line + clipped oracle text (~600 chars via `clip`), `set_image(url=card.image_url)` when present, one field "Rulings" with newest-first lines `- **{date}** ({source}): {clip(comment, 180)}`, footer `f"{total - RULINGS_SHOWN} more rulings not shown"` when truncated. Color `discord.Color.dark_teal()`.
- Wrap `ScryfallError` into `UserError(str(e))` at every client call.
- `setup(bot)`: `await bot.add_cog(Mtg(bot))` unconditionally. Add `"cogs.mtg"` to `bot.py` `COGS` and one line to its docstring.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_commands.MtgRulings -v`, then the full suite.
Expected: all PASS (98 existing + new).

- [ ] **Step 5: Commit**

```bash
git add cogs/mtg.py bot.py tests/test_commands.py
git commit -m "feat: ;rulings command — card lookup with official rulings and search picker"
```

---

### Task 3: the `;rules` command

**Files:**
- Modify: `cogs/mtg.py`
- Test: `tests/test_commands.py` (new `MtgRules` test class)

**Interfaces:**
- Consumes: `Scryfall.rules_search` from Task 1; `fts_query` for keyword extraction.
- Produces: `def extract_keywords(text: str) -> list[str]` in `cogs/mtg.py` (lowercase, keep alphanumeric tokens length ≥ 2, drop a small English stopword set: the, a, an, is, are, was, were, can, could, do, does, did, not, no, if, then, that, this, with, what, when, how, why, and, or, you, your, it, its, on, in, of, to, for), and `@commands.hybrid_command(name="rules")`.

- [ ] **Step 1: Write the failing command tests**

New class `MtgRules(BotCase)`:
- `test_rules_question_returns_cr_hit`: `;rules what is damage in combat` → embed contains "704.5d" and a quoted snippet; no view.
- `test_rules_returns_ruling_hit`: `;rules energy counters` → embed shows the dated wotc ruling.
- `test_no_keywords`: `;rules ???` → ⚠️ "name a rule topic" style message, no crash.
- `test_syntax_safe`: `;rules "damage" OR* -bolt` → embed or ⚠️, no exception in `self.errors`.
- `test_empty_results`: `;rules zzzqqq` → ⚠️ nothing-found message.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_commands.MtgRules -v`
Expected: FAIL (no `rules` command).

- [ ] **Step 3: Implement the command**

`@commands.hybrid_command(name="rules", description="Search the Comprehensive Rules and official rulings")`, `@commands.guild_only()`, `@app_commands.describe(question="What do you want to know?")`, signature `async def rules(self, ctx, *, question: str)`.

Flow: `extract_keywords(question)` → empty → `UserError("Name a rule topic, e.g. `;rules damage in combat`.")`. `hits, ruling_hits = client.rules_search(" ".join(keywords), limit=3)` → both empty → `UserError(f"Nothing found for **{clean(question)}**.")`. Embed: title "Rules search", description = CR hits as `**{rule_no}** {title}\n{snippet}` lines (clip each ~300), then a "Rulings" field with `- **{date}** ({source}): {clip(comment, 200)}` lines. Color `discord.Color.dark_blue()`. Wrap `ScryfallError` as in Task 2.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_commands.MtgRules -v`, then the full suite.
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add cogs/mtg.py tests/test_commands.py
git commit -m "feat: ;rules command — keyword search over CR and official rulings"
```

---

### Task 4: docs and final verification

**Files:**
- Modify: `README.md` (feature list, commands table, env table)
- Modify: `.env.example` (add `SCRYFALL_DB=` with a comment)

**Interfaces:** none (docs only).

- [ ] **Step 1: Update `README.md`**

Add MTG to the feature list; a `;rulings` / `;rules` commands section mirroring the music table's format; `SCRYFALL_DB` row in the settings table (optional, default `~/Projects/scryfall-local/data/cards.db`); note the DB is read-only and refreshed weekly by cron.

- [ ] **Step 2: Update `.env.example`**

Add `SCRYFALL_DB=` with a one-line comment (default path, only needed when the mirror lives elsewhere).

- [ ] **Step 3: Run the full suite**

Run: `.venv/bin/python -m unittest discover -s tests -q`
Expected: all PASS, no errors.

- [ ] **Step 4: Smoke-test against the real DB**

Run: `.venv/bin/python -c "from scryfall import Scryfall; s = Scryfall('~/Projects/scryfall-local/data/cards.db'.replace('~', '/home/nooj')); print(s.exact('Lightning Bolt')); print(s.rulings('0b3bMfqZRJyrgVTlN6Uwr5', 3))"` — use a real oracle_id from the DB if the guess misses (query `SELECT oracle_id FROM cards WHERE name='Lightning Bolt' LIMIT 1`).
Expected: a Card and ruling rows print, proving the client works against the live mirror, not just fixtures.

- [ ] **Step 5: Commit**

```bash
git add README.md .env.example
git commit -m "docs: MTG rulings/rules commands"
```
