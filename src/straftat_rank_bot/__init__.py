"""Discord bot: verify a member's STRAFTAT competitive rank and give them a role.

Flow: an admin runs /verification to post a panel. A member clicks "Verify rank",
enters their Steam profile and proves it's theirs by putting a one-time code into
their Steam profile summary, then clicks "Check". The bot then reads their entry on the game's Steam leaderboard (via a logged-in
Steam account) and assigns the matching tier role. Verified links are saved in
SQLite (links.db) and every member's tier role is refreshed hourly.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import time
from pathlib import Path
from collections.abc import Coroutine
from typing import Any, Literal, TypedDict, cast

import aiohttp
import discord
import steam
from discord import app_commands
from discord.ext import tasks
from steam.gateway import SteamWebSocket
from steam.protobufs import leaderboards
from steam.user import IndividualID
from sqlalchemy import BigInteger, UniqueConstraint, delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

STRAFTAT_APP_ID = 2386720


DEFAULT_TIERS = (
    "1:👑 Champion,5:Top 5,10:Top 10,50:R 50,100:R 100,250:R 250,500:R 500,1000:R 1k,5000:R 5k,"
    "10000:R 10K,25000:R 25K,50000:R 50K,100000:R 100K,500000:R 500K,*:500K >"
)


EVERYONE_ELSE = sys.maxsize  # limit of a "*" tier: every rank past the other tiers


def parse_tiers(spec: str) -> list[tuple[int, str]]:
    """ "10:Top 10,50:R 50,*:50 >" -> [(10, "Top 10"), (50, "R 50"), (EVERYONE_ELSE, "50 >")]:
    rank <= 10 gets "Top 10", <= 50 "R 50", anything worse "50 >"."""
    pairs = (part.split(":", 1) for part in spec.split(","))
    return sorted(
        (EVERYONE_ELSE if rank.strip() == "*" else int(rank), name.strip())
        for rank, name in pairs
    )


def tier_for(rank: int, tiers: list[tuple[int, str]]) -> str | None:
    return next((name for limit, name in tiers if rank <= limit), None)


_send_proto = SteamWebSocket.send_proto


async def _send_proto_routed(self: SteamWebSocket, message: object, /) -> None:
    # Steam answers leaderboard requests with InvalidParameter unless the header routes
    # them to the game; SteamKit2 sets routing_appid, steam.py doesn't.
    # shortcut: monkeypatches steam.py internals, drop once steam.py sets it itself
    if isinstance(
        message,
        (
            leaderboards.CMsgClientLbsFindOrCreateLb,
            leaderboards.CMsgClientLbsGetLbEntries,
        ),
    ):
        message.header.routing_app_id = message.app_id
    await _send_proto(self, message)  # pyright: ignore[reportArgumentType]


SteamWebSocket.send_proto = (
    _send_proto_routed  # pyright: ignore[reportAttributeAccessIssue]
)

steam_client = steam.Client()
intents = discord.Intents.default()
intents.members = (
    True  # privileged: enable "Server Members Intent" in the Developer Portal
)
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)
# discord user id -> (steam id, code, issued at); lost on restart, user just starts over
pending: dict[int, tuple[steam.ID, str, float]] = {}
CODE_TTL = 60 * 60  # long enough to wait out Steam's profile-edit rate limit
COOLDOWN = 10  # seconds between Steam lookups per member
last_lookup: dict[int, float] = {}


def throttled(user_id: int, now: float | None = None) -> float:
    """Seconds this member still has to wait before the next Steam lookup (0 = go).
    Keeps one member from burning the bot's shared Steam and API-key quota."""
    now = time.monotonic() if now is None else now
    wait = last_lookup.get(user_id, -COOLDOWN) + COOLDOWN - now
    if wait > 0:
        return wait
    last_lookup[user_id] = now
    return 0


class Config(TypedDict):
    leaderboard: str
    tiers: list[tuple[int, str]]  # (rank limit, role name), best rank first
    unverified_role: str | None  # role name for members without a verified account


