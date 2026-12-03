from straftat_rank_bot import (
    DEFAULT_TIERS,
    parse_profile,
    parse_tiers,
    tier_for,
)

tiers = parse_tiers("100:R 100, 10:Top 10,1000:R 1k")
assert tiers == [(10, "Top 10"), (100, "R 100"), (1000, "R 1k")]
assert tier_for(1, tiers) == "Top 10"
assert tier_for(10, tiers) == "Top 10"
assert tier_for(11, tiers) == "R 100"
assert tier_for(1000, tiers) == "R 1k"
assert tier_for(1001, tiers) is None
default = parse_tiers(DEFAULT_TIERS)
assert len(default) == 15 and default[0] == (1, "👑 Champion")
assert tier_for(1, default) == "👑 Champion"
assert tier_for(2, default) == "Top 5" and tier_for(5, default) == "Top 5"
assert tier_for(6, default) == "Top 10"
assert tier_for(500_000, default) == "R 500K"
assert tier_for(500_001, default) == "500K >"  # past 500k: catch-all role
assert tier_for(102_939, default) == "R 500K"
assert tier_for(6_179, default) == "R 10K"
assert tier_for(11, parse_tiers("10:a")) is None  # without "*" worse ranks get none
assert parse_tiers("5:a:b") == [(5, "a:b")]  # names may contain colons

assert parse_profile("76561198417348470") == (76561198417348470, None)
assert parse_profile("https://steamcommunity.com/profiles/76561198417348470/") == (
    76561198417348470,
    None,
)
assert parse_profile("steamcommunity.com/id/gabelogannewell") == (
    None,
    "gabelogannewell",
)
assert parse_profile("https://steamcommunity.com/id/some-name/?l=german") == (
    None,
    "some-name",
)
assert parse_profile("STEAM_0:0:228541371") == (76561198417348470, None)
assert parse_profile("[U:1:457082742]") == (76561198417348470, None)
assert parse_profile("https://steamcommunity.com/profiles/[U:1:457082742]") == (
    76561198417348470,
    None,
)
assert parse_profile(" some_name ") == (None, "some_name")
assert parse_profile("https://example.com/x") == (None, None)
assert parse_profile("two words") == (None, None)
assert parse_profile("123") == (None, None)  # short number: not a SteamID64
assert parse_profile("76561197960265728") == (None, None)  # account 0, invalid
assert parse_profile("103582791429521412") == (None, None)  # a group, not a user
assert parse_profile("[g:1:4]") == (None, None)
assert parse_profile("99999999999999999999") == (None, None)
# only steamcommunity.com profile links, nothing else
assert parse_profile("https://evil.com/?steamcommunity.com/id/foo") == (None, None)
assert parse_profile("https://steamcommunity.com.evil.com/id/foo") == (None, None)
assert parse_profile("https://evil.com/id/foo") == (None, None)
assert parse_profile("http://localhost:8080/") == (None, None)
assert parse_profile("steamcommunity.com/id/../../x") == (None, None)
assert parse_profile("steamcommunity.com/id/foo%2F..") == (None, None)
assert parse_profile("steamcommunity.com/groups/Valve") == (None, None)
assert parse_profile("https://steamcommunity.com/profiles/103582791429521412") == (
    None,
    None,
)
assert parse_profile("STEAMCOMMUNITY.COM/ID/Some_Name") == (None, "Some_Name")
print("ok")
