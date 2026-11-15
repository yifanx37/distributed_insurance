"""Reproduce the example simulation from report §2.5 / Figure 1.

Parameters:
  * premium 100, claim benefit 200
  * one token: 8% interest, 5% max-loss, 100 capital per stake
  * policyholders A and B; investors C (1 stake), D (4 stakes), E (0 stakes)
During the term:
  * A files a claim
  * D sells 1 stake to E for 102

Expected net results (Figure 1): A +100, B -100, C +3, D +11, E +1, platform -15.

Run:  python -m distributed_insurance example
"""

from __future__ import annotations

from ..application.insurance_platform import InsurancePlatform
from ..core.ledger import StablecoinLedger


def run(a_files_claim: bool = True, verbose: bool = True):
    usdt = StablecoinLedger("USDT")
    owner = "platform-owner"
    platform = InsurancePlatform(usdt, owner, premium=100, benefit=200)

    # Fund every wallet and let the platform pull from it (ERC-20 approve).
    wallets = {"A": 100, "B": 100, "C": 100, "D": 400, "E": 102, owner: 1_000}
    for who, amount in wallets.items():
        usdt.mint(who, amount)
        usdt.approve(who, platform.address, amount)

    # --- setup -----------------------------------------------------------
    platform.add_token(owner, "FLOOD-5", interest_rate="8%", max_loss="5%", amount_per_stake=100)
    platform.fund_reserve(owner, 1_000)

    # --- policyholder sign-up ---------------------------------------------
    platform.open_policyholder_signup(owner)
    platform.create_participant("A", "policyholder_a")
    platform.create_participant("B", "policyholder_b")

    # --- investor sign-up -------------------------------------------------
    platform.open_investor_signup(owner)
    if verbose:
        print("Token options for an investor with max-loss 10%:")
        for opt in platform.token_options(max_loss="0.10"):
            print("  ", opt)
    platform.create_investor("C", "FLOOD-5", 100, "investor_c")
    platform.create_investor("D", "FLOOD-5", 400, "investor_d")

    # --- term ---------------------------------------------------------------
    platform.start_term(owner)
    if a_files_claim:
        platform.file_claim("A", {"type": "flood", "note": "water damage to ground floor"})
    trade = platform.open_trade("D", "FLOOD-5", stakes=1, price=102)
    platform.execute_trade("E", trade.trade_id, username="investor_e")

    # --- settlement ----------------------------------------------------------
    report = platform.settle(owner)
    net = report.net_positions

    if verbose:
        p = report.plan
        print(f"\nPremiums {p.premiums}, benefits due {p.benefits_due}, interest due {p.interest_due}")
        print(f"Shortfall {p.shortfall}: investors absorb {p.investor_loss}, "
              f"platform covers {p.platform_cover}; surplus {p.platform_surplus}")
        print("\nNet gain / loss per party:")
        labels = {"A": "Policyholder A", "B": "Policyholder B", "C": "Investor C",
                  "D": "Investor D", "E": "Investor E", owner: "Platform"}
        for addr, label in labels.items():
            print(f"  {label:<15} {net.get(addr, 0):+.2f}")
    return platform, report