config: Config  # set in run()
Session: async_sessionmaker[AsyncSession]  # set in run()
log = logging.getLogger("straftat-rank-bot")


class Base(DeclarativeBase):
    pass


class Link(Base):
    """A verified Steam account. Per server: one Steam account per member per server
    and vice versa, enforced by the database itself."""

    __tablename__ = "links"
    __table_args__ = (UniqueConstraint("guild_id", "steam_id"),)
    guild_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    steam_id: Mapped[int] = mapped_column(BigInteger)


class Meta(Base):
    """Small key/value store: upload hashes, the Steam refresh token."""

    __tablename__ = "meta"
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]


async def linked_steam_id(guild_id: int, user_id: int) -> int | None:
    async with Session() as session:
        link = await session.get(Link, (guild_id, user_id))
        return link.steam_id if link else None


async def delete_link(guild_id: int, user_id: int) -> None:
    async with Session.begin() as session:
        await session.execute(
            delete(Link).where(Link.guild_id == guild_id, Link.user_id == user_id)
        )


def is_user_id(steam_id: steam.ID) -> bool:
    """A well-formed ID of a normal user account (not a group, game server or other universe)."""
    return (
        steam_id.type == steam.Type.Individual
        and steam_id.universe == steam.Universe.Public
        and steam_id.is_valid()
    )


PROFILE_URL = re.compile(
    r"(?:https?://)?(?:www\.)?steamcommunity\.com/(id|profiles)/([^/?#\s]+)/?(?:[?#]\S*)?",
    re.IGNORECASE,
)
VANITY_NAME = re.compile(r"[A-Za-z0-9_-]{2,32}")
NUMERIC_ID = re.compile(r"[0-9]{1,20}|STEAM_[0-5]:[01]:[0-9]{1,10}|\[U:1:[0-9]{1,10}\]")


def parse_profile(profile: str) -> tuple[int | None, str | None]:
    """Member input -> (SteamID64, None) or (None, custom URL name); (None, None) if unusable.

    Every numeric form (SteamID64, STEAM_0:x:y, [U:1:x], /profiles/<id> links) converts
    locally. Only custom URL names (/id/<name>) need Steam to look them up. The input is
    never requested as a URL: only a validated ID or name is taken out of it, and anything
    that isn't a steamcommunity.com profile link is rejected.
    """
    profile = profile.strip()
    if m := PROFILE_URL.fullmatch(profile):
        kind, profile = m[1].lower(), m[2]
        if kind == "id":
            return (None, profile) if VANITY_NAME.fullmatch(profile) else (None, None)
    elif "/" in profile or "." in profile:  # some other URL or domain
        return None, None
    # only plain ASCII forms count as IDs: int() would also accept "1_2" or other digits
    if NUMERIC_ID.fullmatch(profile):
        try:
            steam_id = steam.ID(profile)
        except steam.InvalidID:
            return None, None
        # a bare number must be the full SteamID64; steam.ID would also read "123" as account 123
        if profile.isdigit() and steam_id.id64 != int(profile):
            return None, None
        return (steam_id.id64, None) if is_user_id(steam_id) else (None, None)
    if VANITY_NAME.fullmatch(profile):  # bare custom URL name
        return None, profile
    return None, None


async def resolve_steam_id(profile: str) -> steam.ID | None:
    id64, vanity = parse_profile(profile)
    if id64 is not None:
        return steam.ID(id64)
    if vanity is None:
        return None
    if key := steam_client.http.api_key:
        # Web API: much higher limits than steamcommunity.com pages
        async with aiohttp.ClientSession() as http:
            async with http.get(
                "https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/",
                params={"key": key, "vanityurl": vanity},
            ) as r:
                if r.status != 200:
                    # not raise_for_status(): its message contains the URL with key=
                    raise RuntimeError(f"ResolveVanityURL answered HTTP {r.status}")
                result = (await r.json())["response"]
        return steam.ID(int(result["steamid"])) if result.get("success") == 1 else None
    # no key: steam.py scrapes the community page, which rate-limits (429) quickly
    return await steam.ID.from_url(f"https://steamcommunity.com/id/{vanity}")


