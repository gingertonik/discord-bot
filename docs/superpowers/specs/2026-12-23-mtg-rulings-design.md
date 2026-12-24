# MTG rulings and rules commands — design (2026-12-23)

## Intent

Add two Magic commands to the existing Discord bot, in the style of a Scryfall bot:

- `;rulings <name>` — look up a card and show its dated official rulings. Non-exact names become a search with a dropdown of the top 10 matches; the chosen card is then displayed.
- `;rules <question>` — keyword-search the Comprehensive Rules and official rulings, return the top blocks with citations. No LLM.

Approved in conversation 2026-12-23: FTS version first; Strata LLM synthesis deferred to a later env-gated flag.

## Data source

Local Scryfall mirror, read-only: `~/Projects/scryfall-local/data/cards.db` (SQLite + FTS5).
Path overridable via `SCRYFALL_DB` env var, default as above. If the DB is missing, commands reply with a one-line hint pointing at `~/Projects/scryfall-local`; no API fallback (avoids Scryfall's 60s burst rate limit).

Schema facts (verified 2026-12-23):

- `cards`: 552,231 printings. `name` has indexes (`idx_name`, `idx_name_lower`). `oracle_id` groups printings of the same card. `released_at`, `image_uris` (JSON), `mana_cost`, `type_line`, `oracle_text` available. `set_code` is the column name (`set` is reserved).
- `cards_fts`: FTS5 over `oracle_text` and `type_line` only — **not name**. Name search must use `LIKE` on `cards.name`; FTS covers oracle-text/type-line keyword search.
- `rulings`: 80,941 rows, keyed by `oracle_id`, columns `source`, `published_at`, `comment`. `rulings_fts` indexes `comment` only; join back for source/date.
- `comp_rules`: 1,338 rows, `rule_no` TEXT PK (e.g. "101"), `title`, `body`. `comp_rules_fts` indexes `title` and `body`; join on rowid to get `rule_no`.

## `;rulings <name>` flow

1. Exact match: case-insensitive `name = ?` on `cards`. All printings of one name share an `oracle_id`, so rulings are identical across printings; pick the newest printing (`MAX(released_at)`) for the image.
2. No exact match: search — `name LIKE '%term%'` plus FTS match on `cards_fts` (oracle text/type line), top 10 distinct cards by relevance, into a dropdown (Discord hard cap: 10 options). User picks, then display. Reuse the music cog's select-menu pattern.
3. Display: one embed — card image, name, mana cost, type line, oracle text, then rulings newest-first, capped at 5 with a "N more rulings not shown" count when truncated.

## `;rules <question>` flow

1. Extract keywords: lowercase, strip punctuation and common stopwords, keep MTG-relevant tokens.
2. FTS5 query with BM25 ranking over `comp_rules_fts` (title, body) and `rulings_fts` (comment), top ~3 blocks each.
3. Display: quoted rule blocks with `rule_no` and title for CR hits; dated rulings with source for ruling hits. Nothing moves beyond retrieval: no synthesis, no reasoning.

## Structure

- `cogs/mtg.py` — commands, dropdown, embeds. Same cog pattern as `cogs/rules.py`.
- `scryfall.py` — thin read-only SQLite client (stdlib `sqlite3`, `file:...?mode=ro` URI), mirroring `navidrome.py`'s shape.
- Commands work with `!`, `;`, and slash, consistent with the rest of the bot.
- Tests: extend `tests/test_commands.py` harness (fake Discord, real cogs); new `tests/test_scryfall.py` for the client against a small fixture DB.

## Non-goals

- LLM synthesis (later, env-gated `MTG_LLM_URL`, off by default).
- Decklist analysis, prices, format-legality filtering, card comparison.
- Writing to the Scryfall DB (read-only access only).
