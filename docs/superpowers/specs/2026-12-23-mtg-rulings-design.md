# MTG rulings and rules commands — design (2026-12-23, rev 2)

## Intent

Add two Magic commands to the existing Discord bot, in the style of a Scryfall bot:

- `;rulings <name>` — look up a card and show its dated official rulings. Non-exact names become a search with a dropdown of the top 10 matches; the chosen card is then displayed.
- `;judge <question>` — keyword-search the Comprehensive Rules and official rulings, return the top blocks with citations. No LLM.

**Name note:** the rules-search command cannot be called `rules` — `cogs/rules.py` already registers a hybrid command named `rules`, and a duplicate fails cog load (`ExtensionFailed` → `sys.exit` in bot.py). Candidate names: `;judge` (recommended, thematic and short), `;cr`, `;mtgjudge`. Pending Dillon's pick; docs use `;judge`.

Approved in conversation 2026-12-23: FTS version first; Strata LLM synthesis deferred to a later env-gated flag.

## Data source

Local Scryfall mirror, read-only: `~/Projects/scryfall-local/data/cards.db` (SQLite + FTS5).
Path overridable via `SCRYFALL_DB` env var, default as above. If the DB is missing, commands reply with a one-line hint pointing at `~/Projects/scryfall-local`; no API fallback (avoids Scryfall's 60s burst rate limit).

Schema facts (verified 2026-12-23):

- `cards`: 552,231 printings. `name` has indexes (`idx_name`, `idx_name_lower`). `oracle_id` groups printings of the same card. `released_at`, `image_uris` (JSON, `normal` key verified present), `mana_cost`, `type_line`, `oracle_text` available. `set_code` is the column name (`set` is reserved).
- `cards_fts`: FTS5 over `oracle_text` and `type_line` only — **not name**. Name search must use `LIKE` on `cards.name`; FTS covers oracle-text/type-line keyword search.
- `rulings`: 80,941 rows, keyed by `oracle_id`, columns `source`, `published_at`, `comment`. `rulings_fts` indexes `comment` only; join back for source/date.
- `comp_rules`: 1,338 rows, `rule_no` TEXT PK (e.g. "101"), `title`, `body`. `comp_rules_fts` indexes `title` and `body`; join on rowid to get `rule_no`.

Verified quirks:

- **Names are not unique.** "Elemental" has 31 distinct `oracle_id`s (token/type cards). Exact match must therefore return one card per distinct `oracle_id` and route to the dropdown when more than one comes back.
- **Monday refresh window.** The weekly cron swaps in a fresh DB containing only cards/cards_fts, wiping `rulings` and `comp_rules` until the importer rebuilds them (~06:00–06:30 ET Monday). "No such table" is a runtime error, not a connect error; commands must answer it gracefully. (Atomic-swap behavior is from the mtg-deck-analysis skill, not verified this session.)
- **LIKE scan cost.** `LOWER(name) LIKE '%bolt%'` scans all 552k rows; measured 0.33s for 680 matches. Run queries off the event loop (aiosqlite, the project's existing convention in pokestore.py) so the gateway heartbeat is not stalled.

## `;rulings <query>` flow (Scryfall-style arguments)

The query is parsed Scryfall-style: whitespace-split, with `set:CODE` (alias `s:`), `cn:NUM` (alias `number:`), `unique:prints`, and `!"exact name"` pulled out as specifiers; the remaining tokens are the card name.

1. **Resolve the name.** Exact (case-insensitive `name = ?`, or `!"..."` forces exact): one card per distinct `oracle_id`, newest printing per oracle_id. More than one `oracle_id` (e.g. "Elemental", 31 in the mirror) → a text list of the top 10 matches (`name — set — date`) plus "re-run with `set:CODE` to pick"; no dropdown. No exact match → fuzzy `search`, same text-list shape.
2. **Apply the version specifier.** `set:CODE` filters printings to that set; `cn:NUM` narrows to a collector number within the set. Default printing is the newest (`released_at DESC`), matching Scryfall's `prefer:newest`.
3. **Display.** One embed: card image, name, mana cost, type line, oracle text (description ≤ 4096), set code · collector number · release date line, then rulings newest-first, capped at 5, each comment clipped, **field value built against the 1024-character budget** with a "N more rulings not shown" footer when truncated.
4. **`unique:prints`** → a text list of every printing of that `oracle_id` (`set — cn — date`), capped ~20, no embed image per line. This is the "show me all versions" path; it replaces buttons and dropdowns for version browsing.

## `;judge <question>` flow

1. Extract keywords: lowercase, keep alphanumeric tokens ≥ 2 chars, drop common stopwords.
2. FTS5 query with BM25 ranking over `comp_rules_fts` (title, body) and `rulings_fts` (comment), top ~3 blocks each. Runtime "no such table" (Monday window) answered with a hint.
3. Display: quoted rule blocks with `rule_no` and title for CR hits; dated rulings with source for ruling hits. Field values built against the 1024 budget. Nothing moves beyond retrieval: no synthesis, no reasoning.

## Structure

- `cogs/mtg.py` — commands, embeds, and plain-text match lists (no dropdowns or buttons; version selection is via `set:`/`cn:` arguments). Same cog pattern as `cogs/rules.py`.
- `scryfall.py` — async read-only client on `aiosqlite` (already in requirements.txt, used by pokestore.py), one connection per query.
- Commands work with `!`, `;`, and slash, consistent with the rest of the bot.
- Tests: extend `tests/test_commands.py` harness (fake Discord, real cogs); new `tests/test_scryfall.py` for the client against a small fixture DB.

## Non-goals

- LLM synthesis (later, env-gated `MTG_LLM_URL`, off by default).
- Decklist analysis, prices, format-legality filtering, card comparison.
- Writing to the Scryfall DB (read-only access only).