async def fetch_summary(steam_id: steam.ID) -> str | None:
    """The profile's summary ("About me"), or None if Steam won't show it (private profile).

    Asked over the logged-in Steam connection: steamcommunity.com's XML profile
    rate-limits (429) after a few requests.
    """
    try:
        # steam.py only exposes this for friends, but the CM request works for anyone public
        info = await steam_client._state.fetch_friend_profile_info(  # pyright: ignore[reportPrivateUsage]
            steam_id.id64
        )
    except steam.WSException:
        return None
    return info.summary


async def fetch_ranks(steam_ids: list[int]) -> dict[int, tuple[int, int]]:
    """id64 -> (global rank, score) on the configured leaderboard; players without an entry are missing."""
    leaderboard = await steam_client.get_app(STRAFTAT_APP_ID).fetch_leaderboard(
        config["leaderboard"]
    )
    ranks: dict[int, tuple[int, int]] = {}
    for i in range(
        0, len(steam_ids), 100
    ):  # Steam returns at most 100 users per request
        chunk = cast(
            list[IndividualID], [steam.ID(id64) for id64 in steam_ids[i : i + 100]]
        )
        # limit: steam.py otherwise repeats the request once per 100 leaderboard entries
        # steam.py types entries() as a coroutine, but it is an async generator
        async for (
            entry
        ) in leaderboard.entries(  # pyright: ignore[reportGeneralTypeIssues]
            type=steam.LeaderboardDataRequest.Users, users=chunk, limit=len(chunk)
        ):
            ranks[entry.id64] = (entry.global_rank, entry.score)
    return ranks


async def role_named(guild: discord.Guild, name: str) -> discord.Role:
    """Roles are matched by name and created on first use."""
    return discord.utils.get(guild.roles, name=name) or await guild.create_role(
        name=name, reason="STRAFTAT rank role"
    )


async def apply_roles(
    member: discord.Member, rank: int | None, verified: bool = True
) -> discord.Role | None:
    """Give the member the tier role for their rank and drop other tier roles (None rank -> none).
    Unverified members get the "Not verified" role instead, verified ones lose it."""
    tiers = config["tiers"]
    unverified = config["unverified_role"]
    target = tier_for(rank, tiers) if rank else None
    stale = [
        r
        for r in member.roles
        if (r.name in {name for _, name in tiers} and r.name != target)
        or (verified and r.name == unverified)
    ]
    if stale:
        await member.remove_roles(*stale, reason="STRAFTAT rank update")
    role = await role_named(member.guild, target) if target else None
    missing = [role] if role else []
    if not verified and unverified:
        missing.append(await role_named(member.guild, unverified))
    missing = [r for r in missing if r not in member.roles]
    if missing:
        await member.add_roles(*missing, reason=f"STRAFTAT rank #{rank}")
    return role


@bot.event
async def on_member_join(member: discord.Member) -> None:
    if not config["unverified_role"] or member.bot:
        return
    try:
        # linked members get their tier role back at the next refresh
        if await linked_steam_id(member.guild.id, member.id) is None:
            await apply_roles(member, None, verified=False)
    except Exception:
        log.exception("could not tag new member %s as unverified", member.id)


COLORS = {
    "ok": discord.Color.green(),
    "error": discord.Color.red(),
    "warn": discord.Color.orange(),
    "info": discord.Color.blurple(),
}


def card(
    kind: Literal["ok", "error", "warn", "info"], title: str, text: str | None = None
) -> discord.Embed:
    """All bot replies share this look: colored by outcome, short title, optional body."""
    return discord.Embed(title=title, description=text, color=COLORS[kind])


STEAM_TIMEOUT = 30  # seconds; steam.py waits forever for a Steam reply otherwise


