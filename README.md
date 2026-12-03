# straftat-rank-bot

Discord bot that verifies a member's STRAFTAT competitive rank and gives them a role.

STRAFTAT has no public rank API: ranks live in private Steamworks leaderboards
(`CompScore1v1`, `CompScore2v2`) that only a logged-in Steam client can read.
The bot logs into a Steam account with [steam.py](https://github.com/Gobot1234/steam.py) to read them.

## Flow

1. An admin runs `/verification` in a channel. The bot posts a panel with a **Verify rank** button.
2. A member clicks it and enters their Steam profile.
3. The bot gives them a one-time code to put in their Steam profile name (proves they own the account).
4. They click **Check**. The bot looks up their leaderboard rank and gives them the matching role
   from `RANK_ROLES`, removing any other tier role.

## Setup

```sh
cp .env.example .env   # fill in tokens, Steam login, role IDs
uv run --env-file .env straftat-rank-bot
```

- Discord bot needs the **Manage Roles** permission, and its role must sit above the tier roles.
- Use a separate Steam account for the bot. If it has Steam Guard and no `STEAM_SHARED_SECRET`,
  type the code into the terminal at startup.

Self-check: `uv run python tests.py`
