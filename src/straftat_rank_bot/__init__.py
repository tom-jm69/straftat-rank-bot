"""Discord bot: verify a member's STRAFTAT competitive rank and give them a role.

Flow: an admin runs /verification to post a panel. A member clicks "Verify rank" and
proves which Steam account is theirs, either
- via Discord OAuth: they authorize the app, land on a dead http://localhost/?code=…
  page and paste that URL back; the bot reads the Steam account linked in Discord, or
- fallback: they put a one-time code into their Steam profile summary and click "Check".
The bot then reads their entry on the game's Steam leaderboard (via a logged-in
Steam account) and assigns the matching tier role. Verified links are saved in
SQLite (links.db) and every member's tier role is refreshed hourly.
"""

import asyncio
import logging
import os
import re
import secrets
from pathlib import Path
from typing import TypedDict, cast
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp
import aiosqlite
import discord
import steam
from discord import app_commands
from discord.ext import tasks
from steam.gateway import SteamWebSocket
from steam.protobufs import leaderboards
from steam.user import IndividualID

STRAFTAT_APP_ID = 2386720
DISCORD_API = "https://discord.com/api/v10"
REDIRECT_URI = "http://localhost/"  # must also be added under OAuth2 -> Redirects in the Developer Portal


DEFAULT_TIERS = (
    "10:Top 10,50:R 50,100:R 100,250:R 250,500:R 500,1000:R 1k,5000:R 5k,"
    "10000:R 10K,25000:R 25K,50000:R 50K,100000:R 100K,5000000:R 5000K"
)


def parse_tiers(spec: str) -> list[tuple[int, str]]:
    """ "10:Top 10,50:R 50" -> [(10, "Top 10"), (50, "R 50")]: rank <= 10 gets "Top 10", <= 50 "R 50"."""
    pairs = (part.split(":", 1) for part in spec.split(","))
    return sorted((int(rank), name.strip()) for rank, name in pairs)


def tier_for(rank: int, tiers: list[tuple[int, str]]) -> str | None:
    return next((name for limit, name in tiers if rank <= limit), None)


def extract_code(pasted: str) -> str | None:
    """Accepts the whole redirect URL or just the code; None unless it looks like an OAuth code."""
    pasted = pasted.strip()
    code = parse_qs(urlparse(pasted).query).get("code", [pasted])[0]
    return code if re.fullmatch(r"[A-Za-z0-9]{10,64}", code) else None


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
pending: dict[int, tuple[steam.ID, str]] = (
    {}
)  # discord user id -> (steam id, code); lost on restart, user just starts over


class Config(TypedDict):
    leaderboard: str
    tiers: list[tuple[int, str]]  # (rank limit, role name), best rank first
    unverified_role: str | None  # role name for members without a verified account
    client_secret: str | None  # None -> only the Steam summary code flow


config: Config  # set in run()
db: aiosqlite.Connection  # opened in run()
log = logging.getLogger("straftat-rank-bot")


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
    try:
        steam_id = steam.ID(profile)
    except steam.InvalidID:
        if profile.isdigit():  # a number that isn't a Steam ID, not a custom URL name
            return None, None
    else:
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
                r.raise_for_status()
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
    linked = await db.execute_fetchall(
        "SELECT 1 FROM links WHERE user_id = ?", (member.id,)
    )
    if not linked:  # linked members get their tier role back at the next refresh
        await apply_roles(member, None, verified=False)


