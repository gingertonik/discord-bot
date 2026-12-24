"""
MTG cog: Scryfall-style card lookup with official rulings, and a Comprehensive Rules search.

    ;rulings <name>            card embed + its dated official rulings
    ;rulings <name> set:CODE   a specific printing
    ;rulings <name> cn:NUM     a specific collector number
    ;rulings <name> unique:prints   list every printing
    ;rulings !"exact name"     force an exact-name match
    ;judge <question>          keyword search over the Comprehensive Rules and rulings

Backed by the local Scryfall mirror (see scryfall.py). Set SCRYFALL_DB if the mirror is not at
~/Projects/scryfall-local/data/cards.db.
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from common import UserError, clean, clip
from scryfall import Scryfall, ScryfallError

RULINGS_SHOWN = 5
PRINTS_LISTED = 20
SEARCH_LIMIT = 10

STOPWORDS = frozenset(
    "the a an is are was were can could do does did not no if then that this with what when how why "
    "and or you your it its on in of to for".split()
)


def extract_keywords(text: str) -> list[str]:
    """Lowercase alphanumeric tokens of two or more characters, minus common stopwords."""
    return [t for t in re.findall(r"[A-Za-z0-9]+", text.lower()) if len(t) >= 2 and t not in STOPWORDS]


@dataclass(frozen=True)
class ParsedQuery:
    name: str
    set_code: str | None
    cn: str | None
    unique_prints: bool
    exact: bool


def parse_query(text: str) -> ParsedQuery:
    """Pull Scryfall-style specifiers out of the query; the rest is the card name."""
    exact = False
    name = None
    m = re.search(r'!"([^"]+)"', text)
    if m:
        exact = True
        name = m.group(1)
        text = text[: m.start()] + text[m.end():]
    set_code = None
    cn = None
    unique_prints = False
    name_tokens = []
    for tok in text.split():
        low = tok.lower()
        if low.startswith("set:") or low.startswith("s:"):
            set_code = tok.split(":", 1)[1].lower()  # the mirror stores set codes lowercase
        elif low.startswith("cn:") or low.startswith("number:"):
            cn = tok.split(":", 1)[1]
        elif low == "unique:prints":
            unique_prints = True
        else:
            name_tokens.append(tok)
    if name is None:
        name = " ".join(name_tokens)
    return ParsedQuery(name=name, set_code=set_code, cn=cn, unique_prints=unique_prints, exact=exact)


def match_list(cards) -> str:
    lines = [
        f"**{clean(c.name)}** — {c.set_code} {c.collector_number} — {c.released_at}"
        for c in cards[:PRINTS_LISTED]
    ]
    text = "\n".join(lines)
    if len(cards) > PRINTS_LISTED:
        text += f"\n…and {len(cards) - PRINTS_LISTED} more"
    return text


def rulings_field(rulings) -> tuple[str, int]:
    """Build the Rulings field value newest-first. Shrink the per-comment clip until all of them fit
    within Discord's 1024-character field limit; if none fit even at the narrowest clip, return the
    most that fit. Returns (value, shown_count)."""
    rulings = list(rulings)[:RULINGS_SHOWN]
    best = ("", 0)
    for width in (180, 150, 120, 90, 60, 40):
        lines = []
        total = 0
        for r in rulings:
            line = f"- **{r.published_at}** ({r.source}): {clip(r.comment, width)}"
            added = len(line) + (1 if lines else 0)
            if total + added > 1024:
                break
            lines.append(line)
            total += added
        if len(lines) == len(rulings):
            return "\n".join(lines), len(lines)  # every ruling fits
        if len(lines) > best[1]:
            best = ("\n".join(lines), len(lines))
    return best


def card_embed(card, rulings, total: int) -> discord.Embed:
    parts = []
    if card.mana_cost:
        parts.append(card.mana_cost)
    if card.type_line:
        parts.append(card.type_line)
    if card.oracle_text:
        parts.append(clip(card.oracle_text, 600))
    parts.append(f"{card.set_code} · {card.collector_number} · {card.released_at}")
    embed = discord.Embed(title=card.name, description=clip("\n".join(parts), 4096), color=discord.Color.dark_teal())
    if card.image_url:
        embed.set_image(url=card.image_url)
    value, shown = rulings_field(rulings)
    if value:
        embed.add_field(name="Rulings", value=value)
    if total > shown:
        embed.set_footer(text=f"{total - shown} more rulings not shown")
    return embed


class Mtg(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        path = os.environ.get("SCRYFALL_DB") or str(Path.home() / "Projects/scryfall-local/data/cards.db")
        self.client = Scryfall(path)

    @commands.hybrid_command(name="rulings", description="Look up a card and its official rulings")
    @commands.guild_only()
    @app_commands.describe(query="Card name, optionally with set:/cn:/unique:prints/!\"exact\"")
    async def rulings(self, ctx: commands.Context, *, query: str):
        """Look up a card and show its official rulings; specify a printing with set:/cn:."""
        q = parse_query(query)
        try:
            async with ctx.typing():
                cards = await self.client.exact(q.name)
                if q.unique_prints and cards:
                    printings = await self.client.printings(cards[0].oracle_id)
                    return await ctx.send(match_list(printings))
                if not cards and not q.exact:
                    cards = await self.client.search(q.name, SEARCH_LIMIT)
                    if not cards:
                        raise UserError(f"No cards found for **{clean(q.name)}**.")
                    return await ctx.send(match_list(cards))
                if not cards:
                    raise UserError(f"No cards found for **{clean(q.name)}**.")
                if len(cards) > 1 and not q.set_code:
                    return await ctx.send(match_list(cards) + "\nRe-run with `set:CODE` to pick a version.")
                if q.set_code or q.cn:
                    # A set/cn filter can match several cards that share the name; check every candidate.
                    matches = []
                    for c in cards:
                        ps = await self.client.printings(c.oracle_id, q.set_code, q.cn)
                        if ps:
                            matches.append((c, ps))
                    if not matches:
                        spec = q.set_code or ""
                        if q.cn:
                            spec += f" cn:{q.cn}"
                        raise UserError(f"No printing of {clean(q.name)} in {spec}.")
                    if len(matches) > 1:
                        return await ctx.send(match_list([ps[0] for _, ps in matches]) + "\nRe-run with `cn:NUM` to pick one.")
                    chosen = matches[0][1][0]
                else:
                    chosen = cards[0]
                rulings = await self.client.rulings(chosen.oracle_id, RULINGS_SHOWN)
                total = await self.client.count_rulings(chosen.oracle_id)
        except ScryfallError as e:
            raise UserError(str(e)) from None
        await ctx.send(embed=card_embed(chosen, rulings, total))

    @commands.hybrid_command(name="judge", description="Search the Comprehensive Rules and official rulings")
    @commands.guild_only()
    @app_commands.describe(question="What do you want to know?")
    async def judge(self, ctx: commands.Context, *, question: str):
        """Keyword-search the Comprehensive Rules and official rulings; no synthesis, just retrieval."""
        keywords = extract_keywords(question)
        if not keywords:
            raise UserError("Name a rule topic, e.g. `;judge damage in combat`.")
        try:
            async with ctx.typing():
                hits, ruling_hits = await self.client.rules_search(" ".join(keywords), limit=3)
        except ScryfallError as e:
            raise UserError(str(e)) from None
        if not hits and not ruling_hits:
            raise UserError(f"Nothing found for **{clean(question)}**.")
        description = clip("\n".join(f"**{h.rule_no}** {h.title}\n{h.snippet}" for h in hits), 4096) if hits else "No Comprehensive Rules matches."
        embed = discord.Embed(title="Rules search", description=description, color=discord.Color.dark_blue())
        if ruling_hits:
            value, _ = rulings_field(ruling_hits)
            if value:
                embed.add_field(name="Rulings", value=value)
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(Mtg(bot))
