import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from distributed_insurance import (  # noqa: E402
    ClaimStatus,
    InsufficientFunds,
    InsurancePlatform,
    PermissionDenied,
    Phase,
    PhaseError,
    PlatformError,
    StablecoinLedger,
    TradeStatus,
    ValidationError,
)
from distributed_insurance.simulation.report_example import run  # noqa: E402

OWNER = "owner"


def fund(usdt, platform, who, amount):
    usdt.mint(who, amount)
    usdt.approve(who, platform.address, amount)


@pytest.fixture
def setup():
    usdt = StablecoinLedger()
    p = InsurancePlatform(usdt, OWNER, premium=100, benefit=200)
    for who, amt in {"A": 100, "B": 100, "C": 1000, "D": 1000, OWNER: 1000}.items():
        fund(usdt, p, who, amt)
    p.add_token(OWNER, "LOW", "4%", "2%", 100)
    p.add_token(OWNER, "HIGH", "10%", "20%", 100)
    p.fund_reserve(OWNER, 1000)
    return usdt, p


def to_term(p, invest=(("C", "LOW", 100), ("D", "HIGH", 100))):
    p.open_policyholder_signup(OWNER)
    p.create_participant("A", "a")
    p.create_participant("B", "b")
    p.open_investor_signup(OWNER)
    for who, tok, cap in invest:
        p.create_investor(who, tok, cap, who.lower())
    p.start_term(OWNER)


# --- report example --------------------------------------------------------
def test_figure_1_numbers():
    _, report = run(verbose=False)
    net = report.net_positions
    assert net["A"] == 100 and net["B"] == -100
    assert net["C"] == 3 and net["D"] == 11 and net["E"] == 1
    assert net["platform-owner"] == -15


def test_figure_1_no_claim_platform_profits():
    _, report = run(a_files_claim=False, verbose=False)
    assert report.net_positions["platform-owner"] == 160


def test_money_is_conserved():
    platform, _ = run(verbose=False)
    assert sum(platform.net_positions().values()) == 0
    assert platform.ledger.balance_of(platform.address) == 0


# --- phases & permissions --------------------------------------------------
def test_phase_order_enforced(setup):
    _, p = setup
    with pytest.raises(PhaseError):
        p.create_participant("A", "a")
    p.open_policyholder_signup(OWNER)
    with pytest.raises(PhaseError):
        p.create_investor("C", "LOW", 100, "c")
    with pytest.raises(PlatformError):
        p.open_investor_signup(OWNER)       # nobody signed up yet


def test_only_owner_controls_phases(setup):
    _, p = setup
    with pytest.raises(PermissionDenied):
        p.open_policyholder_signup("A")


# --- policyholders ---------------------------------------------------------
def test_signup_once_and_unique_usernames(setup):
    usdt, p = setup
    p.open_policyholder_signup(OWNER)
    p.create_participant("A", "alice")
    with pytest.raises(ValidationError):
        p.create_participant("A", "alice2")
    fund(usdt, p, "Z", 100)
    with pytest.raises(ValidationError):
        p.create_participant("Z", "alice")
    assert usdt.balance_of(p.address) == 1000 + 100   # reserve + one premium


def test_premium_requires_allowance(setup):
    usdt, p = setup
    usdt.mint("X", 100)
    p.open_policyholder_signup(OWNER)
    with pytest.raises(InsufficientFunds):
        p.create_participant("X", "x")


def test_one_claim_per_policy(setup):
    _, p = setup
    to_term(p)
    p.file_claim("A")
    with pytest.raises(ValidationError):
        p.file_claim("A")
    with pytest.raises(PermissionDenied):
        p.file_claim("C")


def test_rejected_claims_are_not_paid():
    usdt = StablecoinLedger()
    p = InsurancePlatform(usdt, OWNER, 100, 200,
                          claim_verifier=lambda addr, d: d.get("evidence") is not None)
    for who, amt in {"A": 100, "B": 100, "C": 100, OWNER: 100}.items():
        fund(usdt, p, who, amt)
    p.add_token(OWNER, "T", "8%", "5%", 100)
    p.fund_reserve(OWNER, 100)
    p.open_policyholder_signup(OWNER)
    p.create_participant("A", "a")
    p.create_participant("B", "b")
    p.open_investor_signup(OWNER)
    p.create_investor("C", "T", 100, "c")
    p.start_term(OWNER)
    assert p.file_claim("A", {}).status is ClaimStatus.REJECTED
    assert p.file_claim("B", {"evidence": "photo"}).status is ClaimStatus.APPROVED
    report = p.settle(OWNER)
    assert "A" not in report.benefits_paid and report.benefits_paid["B"] == 200


# --- investors ---------------------------------------------------------------
def test_token_options_filtered_by_max_loss(setup):
    _, p = setup
    ids = [o["token_id"] for o in p.token_options(max_loss="0.05")]
    assert ids == ["LOW"]
    ids = [o["token_id"] for o in p.token_options(max_loss="0.5")]
    assert ids == ["HIGH", "LOW"]           # closest to the limit first


