from straftat_rank_bot import parse_tiers, tier_for

tiers = parse_tiers("100:2,10:1,1000:3")
assert tiers == [(10, 1), (100, 2), (1000, 3)]
assert tier_for(1, tiers) == 1
assert tier_for(10, tiers) == 1
assert tier_for(11, tiers) == 2
assert tier_for(1000, tiers) == 3
assert tier_for(1001, tiers) is None
print("ok")
