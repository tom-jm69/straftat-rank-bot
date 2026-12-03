from straftat_rank_bot import (
    DEFAULT_TIERS,
    extract_code,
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
assert (
    parse_tiers(DEFAULT_TIERS)[0] == (10, "Top 10")
    and len(parse_tiers(DEFAULT_TIERS)) == 12
)
assert parse_tiers("5:a:b") == [(5, "a:b")]  # names may contain colons

assert extract_code(" http://localhost/?code=abc123 ") == "abc123"
assert extract_code("http://localhost/?code=abc123&state=x") == "abc123"
assert extract_code("abc123") == "abc123"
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
print("ok")