def test_only_whole_stakes_are_pulled(setup):
    usdt, p = setup
    p.open_policyholder_signup(OWNER)
    p.create_participant("A", "a")
    p.create_participant("B", "b")
    p.open_investor_signup(OWNER)
    assert p.create_investor("C", "LOW", 250, "c") == 2
    assert usdt.balance_of("C") == 800
    with pytest.raises(ValidationError):
        p.create_investor("D", "LOW", 50, "d")


def test_interest_cannot_exceed_premiums(setup):
    _, p = setup
    p.open_policyholder_signup(OWNER)
    p.create_participant("A", "a")          # 100 of premium
    p.open_investor_signup(OWNER)
    p.create_investor("C", "HIGH", 1000, "c")  # 100 interest: exactly at the limit
    with pytest.raises(PlatformError):
        p.create_investor("D", "LOW", 100, "d")


def test_investor_username_must_match(setup):
    _, p = setup
    p.open_policyholder_signup(OWNER)
    p.create_participant("A", "a")
    p.create_participant("B", "b")
    p.open_investor_signup(OWNER)
    p.create_investor("C", "LOW", 100, "c")
    with pytest.raises(PermissionDenied):
        p.create_investor("C", "HIGH", 100, "someone-else")


# --- trading -----------------------------------------------------------------
def test_trade_lifecycle_and_locking(setup):
    usdt, p = setup
    to_term(p, invest=(("C", "LOW", 300),))
    t = p.open_trade("C", "LOW", 2, 210)
    with pytest.raises(InsufficientFunds):
        p.open_trade("C", "LOW", 2, 200)    # only 1 unlocked stake left
    p.cancel_trade("C", t.trade_id)
    t2 = p.open_trade("C", "LOW", 2, 190)
    fund(usdt, p, "E", 190)
    p.execute_trade("E", t2.trade_id, username="e")
    assert p.stakes_of("E") == {"LOW": 2} and p.stakes_of("C") == {"LOW": 1}
    assert usdt.balance_of("C") == 700 + 190   # paid immediately
    with pytest.raises(ValidationError):
        p.execute_trade("D", t2.trade_id)


def test_only_seller_cancels_and_cannot_self_buy(setup):
    _, p = setup
    to_term(p)
    t = p.open_trade("C", "LOW", 1, 100)
    with pytest.raises(PermissionDenied):
        p.cancel_trade("D", t.trade_id)
    with pytest.raises(ValidationError):
        p.execute_trade("C", t.trade_id)


def test_open_trades_cancelled_at_settlement(setup):
    _, p = setup
    to_term(p)
    t = p.open_trade("C", "LOW", 1, 100)
    p.settle(OWNER)
    assert t.status is TradeStatus.CANCELLED
    assert p.phase is Phase.SETTLED


# --- settlement ---------------------------------------------------------------
def test_loss_shared_by_risk_and_capped(setup):
    _, p = setup
    # LOW risk = 2, HIGH risk = 20; interest = 4 + 10 = 14; premiums 200
    to_term(p)
    p.file_claim("A")                        # deficit = 200 + 14 - 200 = 14
    plan = p.settle(OWNER).plan
    assert plan.shortfall == 14 and plan.platform_cover == 0
    loss_c = plan.investors["C"].loss
    loss_d = plan.investors["D"].loss
    assert loss_c + loss_d == 14
    assert loss_d / loss_c == pytest.approx(10, rel=0.01)


def test_platform_covers_beyond_max_loss(setup):
    _, p = setup
    to_term(p)
    p.file_claim("A")
    p.file_claim("B")                        # deficit = 400 + 14 - 200 = 214
    report = p.settle(OWNER)
    assert report.plan.investor_loss == 22    # total risk 2 + 20
    assert report.plan.platform_cover == 192
    assert report.benefit_scale == 1


def test_benefits_scaled_if_reserve_too_small():
    usdt = StablecoinLedger()
    p = InsurancePlatform(usdt, OWNER, 100, 200)
    for who, amt in {"A": 100, "B": 100, "C": 100}.items():
        fund(usdt, p, who, amt)
    p.add_token(OWNER, "T", "8%", "5%", 100)
    p.open_policyholder_signup(OWNER)
    p.create_participant("A", "a")
    p.create_participant("B", "b")
    p.open_investor_signup(OWNER)
    p.create_investor("C", "T", 100, "c")
    p.start_term(OWNER)
    p.file_claim("A")
    p.file_claim("B")       # deficit 400+8-200 = 208; investors 5; platform needs 203, has 0
    report = p.settle(OWNER)
    assert report.benefit_scale < 1
    assert sum(report.benefits_paid.values()) <= Decimal(197)
    assert usdt.balance_of(p.address) == 0