async def grant_rank(
    interaction: discord.Interaction, steam_id: steam.ID, who: str, note: str = ""
) -> None:
    assert isinstance(interaction.user, discord.Member)  # panels only exist in servers
    # one Steam account per Discord user and vice versa: re-verifying replaces your own link,
    # but a Steam account someone else already verified can't be claimed again
    taken = await db.execute_fetchall(
        "SELECT 1 FROM links WHERE steam_id = ? AND user_id != ?",
        (steam_id.id64, interaction.user.id),
    )
    if taken:
        await interaction.followup.send(
            "That Steam account is already verified by another Discord account. "
            "Ask a moderator if that's wrong.",
            ephemeral=True,
        )
        return
    # ownership is proven at this point, so remember the link even if they're unranked: the refresh picks them up later
    await db.execute(
        "INSERT OR REPLACE INTO links (user_id, steam_id, guild_id) VALUES (?, ?, ?)",
        (interaction.user.id, steam_id.id64, interaction.guild_id),
    )
    await db.commit()

    try:
        result = (await fetch_ranks([steam_id.id64])).get(steam_id.id64)
    except steam.WSException:
        log.exception("leaderboard lookup failed for %s", steam_id.id64)
        return await interaction.followup.send(
            "Linked your account, but the Steam leaderboard can't be read right now. "
            "Your role is set automatically at the next hourly refresh.",
            ephemeral=True,
        )
    if result is None:
        await apply_roles(interaction.user, None)
        return await interaction.followup.send(
            f"Linked {who}, but it has no entry on the `{config['leaderboard']}` leaderboard yet. "
            "Play a ranked match; your role updates automatically within an hour."
            + note,
            ephemeral=True,
        )
    rank, score = result
    role = await apply_roles(interaction.user, rank)
    await interaction.followup.send(
        f"Verified {who}! Rank **#{rank}** (score {score}). "
        + (
            f"You got {role.mention}."
            if role
            else "Not high enough for a rank role yet."
        )
        + " Your role updates automatically every hour."
        + note,
        ephemeral=True,
    )


@tasks.loop(hours=1)
async def refresh_ranks() -> None:
    links = await db.execute_fetchall("SELECT user_id, steam_id, guild_id FROM links")
    try:
        ranks = await fetch_ranks([steam_id for _, steam_id, _ in links])
    except Exception:
        return log.exception(
            "rank refresh: leaderboard fetch failed, retrying next hour"
        )
    for user_id, steam_id, guild_id in links:
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        try:
            member = guild.get_member(user_id) or await guild.fetch_member(user_id)
            await apply_roles(member, ranks.get(steam_id, (None,))[0])
        except discord.NotFound:  # left the server
            await db.execute("DELETE FROM links WHERE user_id = ?", (user_id,))
            await db.commit()
        except Exception:
            log.exception("rank refresh failed for %s", user_id)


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
    except (
        steam.WSException,
        ValueError,
    ):  # raised when nothing new was granted, e.g. already owned
        pass
    await steam_client.change_presence(app=app)


async def steam_id_from_oauth(code: str) -> tuple[int, steam.ID | None]:
    """Exchange an OAuth code -> (discord user id who authorized, their Discord-verified Steam account or None)."""
    async with aiohttp.ClientSession() as http:
        async with http.post(
            f"{DISCORD_API}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            auth=aiohttp.BasicAuth(
                str(bot.application_id), config["client_secret"] or ""
            ),
        ) as r:
            r.raise_for_status()
            headers = {"Authorization": f"Bearer {(await r.json())['access_token']}"}
        async with http.get(f"{DISCORD_API}/users/@me", headers=headers) as r:
            r.raise_for_status()
            user_id = int((await r.json())["id"])
        async with http.get(
            f"{DISCORD_API}/users/@me/connections", headers=headers
        ) as r:
            r.raise_for_status()
            connections = await r.json()
    steam_ids = [
        c["id"] for c in connections if c["type"] == "steam" and c.get("verified")
    ]
    return user_id, steam.ID(int(steam_ids[0])) if steam_ids else None


class PasteModal(discord.ui.Modal, title="Paste the localhost link"):
    pasted = discord.ui.TextInput(
        label="The http://localhost/?code=… URL", max_length=500
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        code = extract_code(self.pasted.value)
        try:
            if code is None:
                raise ValueError("not an OAuth code")
            user_id, steam_id = await steam_id_from_oauth(code)
        except (aiohttp.ClientResponseError, ValueError):
            return await interaction.followup.send(
                "That link didn't work (codes are single-use and expire after a few minutes). "
                "Click **Authorize** again for a fresh one.",
                ephemeral=True,
            )
        if (
            user_id != interaction.user.id
        ):  # someone else's authorization doesn't prove *your* Steam account
            return await interaction.followup.send(
                "That link belongs to a different Discord account.", ephemeral=True
            )
        if steam_id is None:
            return await interaction.followup.send(
                "No verified Steam account is linked to your Discord (Settings → Connections). "
                "Link one and try again, or use **Steam profile code instead**.",
                view=FallbackView(),
                ephemeral=True,
            )
        await grant_rank(interaction, steam_id, f"Steam account `{steam_id.id64}`")


class FallbackView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=900)

    @discord.ui.button(
        label="Steam profile code instead", style=discord.ButtonStyle.secondary
    )
    async def fallback(
        self, interaction: discord.Interaction, _: discord.ui.Button["FallbackView"]
    ) -> None:
        await interaction.response.send_modal(ProfileModal())