async def report_error(interaction: discord.Interaction, error: BaseException) -> None:
    """Last resort for any failed interaction: log it and tell the user, instead of
    leaving them on "thinking…" or "This interaction failed"."""
    log.error("interaction failed", exc_info=error)
    embed = card(
        "error",
        "Something went wrong",
        "Please try again in a minute. If it keeps happening, tell a moderator.",
    )
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException:  # interaction token expired: nobody left to tell
        pass


class View(discord.ui.View):
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await report_error(interaction, error)


class Modal(discord.ui.Modal):
    async def on_error(
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        await report_error(interaction, error)


@tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    await report_error(interaction, error)


_background: set[asyncio.Task[None]] = set()


def spawn(coro: Coroutine[Any, Any, None]) -> None:
    """Run work that may outlive an interaction; keep a reference so it isn't collected."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def init_db(engine: AsyncEngine) -> None:
    """Create the schema, migrating databases from before links were per server."""
    async with engine.begin() as conn:
        columns = (await conn.exec_driver_sql("PRAGMA table_info(links)")).all()
        old = bool(columns) and sum(1 for c in columns if c.pk) == 1
        if old:  # keyed on user_id alone: rebuild with the same rows
            await conn.exec_driver_sql("ALTER TABLE links RENAME TO links_old")
        await conn.run_sync(Base.metadata.create_all)
        if old:
            await conn.exec_driver_sql(
                "INSERT INTO links (guild_id, user_id, steam_id) "
                "SELECT guild_id, user_id, steam_id FROM links_old"
            )
            await conn.exec_driver_sql("DROP TABLE links_old")


async def save_link(guild_id: int, user_id: int, steam_id: int) -> bool:
    """Link (or re-link) a member's Steam account; False if another member of the
    server already holds that Steam account. Atomic: the UNIQUE (guild_id, steam_id)
    constraint rejects concurrent claims instead of one silently replacing the other."""
    upsert = insert(Link).values(guild_id=guild_id, user_id=user_id, steam_id=steam_id)
    try:
        async with Session.begin() as session:  # rolls back on error
            await session.execute(
                upsert.on_conflict_do_update(
                    index_elements=[Link.guild_id, Link.user_id],
                    set_={"steam_id": upsert.excluded.steam_id},
                )
            )
    except IntegrityError:
        return False
    return True


async def grant_rank(
    interaction: discord.Interaction, steam_id: steam.ID, who: str, note: str = ""
) -> None:
    assert isinstance(interaction.user, discord.Member)  # panels only exist in servers
    assert interaction.guild_id is not None
    # ownership is proven at this point, so remember the link even if they're unranked:
    # the refresh picks them up later. Re-verifying replaces your own link only.
    if not await save_link(interaction.guild_id, interaction.user.id, steam_id.id64):
        await interaction.followup.send(
            embed=card(
                "error",
                "Steam account already taken",
                "That Steam account is already verified by another Discord account. "
                "Ask a moderator if that's wrong.",
            ),
            ephemeral=True,
        )
        return

    try:
        ranks = await asyncio.wait_for(fetch_ranks([steam_id.id64]), STEAM_TIMEOUT)
        result = ranks.get(steam_id.id64)
    except Exception:  # link is saved; the hourly refresh retries
        log.exception("leaderboard lookup failed for %s", steam_id.id64)
        return await interaction.followup.send(
            embed=card(
                "warn",
                "Linked, rank pending",
                "Your account is linked, but the Steam leaderboard can't be read right now. "
                "Your role is set automatically at the next hourly refresh.",
            ),
            ephemeral=True,
        )
    try:
        role = await apply_roles(interaction.user, result[0] if result else None)
    except discord.HTTPException:
        log.exception("could not set roles for %s", interaction.user.id)
        return await interaction.followup.send(
            embed=card(
                "warn",
                "Linked, but no role",
                "Your account is linked, but I couldn't change your roles. "
                "A moderator needs to move my role above the rank roles.",
            ),
            ephemeral=True,
        )
    if result is None:
        return await interaction.followup.send(
            embed=card(
                "warn",
                "Linked, but not ranked yet",
                f"{who} has no entry on the `{config['leaderboard']}` leaderboard yet. "
                "Play a match; your role updates automatically within an hour." + note,
            ),
            ephemeral=True,
        )
    rank, score = result
    embed = card("ok", "✅ Verified", f"{who} is now linked to your Discord account.")
    embed.add_field(name="Rank", value=f"**#{rank:,}**")
    embed.add_field(name="Score", value=f"{score:,}")
    embed.add_field(name="Role", value=role.mention if role else "none yet")
    embed.set_footer(
        text=f"{config['leaderboard']} · your role updates every hour.{note}"
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


@tasks.loop(hours=1)
async def refresh_ranks() -> None:
    # discord.ext.tasks stops the loop for good on an unhandled exception
    try:
        async with Session() as session:
            links = (
                await session.execute(select(Link.user_id, Link.steam_id, Link.guild_id))
            ).all()
        ranks = await asyncio.wait_for(
            fetch_ranks(list({steam_id for _, steam_id, _ in links})),
            STEAM_TIMEOUT * 10,
        )
    except Exception:
        return log.exception("rank refresh failed, retrying next hour")
    for user_id, steam_id, guild_id in links:
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        try:
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except discord.NotFound:  # left the server
                    await delete_link(guild_id, user_id)
                    continue
            await apply_roles(member, ranks.get(steam_id, (None,))[0])
        except Exception:
            log.exception("rank refresh failed for %s", user_id)
    log.info("rank refresh: %d link(s), %d ranked", len(links), len(ranks))


@refresh_ranks.before_loop
async def before_refresh() -> None:
    await bot.wait_until_ready()
    await steam_client.wait_until_ready()
    # leaderboard lookups failed with InvalidParameter; the account needs the (free) game
    # in its library and to appear as playing it
    app = steam_client.get_app(STRAFTAT_APP_ID)
    try:
        await app.add_free_licenses()
        log.info("added STRAFTAT to the Steam account's library")
    except (steam.WSException, ValueError):  # nothing new granted, e.g. already owned
        pass
    except Exception:
        log.exception("could not add STRAFTAT to the Steam library")
    try:
        await steam_client.change_presence(app=app)
    except Exception:
        log.exception("could not set Steam presence")


class CheckView(View):
    def __init__(self) -> None:
        super().__init__(timeout=900)

    @discord.ui.button(label="Check", style=discord.ButtonStyle.success)
    async def check(
        self, interaction: discord.Interaction, _: discord.ui.Button["CheckView"]
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.user.id not in pending:
            return await interaction.followup.send(
                embed=card(
                    "error",
                    "No verification in progress",
                    "Click **Verify rank** again.",
                ),
                ephemeral=True,
            )
        steam_id, code, issued = pending[interaction.user.id]
        if time.monotonic() - issued > CODE_TTL:
            pending.pop(interaction.user.id, None)
            return await interaction.followup.send(
                embed=card(
                    "error", "Code expired", "Click **Verify rank** to get a new one."
                ),
                ephemeral=True,
            )
        if wait := throttled(interaction.user.id):
            return await interaction.followup.send(
                embed=card("warn", "Slow down", f"Try again in {wait:.0f} seconds."),
                ephemeral=True,
            )

        summary = await asyncio.wait_for(fetch_summary(steam_id), STEAM_TIMEOUT)
        if summary is None:
            return await interaction.followup.send(
                embed=card(
                    "error",
                    "Steam profile isn't public",
                    "The bot can't read your summary. Set your profile to public "
                    "(Edit Profile → Privacy Settings → My profile: **Public**) and click **Check** again.",
                ),
                ephemeral=True,
            )
        if code not in summary:
            return await interaction.followup.send(
                embed=card(
                    "warn",
                    "Code not found yet",
                    f"Your Steam profile summary doesn't contain `{code}` yet. "
                    "Steam can take a minute to update, try again shortly. "
                    "Your profile must be public.",
                ),
                ephemeral=True,
            )

        pending.pop(interaction.user.id, None)  # a double click may have removed it
        await grant_rank(
            interaction,
            steam_id,
            f"Steam account `{steam_id.id64}`",
            " You can remove the code from your summary now.",
        )


class ProfileModal(Modal, title="Verify your STRAFTAT rank"):
    profile = discord.ui.TextInput(
        label="Steam profile link or Steam ID",
        placeholder="steamcommunity.com/id/yourname or 7656119…",
        max_length=200,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if wait := throttled(interaction.user.id):
            return await interaction.followup.send(
                embed=card("warn", "Slow down", f"Try again in {wait:.0f} seconds."),
                ephemeral=True,
            )
        steam_id = await asyncio.wait_for(
            resolve_steam_id(self.profile.value), STEAM_TIMEOUT
        )
        if steam_id is None or not is_user_id(steam_id):
            return await interaction.followup.send(
                embed=card(
                    "error",
                    "Steam profile not found",
                    "Use your profile link (`steamcommunity.com/id/…` or `/profiles/…`) "
                    "or your SteamID64.",
                ),
                ephemeral=True,
            )
        # same account as last time: keep the code, so retries don't need another
        # profile edit (Steam rate-limits summary changes)
        previous = pending.get(interaction.user.id)
        if (
            previous
            and previous[0] == steam_id
            and time.monotonic() - previous[2] <= CODE_TTL
        ):
            code, issued = previous[1], previous[2]
        else:
            code, issued = f"STR-{secrets.token_hex(3).upper()}", time.monotonic()
        pending[interaction.user.id] = (steam_id, code, issued)
        embed = card(
            "info",
            "Prove it's your Steam account",
            f"# `{code}`\n"
            "**1.** Open Steam → **Edit Profile** → **About** → **Summary**\n"
            "**2.** Paste the code anywhere in your summary and save\n"
            "**3.** Click **Check** below",
        )
        embed.set_footer(
            text="Your profile must be public. The code is valid for 1 hour, this Check button for 15 minutes."
        )
        await interaction.followup.send(embed=embed, view=CheckView(), ephemeral=True)


async def start_verification(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(ProfileModal())


class ReplaceView(View):
    """Asked when a member who is already verified clicks "Verify rank" again."""

    def __init__(self) -> None:
        super().__init__(timeout=300)

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.danger)
    async def yes(
        self, interaction: discord.Interaction, _: discord.ui.Button["ReplaceView"]
    ) -> None:
        # the old link stays until the new verification succeeds; grant_rank then replaces it
        await start_verification(interaction)

    @discord.ui.button(label="No", style=discord.ButtonStyle.secondary)
    async def no(
        self, interaction: discord.Interaction, _: discord.ui.Button["ReplaceView"]
    ) -> None:
        await interaction.response.edit_message(
            embed=card("ok", "Kept your verified account"), view=None
        )


class PanelView(View):
    """Persistent: the button keeps working after a restart thanks to the fixed custom_id."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verify rank",
        style=discord.ButtonStyle.primary,
        custom_id="straftat:verify",
    )
    async def verify(
        self, interaction: discord.Interaction, _: discord.ui.Button["PanelView"]
    ) -> None:
        assert interaction.guild_id is not None  # panels only exist in servers
        steam_id = await linked_steam_id(interaction.guild_id, interaction.user.id)
        if steam_id is not None:
            await interaction.response.send_message(
                embed=card(
                    "warn",
                    "Already verified",
                    f"You're verified with Steam account `{steam_id}`. "
                    "Replace it with a new one?\n"
                    "Your current account stays verified until the new one succeeds.",
                ),
                view=ReplaceView(),
                ephemeral=True,
            )
            return
        await start_verification(interaction)


