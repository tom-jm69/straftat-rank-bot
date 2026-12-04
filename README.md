# straftat-rank-bot

Discord bot that verifies a member's STRAFTAT competitive rank and gives them a role.

STRAFTAT has no public rank API: ranks live in private Steamworks leaderboards that only a logged-in
Steam client can read. The main menu rank is `TestLeaderboard` (the default); the competitive rating
boards are `CompScore1v1` and `CompScore2v2`.
The bot logs into a Steam account with [steam.py](https://github.com/Gobot1234/steam.py) to read them.

## Flow

1. An admin runs `/verification` in a channel. The bot posts a panel with a **Verify rank** button.
2. A member clicks it, enters their Steam profile, puts a one-time code in their Steam profile
   summary (profile must be public) and clicks **Check**. That proves the account is theirs.
3. The bot looks up their leaderboard rank and gives them the matching tier role (`👑 Champion` for #1, `Top 5`, `Top 10`, `R 50`, … `R 500K`, and `500K >` for everyone ranked lower,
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

- Enable **Server Members Intent** (Developer Portal → Bot), needed for the `Not verified` role.
- Discord bot needs the **Manage Roles** permission, and its role must sit above the tier roles.
- Use a separate Steam account for the bot. If it has Steam Guard and no `STEAM_SHARED_SECRET`,
  type the code into the terminal at the first start. The bot then saves Steam's refresh token
  (valid ~200 days) in the database and restarts log in without a code. If the token gets revoked
  (e.g. password change), clear it and restart:
  `sqlite3 links.db "DELETE FROM meta WHERE key = 'steam_refresh_token'"`.
- The database holds that Steam token: keep `links.db` / the `data` volume as private as `.env`.

### Docker

```sh
docker compose up -d --build
docker compose attach bot   # first start without STEAM_SHARED_SECRET: type the Steam Guard code, then Ctrl+P Ctrl+Q
docker compose logs -f
```

The database lives in the `data` volume (`/data/links.db`).

Self-check: `uv run python tests.py`; type check: `uv run basedpyright`