class OAuthView(FallbackView):
    def __init__(self) -> None:
        super().__init__()
        query = urlencode(
            {
                "client_id": bot.application_id,
                "response_type": "code",
                "redirect_uri": REDIRECT_URI,
                "scope": "identify connections",
            }
        )
        self.add_item(
            discord.ui.Button(
                label="1. Authorize",
                url=f"https://discord.com/oauth2/authorize?{query}",
                row=0,
            )
        )

    @discord.ui.button(label="2. Paste link", style=discord.ButtonStyle.primary, row=0)
    async def paste(
        self, interaction: discord.Interaction, _: discord.ui.Button["OAuthView"]
    ) -> None:
        await interaction.response.send_modal(PasteModal())


class CheckView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=900)

    @discord.ui.button(label="Check", style=discord.ButtonStyle.success)
    async def check(
        self, interaction: discord.Interaction, _: discord.ui.Button["CheckView"]
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.user.id not in pending:
            return await interaction.followup.send(
                "No verification in progress. Click **Verify rank** again.",
                ephemeral=True,
            )
        steam_id, code = pending[interaction.user.id]

        summary = await fetch_summary(steam_id)
        if summary is None:
            return await interaction.followup.send(
                "Your Steam profile isn't public, so the bot can't read the summary. "
                "Set it to public (Edit Profile → Privacy Settings → My profile: Public) and click **Check** again.",
                ephemeral=True,
            )
        if code not in summary:
            return await interaction.followup.send(
                f"Your Steam profile summary doesn't contain `{code}` yet. "
                "Steam can take a minute to update, try again shortly. Your profile must be public.",
                ephemeral=True,
            )

        del pending[interaction.user.id]
        await grant_rank(
            interaction,
            steam_id,
            f"Steam account `{steam_id.id64}`",
            " You can remove the code from your summary now.",
        )


class ProfileModal(discord.ui.Modal, title="Verify your STRAFTAT rank"):
    profile = discord.ui.TextInput(
        label="Steam profile link or Steam ID",
        placeholder="steamcommunity.com/id/yourname or 7656119…",
        max_length=200,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        steam_id = await resolve_steam_id(self.profile.value)
        if steam_id is None or not is_user_id(steam_id):
            return await interaction.followup.send(
                "Couldn't find that Steam profile.", ephemeral=True
            )
        code = f"STR-{secrets.token_hex(3).upper()}"
        pending[interaction.user.id] = (steam_id, code)
        await interaction.followup.send(
            f"Add **`{code}`** to your Steam profile summary (Edit Profile → About → Summary), save, "
            "then click **Check**. This proves the account is yours.",
            view=CheckView(),
            ephemeral=True,
        )


async def start_verification(interaction: discord.Interaction) -> None:
    if not config["client_secret"]:
        await interaction.response.send_modal(ProfileModal())
        return
    await interaction.response.send_message(
        "**1.** Click **Authorize** and allow access. Your browser then opens a `localhost` page that "
        "fails to load, that's expected.\n"
        "**2.** Copy the whole URL from the address bar, click **Paste link** and paste it.\n\n"
        "No Steam account linked in Discord? Use **Steam profile code instead**.",
        view=OAuthView(),
        ephemeral=True,
    )


class ReplaceView(discord.ui.View):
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
            content="Kept your verified account.", view=None
        )


class PanelView(discord.ui.View):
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
        linked = await db.execute_fetchall(
            "SELECT steam_id FROM links WHERE user_id = ?", (interaction.user.id,)
        )
        if linked:
            (steam_id,) = next(iter(linked))
            await interaction.response.send_message(
                f"You're already verified with Steam account `{steam_id}`. "
                "Are you sure you want to replace it with a new one? "
                "Your current account stays verified until the new one succeeds.",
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
            "Can't post in this kind of channel, use a text channel.", ephemeral=True
        )
        return
    assert interaction.guild is not None  # guild_only
    guild = interaction.guild
    await interaction.response.defer(ephemeral=True, thinking=True)
    lines = [
        f"Top **{limit:,}** → {(await role_named(guild, name)).mention}"
        for limit, name in config["tiers"]
    ]
    embed = discord.Embed(
        title="STRAFTAT rank verification",
        description="Click the button to verify your rank and get your role.\n\n"
        + "\n".join(lines),
    )
    await interaction.channel.send(embed=embed, view=PanelView())

    # members who were here before the bot never got the "Not verified" role on join
    tagged = 0
    if config["unverified_role"]:
        linked = {
            user_id
            for (user_id,) in await db.execute_fetchall("SELECT user_id FROM links")
        }
        unverified = await role_named(guild, config["unverified_role"])
        for member in guild.members:
            if member.bot or member.id in linked or unverified in member.roles:
                continue
            await member.add_roles(unverified, reason="STRAFTAT: not verified yet")
            tagged += 1
    await interaction.followup.send(
        f"Panel posted. Gave {tagged} member(s) the unverified role.", ephemeral=True
    )


@tree.command(description="Remove a verified Steam link and the member's rank role")
@app_commands.describe(
    member="The Discord member to unlink",
    steam_id="Or: the SteamID64 to unlink, whoever holds it",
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
            "Give either a member or a Steam ID.", ephemeral=True
        )
        return
    if member is not None:
        rows = await db.execute_fetchall(
            "SELECT user_id, steam_id FROM links WHERE user_id = ?", (member.id,)
        )
    elif steam_id is not None and (id64 := parse_profile(steam_id)[0]) is not None:
        rows = await db.execute_fetchall(
            "SELECT user_id, steam_id FROM links WHERE steam_id = ?", (id64,)
        )
    else:
        rows = []
    if not rows:
        await interaction.response.send_message(
            "No verified link found.", ephemeral=True
        )
        return
    user_id, linked_steam_id = next(iter(rows))
    await db.execute("DELETE FROM links WHERE user_id = ?", (user_id,))
    await db.commit()

    assert interaction.guild is not None  # guild_only
    holder = interaction.guild.get_member(user_id)
    if holder is None:
        try:
            holder = await interaction.guild.fetch_member(user_id)
        except discord.NotFound:  # already left the server, nothing to remove
            pass
    if holder is not None:
        await apply_roles(holder, None, verified=False)
    await interaction.response.send_message(
        f"Unlinked <@{user_id}> from Steam account `{linked_steam_id}`"
        + (" and removed their rank role." if holder else "."),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def setup_hook() -> None:
    bot.add_view(PanelView())
    refresh_ranks.start()
    await tree.sync()
    assert bot.user is not None  # setup_hook runs after login
    if bot.user.avatar is None:  # only once: Discord rate-limits avatar changes
        await bot.user.edit(
            avatar=(Path(__file__).parents[2] / "avatar.png").read_bytes()
        )


bot.setup_hook = setup_hook


async def run() -> None:
    global config
    config = Config(
        leaderboard=os.environ.get("LEADERBOARD", "CompScore1v1"),
        tiers=parse_tiers(os.environ.get("RANK_ROLES") or DEFAULT_TIERS),
        unverified_role=os.environ.get("UNVERIFIED_ROLE", "Not verified") or None,
        client_secret=os.environ.get("DISCORD_CLIENT_SECRET") or None,
    )
    # no shared secret -> steam.py asks for the Steam Guard code on stdin
    secret = os.environ.get("STEAM_SHARED_SECRET")
    shared_secret = {"shared_secret": secret} if secret else {}
    discord.utils.setup_logging()
    # without a key steam.py scrapes one from the bot account's Steam web settings
    steam_client.http.api_key = os.environ.get("STEAM_API_KEY") or None
    global db
    async with (
        aiosqlite.connect(os.environ.get("DATABASE", "links.db")) as db,
        bot,
        steam_client,
    ):
        await db.execute(
            "CREATE TABLE IF NOT EXISTS links (user_id INTEGER PRIMARY KEY, steam_id INTEGER NOT NULL, guild_id INTEGER NOT NULL)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS links_steam_id ON links (steam_id)"
        )
        await db.commit()
        await asyncio.gather(
            bot.start(os.environ["DISCORD_TOKEN"]),
            steam_client.login(
                os.environ["STEAM_USERNAME"],
                os.environ["STEAM_PASSWORD"],
                **shared_secret,
            ),
        )


def main() -> None:
    asyncio.run(run())