@tree.command(description="Post the STRAFTAT rank verification panel in this channel")
@app_commands.default_permissions(manage_roles=True)
@app_commands.guild_only()
async def verification(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.channel, discord.abc.Messageable):
        await interaction.response.send_message(
            embed=card("error", "Can't post here", "Use a text channel."),
            ephemeral=True,
        )
        return
    assert interaction.guild is not None  # guild_only
    guild = interaction.guild
    await interaction.response.defer(ephemeral=True, thinking=True)
    lines = [
        f"{'Everyone else' if limit == EVERYONE_ELSE else '**#1**' if limit == 1 else f'Top **{limit:,}**'}"
        f" → {(await role_named(guild, name)).mention}"
        for limit, name in config["tiers"]
    ]
    embed = card(
        "info",
        "🎯 STRAFTAT rank verification",
        "Link your Steam account to get a role for your leaderboard rank. "
        "Roles update automatically every hour.",
    )
    embed.add_field(name="Rank roles", value="\n".join(lines), inline=False)
    embed.set_footer(text="Click Verify rank to start")
    await interaction.channel.send(embed=embed, view=PanelView())

    if config["unverified_role"]:
        # can take longer than the interaction lives in big servers
        spawn(tag_unverified(guild, config["unverified_role"]))
    await interaction.followup.send(
        embed=card(
            "ok",
            "Panel posted",
            (
                "Members without a verified account get the unverified role in the background."
                if config["unverified_role"]
                else None
            ),
        ),
        ephemeral=True,
    )


