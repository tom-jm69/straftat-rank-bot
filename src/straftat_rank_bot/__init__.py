"""Discord bot: verify a member's STRAFTAT competitive rank and give them a role.

Flow: an admin runs /verification to post a panel. A member clicks "Verify rank",
enters their Steam profile, puts a one-time code into their Steam profile name,
clicks "Check". The bot reads their entry on the game's Steam leaderboard
(via a logged-in Steam account) and assigns the matching tier role.
"""

import asyncio
import os
import secrets
from pathlib import Path

import discord
import steam
from discord import app_commands

STRAFTAT_APP_ID = 2386720


def parse_tiers(spec: str) -> list[tuple[int, int]]:
    """"10:111,100:222" -> [(10, 111), (100, 222)]: top 10 gets role 111, top 100 role 222."""
    return sorted((int(rank), int(role)) for rank, role in (part.split(":") for part in spec.split(",")))


def tier_for(rank: int, tiers: list[tuple[int, int]]) -> int | None:
    return next((role for limit, role in tiers if rank <= limit), None)


steam_client = steam.Client()
bot = discord.Client(intents=discord.Intents.default())
tree = app_commands.CommandTree(bot)
pending: dict[int, tuple[steam.ID, str]] = {}  # discord user id -> (steam id, code); lost on restart, user just starts over
config = {}


async def resolve_steam_id(profile: str) -> steam.ID | None:
    profile = profile.strip()
    if profile.isdigit():
        return steam.ID(int(profile))
    if not profile.startswith("http"):
        profile = f"https://steamcommunity.com/id/{profile}"
    return await steam.ID.from_url(profile)


async def fetch_rank(steam_id: steam.ID) -> tuple[int, int] | None:
    """(global rank, score) on the configured leaderboard, or None if the player has no entry."""
    leaderboard = await steam_client.get_app(STRAFTAT_APP_ID).fetch_leaderboard(config["leaderboard"])
    async for entry in leaderboard.entries(type=steam.LeaderboardDataRequest.Users, users=[steam_id]):
        return entry.global_rank, entry.score
    return None


class CheckView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=900)

    @discord.ui.button(label="Check", style=discord.ButtonStyle.success)
    async def check(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.user.id not in pending:
            return await interaction.followup.send("No verification in progress. Click **Verify rank** again.", ephemeral=True)
        steam_id, code = pending[interaction.user.id]

        user = await steam_client.fetch_user(steam_id.id64)
        if code not in user.name:
            return await interaction.followup.send(
                f"Your Steam name is `{user.name}`, it doesn't contain `{code}` yet. "
                "Steam can take a minute to update, try again shortly.",
                ephemeral=True,
            )

        result = await fetch_rank(steam_id)
        if result is None:
            return await interaction.followup.send(
                f"`{user.name}` has no entry on the `{config['leaderboard']}` leaderboard. Play a ranked match first.",
                ephemeral=True,
            )
        rank, score = result
        del pending[interaction.user.id]

        tiers = config["tiers"]
        member = interaction.user
        role_id = tier_for(rank, tiers)
        stale = [r for r in member.roles if r.id in {role for _, role in tiers} and r.id != role_id]
        if stale:
            await member.remove_roles(*stale, reason="STRAFTAT rank verification")
        role = interaction.guild.get_role(role_id) if role_id else None
        if role:
            await member.add_roles(role, reason=f"STRAFTAT rank #{rank} (steam {steam_id.id64})")
        await interaction.followup.send(
            f"Verified! Rank **#{rank}** (score {score}). "
            + (f"You got {role.mention}." if role else "Not high enough for a rank role yet.")
            + " You can change your Steam name back now.",
            ephemeral=True,
        )


class ProfileModal(discord.ui.Modal, title="Verify your STRAFTAT rank"):
    profile = discord.ui.TextInput(label="Steam profile URL, custom ID or SteamID64", max_length=200)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        steam_id = await resolve_steam_id(self.profile.value)
        if steam_id is None or steam_id.type != steam.Type.Individual:
            return await interaction.followup.send("Couldn't find that Steam profile.", ephemeral=True)
        code = f"STR-{secrets.token_hex(3).upper()}"
        pending[interaction.user.id] = (steam_id, code)
        await interaction.followup.send(
            f"Add **`{code}`** to your Steam profile name (Edit Profile → Profile Name), save, "
            "then click **Check**. This proves the account is yours.",
            view=CheckView(),
            ephemeral=True,
        )


class PanelView(discord.ui.View):
    """Persistent: the button keeps working after a restart thanks to the fixed custom_id."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify rank", style=discord.ButtonStyle.primary, custom_id="straftat:verify")
    async def verify(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(ProfileModal())


@tree.command(description="Post the STRAFTAT rank verification panel in this channel")
@app_commands.default_permissions(manage_roles=True)
@app_commands.guild_only()
async def verification(interaction: discord.Interaction) -> None:
    lines = [f"Top **{limit}** → <@&{role}>" for limit, role in config["tiers"]]
    embed = discord.Embed(
        title="STRAFTAT rank verification",
        description="Click the button to verify your rank and get your role.\n\n" + "\n".join(lines),
    )
    await interaction.channel.send(embed=embed, view=PanelView())
    await interaction.response.send_message("Panel posted.", ephemeral=True)


async def setup_hook() -> None:
    bot.add_view(PanelView())
    await tree.sync()
    if bot.user.avatar is None:  # only once: Discord rate-limits avatar changes
        await bot.user.edit(avatar=(Path(__file__).parents[2] / "avatar.png").read_bytes())


bot.setup_hook = setup_hook


async def run() -> None:
    config["leaderboard"] = os.environ.get("LEADERBOARD", "CompScore1v1")
    config["tiers"] = parse_tiers(os.environ["RANK_ROLES"])
    async with bot, steam_client:
        await asyncio.gather(
            bot.start(os.environ["DISCORD_TOKEN"]),
            # no shared secret -> steam.py asks for the Steam Guard code on stdin
            steam_client.login(
                os.environ["STEAM_USERNAME"],
                os.environ["STEAM_PASSWORD"],
                shared_secret=os.environ.get("STEAM_SHARED_SECRET") or None,
            ),
        )


def main() -> None:
    asyncio.run(run())
