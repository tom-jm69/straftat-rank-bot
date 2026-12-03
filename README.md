# straftat-rank-bot

Discord bot that verifies a member's STRAFTAT competitive rank and gives them a role.

STRAFTAT has no public rank API: ranks live in private Steamworks leaderboards
(`CompScore1v1`, `CompScore2v2`) that only a logged-in Steam client can read.
The bot logs into a Steam account with [steam.py](https://github.com/Gobot1234/steam.py) to read them.

## Flow

1. An admin runs `/verification` in a channel. The bot posts a panel with a **Verify rank** button.
2. A member clicks it and proves which Steam account is theirs:
   - **Discord OAuth** (if `DISCORD_CLIENT_SECRET` is set): they click **Authorize**, land on a
     `http://localhost/?code=…` page that fails to load, and paste that URL via **Paste link**. The bot reads
     the Steam account they linked in Discord (Settings → Connections). No web server needed.
   - **Fallback, Steam profile code**: they enter their Steam profile, put a one-time code in their
     Steam profile summary (profile must be public) and click **Check**.
3. The bot looks up their leaderboard rank and gives them the matching tier role (`Top 10`, `R 50`, … `R 5000K`,
   see `RANK_ROLES` in `.env.example`), removing any other tier role. Roles are matched by name and created if missing.
   Members without a verified account get the `Not verified` role (on join, and when `/verification` is posted).
4. Verified links are saved in SQLite, `links.db` (gitignored, path via `DATABASE`). Every hour the bot re-reads all linked
   players' ranks and updates their tier roles; members who left the server are dropped.

Moderators (Manage Roles) can run `/unlink member:` or `/unlink steam_id:` to remove a verified link
and the member's rank role, e.g. when a Steam account is disputed.

## Setup

```sh
cp .env.example .env   # fill in tokens, Steam login, role IDs
uv run --env-file .env straftat-rank-bot
```

- For OAuth: Developer Portal → OAuth2 → copy the client secret into `DISCORD_CLIENT_SECRET` and add
  `http://localhost/` under Redirects.
- Enable **Server Members Intent** (Developer Portal → Bot), needed for the `Not verified` role.
- Discord bot needs the **Manage Roles** permission, and its role must sit above the tier roles.
- Use a separate Steam account for the bot. If it has Steam Guard and no `STEAM_SHARED_SECRET`,
  type the code into the terminal at startup.

Self-check: `uv run python tests.py`