async def tag_unverified(guild: discord.Guild, role_name: str) -> None:
    """Members who were here before the bot never got the "Not verified" role on join."""
    tagged = 0
    try:
        async with Session() as session:
            linked = set(
                await session.scalars(
                    select(Link.user_id).where(Link.guild_id == guild.id)
                )
            )
        unverified = await role_named(guild, role_name)
        for member in guild.members:
            if member.bot or member.id in linked or unverified in member.roles:
                continue
            await member.add_roles(unverified, reason="STRAFTAT: not verified yet")
            tagged += 1
    except Exception:
        log.exception("tagging unverified members in %s stopped", guild.id)
    log.info("tagged %d unverified member(s) in %s", tagged, guild.id)


@tree.command(description="Remove a verified Steam link and the member's rank role")
@app_commands.describe(
    member="The Discord member to unlink",
    steam_id="Or: the SteamID64 to unlink, whoever in this server holds it",
)
@app_commands.default_permissions(manage_roles=True)
@app_commands.guild_only()
async def unlink(
    interaction: discord.Interaction,
    member: discord.Member | None = None,
    steam_id: str | None = None,
) -> None:
    if (member is None) == (steam_id is None):
        await interaction.response.send_message(
            embed=card("error", "Give either a member or a Steam ID"), ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    assert interaction.guild is not None  # guild_only
    guild_id = interaction.guild.id
    query = select(Link).where(Link.guild_id == guild_id)
    if member is not None:
        query = query.where(Link.user_id == member.id)
    elif steam_id is not None and (id64 := parse_profile(steam_id)[0]) is not None:
        query = query.where(Link.steam_id == id64)
    else:
        query = None
    async with Session.begin() as session:
        link = await session.scalar(query) if query is not None else None
        if link is not None:
            await session.delete(link)
    if link is None:
        await interaction.followup.send(
            embed=card("error", "No verified link found"), ephemeral=True
        )
        return
    user_id, linked_steam = link.user_id, link.steam_id

    holder = interaction.guild.get_member(user_id)
    if holder is None:
        try:
            holder = await interaction.guild.fetch_member(user_id)
        except discord.HTTPException:  # left the server (or unknown): no roles to reset
            pass
    roles_note = "."
    if holder is not None:
        try:
            await apply_roles(holder, None, verified=False)
            roles_note = " and lost their rank role."
        except discord.HTTPException:
            log.exception("could not reset roles of %s", user_id)
            roles_note = ", but I couldn't change their roles (check my role position)."
    await interaction.followup.send(
        embed=card(
            "ok",
            "Unlinked",
            f"<@{user_id}> is no longer linked to Steam account `{linked_steam}`"
            + roles_note,
        ),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def setup_hook() -> None:
    bot.add_view(PanelView())
    refresh_ranks.start()
    for step in (sync_commands, sync_avatar):  # retried at the next start
        try:
            await step()
        except Exception:
            log.exception("%s failed", step.__name__)


async def unchanged(key: str, data: bytes) -> tuple[bool, str]:
    """(True if data matches what was last uploaded under key, its sha256).

    Discord rate-limits command syncs and avatar changes, so both are only
    pushed when their content changed since the last successful upload."""
    digest = hashlib.sha256(data).hexdigest()
    return await recalled(key) == digest, digest


async def recalled(key: str) -> str | None:
    async with Session() as session:
        meta = await session.get(Meta, key)
        return meta.value if meta else None


async def remember(key: str, value: str) -> None:
    async with Session.begin() as session:
        await session.merge(Meta(key=key, value=value))


async def sync_commands() -> None:
    payload = json.dumps(
        [command.to_dict(tree) for command in tree.get_commands()], sort_keys=True
    ).encode()
    same, digest = await unchanged("commands_sha256", payload)
    if same:
        return
    await tree.sync()
    await remember("commands_sha256", digest)
    log.info("synced slash commands (sha256 %s)", digest[:12])


async def sync_avatar() -> None:
    """Discord re-encodes avatars, so compare against our own hash of avatar.png."""
    assert bot.user is not None  # setup_hook runs after login
    image = (Path(__file__).parents[2] / "avatar.png").read_bytes()
    same, digest = await unchanged("avatar_sha256", image)
    if same:
        return
    await bot.user.edit(avatar=image)
    await remember("avatar_sha256", digest)
    log.info("uploaded new bot avatar (sha256 %s)", digest[:12])


bot.setup_hook = setup_hook

TOKEN_KEY = "steam_refresh_token"


@steam_client.event
async def on_login() -> None:
    """Keep Steam's refresh token so restarts log in without a Steam Guard code."""
    try:
        if token := steam_client.refresh_token:
            await remember(TOKEN_KEY, token)
    except Exception:
        log.exception("could not save the Steam refresh token")


async def saved_refresh_token(now: float | None = None) -> str | None:
    """The stored refresh token unless it expires within a day (then log in fresh)."""
    if (token := await recalled(TOKEN_KEY)) is None:
        return None
    try:
        expires = steam.utils.decode_jwt(token)["exp"]
    except Exception:
        return None
    # shortcut: a revoked (not expired) token keeps failing; delete the meta row, then restart
    return token if expires - (time.time() if now is None else now) > 86400 else None


REQUIRED_ENV = ("DISCORD_TOKEN", "STEAM_USERNAME", "STEAM_PASSWORD")


async def run() -> None:
    if missing := [name for name in REQUIRED_ENV if not os.environ.get(name)]:
        sys.exit(
            f"missing required setting(s): {', '.join(missing)} (see .env.example)"
        )
    global config
    config = Config(
        leaderboard=os.environ.get("LEADERBOARD", "TestLeaderboard"),
        tiers=parse_tiers(os.environ.get("RANK_ROLES") or DEFAULT_TIERS),
        unverified_role=os.environ.get("UNVERIFIED_ROLE", "Not verified") or None,
    )
    # no shared secret -> steam.py asks for the Steam Guard code on stdin
    secret = os.environ.get("STEAM_SHARED_SECRET")
    shared_secret = {"shared_secret": secret} if secret else {}
    discord.utils.setup_logging()
    # without a key steam.py scrapes one from the bot account's Steam web settings
    steam_client.http.api_key = os.environ.get("STEAM_API_KEY") or None
    global Session
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{os.environ.get('DATABASE', 'links.db')}"
    )
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with bot, steam_client:
            await init_db(engine)
            await asyncio.gather(
                bot.start(os.environ["DISCORD_TOKEN"]),
                # overloads omit credentials + refresh_token together; the implementation takes both
                steam_client.login(  # pyright: ignore[reportCallIssue]
                    os.environ["STEAM_USERNAME"],
                    os.environ["STEAM_PASSWORD"],
                    refresh_token=await saved_refresh_token(),
                    **shared_secret,
                ),
            )
    finally:
        await engine.dispose()


def main() -> None:
    asyncio.run(run())
