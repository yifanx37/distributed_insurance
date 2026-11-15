"""The distributed-insurance platform (Python port of the report's smart contract).

Lifecycle (report §2.1), with every transition triggered by the platform owner:

    SETUP ──open_policyholder_signup──▶ POLICYHOLDER_SIGNUP
          ──open_investor_signup──────▶ INVESTOR_SIGNUP
          ──start_term────────────────▶ ACTIVE        (claims + stake trading)
          ──settle────────────────────▶ SETTLED       (benefits, interest, losses paid)

Every state-changing method takes ``sender`` as its first argument; it plays
the part of ``msg.sender`` in Solidity. Stablecoin is pulled with
``transfer_from``, so callers must first ``ledger.approve(sender,
platform.address, amount)``, exactly as with an ERC-20 token.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from ..core.errors import (
    InsufficientFunds,
    PermissionDenied,
    PhaseError,
    PlatformError,
    ValidationError,
)
from ..core.ledger import StablecoinLedger
from ..core.money import Money, round_down, to_money
from ..contracts.risk_token import RiskToken
from ..contracts.settlement import (
    InvestorPayout,
    Position,
    ProRataRiskSettlement,
    SettlementModel,
    SettlementPlan,
)
from ..contracts.trading import Trade, TradeBook, TradeStatus


class Phase(str, Enum):
    SETUP = "setup"
    POLICYHOLDER_SIGNUP = "policyholder_signup"
    INVESTOR_SIGNUP = "investor_signup"
    ACTIVE = "active"
    SETTLED = "settled"


class ClaimStatus(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass
class Claim:
    claim_id: int
    policyholder: str
    username_hash: str
    details: Dict[str, Any]
    status: ClaimStatus
    amount_claimed: Decimal = Decimal(0)    # capped at the policy benefit
    benefit_paid: Decimal = Decimal(0)


@dataclass
class Event:
    name: str
    data: Dict[str, Any]


@dataclass
class SettlementReport:
    plan: SettlementPlan
    benefits_paid: Dict[str, Decimal]
    investor_payouts: Dict[str, InvestorPayout]
    reserve_used: Decimal
    returned_to_owner: Decimal
    benefit_scale: Decimal          # 1 unless the platform could not cover its share
    net_positions: Dict[str, Decimal] = field(default_factory=dict)


ClaimVerifier = Callable[[str, Dict[str, Any]], bool]


def hash_username(username: str) -> str:
    """Stand-in for the contract's ``bytes32 hashUsername``."""
    if not username or not username.strip():
        raise ValidationError("username cannot be empty")
    return "0x" + hashlib.sha256(username.strip().encode()).hexdigest()


class InsurancePlatform:
    def __init__(
        self,
        ledger: StablecoinLedger,
        owner: str,
        premium: Money,
        benefit: Money,
        *,
        address: str = "insurance-platform",
        settlement_model: Optional[SettlementModel] = None,
        claim_verifier: Optional[ClaimVerifier] = None,
    ) -> None:
        self.ledger = ledger
        self.owner = owner
        self.address = address
        self.premium = to_money(premium)
        self.benefit = to_money(benefit)
        if self.premium <= 0 or self.benefit <= 0:
            raise ValidationError("premium and benefit must be positive")

        self.settlement_model: SettlementModel = settlement_model or ProRataRiskSettlement()
        # Off-chain claim verification hook (report §4). Default: accept every claim.
        self.claim_verifier: ClaimVerifier = claim_verifier or (lambda addr, details: True)

        self.phase = Phase.SETUP
        self.tokens: Dict[str, RiskToken] = {}
        self.trades = TradeBook()
        self.claims: List[Claim] = []
        self.events: List[Event] = []

        # identity: username hash <-> address, separate role registries
        self._username_owner: Dict[str, str] = {}
        self._policyholders: Dict[str, str] = {}   # address -> username hash
        self._investors: Dict[str, str] = {}       # address -> username hash

        self.premiums_collected = Decimal(0)
        self.capital_collected = Decimal(0)
        self.interest_committed = Decimal(0)
        self.reserve = Decimal(0)
        self._cash_flows: Dict[str, Decimal] = defaultdict(Decimal)
        self.settlement: Optional[SettlementReport] = None

    # =====================================================================
    # Owner: configuration and phase transitions
    # =====================================================================
    def add_token(
        self,
        sender: str,
        token_id: str,
        interest_rate: Money,
        max_loss: Money,
        amount_per_stake: Money,
        name: str = "",
    ) -> RiskToken:
        """Create a tranche investors can buy stakes in."""
        self._only_owner(sender)
        self._require_phase(Phase.SETUP, Phase.POLICYHOLDER_SIGNUP)
        if token_id in self.tokens:
            raise ValidationError(f"token {token_id!r} already exists")
        token = RiskToken.create(token_id, interest_rate, max_loss, amount_per_stake, name)
        self.tokens[token_id] = token
        self._emit("TokenCreated", **token.describe())
        return token

    def fund_reserve(self, sender: str, amount: Money) -> None:
        """Owner deposits stablecoin used to cover losses beyond investors' max-loss."""
        self._only_owner(sender)
        self._require_phase(Phase.SETUP, Phase.POLICYHOLDER_SIGNUP,
                            Phase.INVESTOR_SIGNUP, Phase.ACTIVE)
        amount = to_money(amount)
        self._pull(sender, amount)
        self.reserve += amount
        self._emit("ReserveFunded", amount=amount, reserve=self.reserve)

    def open_policyholder_signup(self, sender: str) -> None:
        self._transition(sender, Phase.SETUP, Phase.POLICYHOLDER_SIGNUP)

    def open_investor_signup(self, sender: str) -> None:
        if not self._policyholders:
            raise PlatformError("no policyholders signed up")
        if not self.tokens:
            raise PlatformError("no risk tokens configured")
        self._transition(sender, Phase.POLICYHOLDER_SIGNUP, Phase.INVESTOR_SIGNUP)

    def start_term(self, sender: str) -> None:
        self._transition(sender, Phase.INVESTOR_SIGNUP, Phase.ACTIVE)

    # =====================================================================
    # Policyholders
    # =====================================================================
    def create_participant(self, sender: str, username: str) -> str:
        """Sign up as a policyholder by paying the premium (once per period)."""
        self._require_phase(Phase.POLICYHOLDER_SIGNUP)
        if sender in self._policyholders:
            raise ValidationError("address used")
        uname = self._claim_username(sender, username)
        self._pull(sender, self.premium)
        self._policyholders[sender] = uname
        self.premiums_collected += self.premium
        self._emit("NewParticipant", hash_username=uname, address=sender)
        return uname

    def file_claim(self, sender: str, details: Optional[Dict[str, Any]] = None,
                   amount: Optional[Money] = None) -> Claim:
        """File the single claim allowed per policy per term. Paid at settlement.

        ``amount`` is the loss; it is capped at the policy benefit. If omitted the
        full benefit is claimed (the report's fixed-benefit model).
        """
        if amount is not None and to_money(amount) <= 0:
            raise ValidationError("claim amount must be positive")
        self._require_phase(Phase.ACTIVE)
        if sender not in self._policyholders:
            raise PermissionDenied("only policyholders can file claims")
        if any(c.policyholder == sender for c in self.claims):
            raise ValidationError("a claim has already been filed for this policy")
        details = dict(details or {})
        approved = bool(self.claim_verifier(sender, details))
        claim = Claim(
            claim_id=len(self.claims) + 1,
            policyholder=sender,
            username_hash=self._policyholders[sender],
            details=details,
            status=ClaimStatus.APPROVED if approved else ClaimStatus.REJECTED,
            amount_claimed=self.benefit if amount is None else min(to_money(amount), self.benefit),
        )
        self.claims.append(claim)
        self._emit("ClaimFiled", claim_id=claim.claim_id, policyholder=sender,
                   status=claim.status.value)
        return claim

    # =====================================================================
    # Investors
    # =====================================================================
    def token_options(
        self,
        max_loss: Optional[Money] = None,
        min_interest: Optional[Money] = None,
    ) -> List[Dict[str, str]]:
        """Tokens an investor can choose from, filtered by their max-loss ratio.

        Results are ordered closest-to-the-investor's-limit first (the riskiest
        token they will accept, which also pays the most).
        """
        cap = to_money(max_loss) if max_loss is not None else None
        floor = to_money(min_interest) if min_interest is not None else None
        matches = [
            t for t in self.tokens.values()
            if (cap is None or t.max_loss <= cap)
            and (floor is None or t.interest_rate >= floor)
        ]
        matches.sort(key=lambda t: (-t.max_loss, -t.interest_rate))
        return [t.describe() for t in matches]

    def create_investor(self, sender: str, token_id: str, capital: Money, username: str) -> int:
        """Buy stakes in ``token_id`` with ``capital``. Call again to add tokens.

        Capital is used in whole stakes; any remainder is never pulled. Returns
        the number of stakes bought.
        """
        self._require_phase(Phase.INVESTOR_SIGNUP)
        token = self._token(token_id)
        uname = self._register_investor(sender, username)

        capital = to_money(capital)
        stakes = int(capital // token.amount_per_stake)
        if stakes < 1:
            raise ValidationError(f"minimum investment is {token.amount_per_stake}")
        used = stakes * token.amount_per_stake
        interest = used * token.interest_rate

        # Promised interest may not exceed the premiums collected.
        if self.interest_committed + interest > self.premiums_collected:
            raise PlatformError("not enough participants in pool")

        self._pull(sender, used)
        token.mint(sender, stakes)
        self.capital_collected += used
        self.interest_committed += interest
        self._emit("ChangeInvestor", token=token_id, hash_username=uname,
                   stakes=stakes, sign=True)
        return stakes

    # -- secondary market ---------------------------------------------------
    def open_trade(self, sender: str, token_id: str, stakes: int, price: Money) -> Trade:
        """Offer ``stakes`` of ``token_id`` for a total of ``price`` stablecoin."""
        self._require_phase(Phase.ACTIVE)
        token = self._token(token_id)
        if sender not in self._investors:
            raise PermissionDenied("only investors can sell stakes")
        price = to_money(price)
        if price <= 0:
            raise ValidationError("price must be positive")
        token.lock(sender, stakes)
        trade = self.trades.add(token_id, sender, stakes, price)
        self._emit("TradeOpened", trade_id=trade.trade_id, token=token_id,
                   seller=sender, stakes=stakes, price=price)
        return trade

    def execute_trade(self, sender: str, trade_id: int, username: Optional[str] = None) -> Trade:
        """Buy an open lot. The buyer must have approved ``price`` to the platform.

        A buyer who is not yet an investor can pass ``username`` to register.
        """
        self._require_phase(Phase.ACTIVE)
        trade = self._open_trade(trade_id)
        if sender == trade.seller:
            raise ValidationError("cannot buy your own offer")
        if sender not in self._investors:
            if username is None:
                raise PermissionDenied("register as an investor (pass username) to buy stakes")
            self._register_investor(sender, username)

        # Seller is paid immediately (report §2.4), via the platform's allowance.
        self.ledger.transfer_from(self.address, sender, trade.seller, trade.price)
        self._cash_flows[sender] -= trade.price
        self._cash_flows[trade.seller] += trade.price
        self.tokens[trade.token_id].transfer_locked(trade.seller, sender, trade.stakes)

        trade.status, trade.buyer = TradeStatus.EXECUTED, sender
        self._emit("TradeExecuted", trade_id=trade_id, seller=trade.seller,
                   buyer=sender, stakes=trade.stakes, price=trade.price)
        return trade

    def cancel_trade(self, sender: str, trade_id: int) -> Trade:
        self._require_phase(Phase.ACTIVE)
        trade = self._open_trade(trade_id)
        if sender != trade.seller:
            raise PermissionDenied("only the seller can cancel")
        self.tokens[trade.token_id].unlock(trade.seller, trade.stakes)
        trade.status = TradeStatus.CANCELLED
        self._emit("TradeCancelled", trade_id=trade_id)
        return trade

    # =====================================================================
    # Settlement
    # =====================================================================
    def settle(self, sender: str) -> SettlementReport:
        """End the term: pay benefits, return capital + interest net of losses,
        sweep what is left to the owner."""
        self._only_owner(sender)
        self._require_phase(Phase.ACTIVE)

        for trade in self.trades.open_trades():
            self.tokens[trade.token_id].unlock(trade.seller, trade.stakes)
            trade.status = TradeStatus.CANCELLED

        positions = self._positions()
        approved = [c for c in self.claims if c.status is ClaimStatus.APPROVED]
        benefits_due = sum((c.amount_claimed for c in approved), Decimal(0))
        plan = self.settlement_model.plan(self.premiums_collected, benefits_due, positions)

        # If the platform's reserve can't cover its share, benefits are scaled down.
        reserve_used = min(plan.platform_cover, self.reserve)
        unfunded = plan.platform_cover - reserve_used
        scale = Decimal(1)
        if unfunded > 0:
            scale = (benefits_due - unfunded) / benefits_due
            self._emit("BenefitsScaled", unfunded=unfunded, scale=scale)

        benefits_paid: Dict[str, Decimal] = {}
        for claim in approved:
            amount = round_down(claim.amount_claimed * scale)
            self.ledger.transfer(self.address, claim.policyholder, amount)
            claim.benefit_paid = amount
            benefits_paid[claim.policyholder] = amount
            self._cash_flows[claim.policyholder] += amount

        for addr, inv in plan.investors.items():
            self.ledger.transfer(self.address, addr, inv.payout)
            self._cash_flows[addr] += inv.payout

        leftover = self.ledger.balance_of(self.address)
        if leftover > 0:
            self.ledger.transfer(self.address, self.owner, leftover)
        self._cash_flows[self.owner] += leftover

        self.phase = Phase.SETTLED
        report = SettlementReport(
            plan=plan,
            benefits_paid=benefits_paid,
            investor_payouts=plan.investors,
            reserve_used=reserve_used,
            returned_to_owner=leftover,
            benefit_scale=scale,
            net_positions=dict(self._cash_flows),
        )
        self.settlement = report
        self._emit("Settled", benefits=sum(benefits_paid.values(), Decimal(0)),
                   investor_loss=plan.investor_loss, platform_cover=plan.platform_cover,
                   returned_to_owner=leftover)
        return report

    # =====================================================================
    # Views
    # =====================================================================
    def net_positions(self) -> Dict[str, Decimal]:
        """Net stablecoin gain/loss per address from everything on the platform."""
        return dict(self._cash_flows)

    def is_policyholder(self, address: str) -> bool:
        return address in self._policyholders

    def is_investor(self, address: str) -> bool:
        return address in self._investors

    def stakes_of(self, address: str) -> Dict[str, int]:
        return {tid: t.balance_of(address) for tid, t in self.tokens.items()
                if t.balance_of(address)}

    # =====================================================================
    # Internals
    # =====================================================================
    def _positions(self) -> List[Position]:
        out = []
        for tid, token in self.tokens.items():
            for addr, n in token.holders().items():
                capital = n * token.amount_per_stake
                out.append(Position(addr, tid, n, capital,
                                    capital * token.interest_rate,
                                    capital * token.max_loss))
        return out

    def _register_investor(self, sender: str, username: str) -> str:
        uname = hash_username(username)
        if sender in self._investors:
            if self._investors[sender] != uname:
                raise PermissionDenied("wrong username")
            return uname
        self._claim_username(sender, username)
        self._investors[sender] = uname
        return uname

    def _claim_username(self, sender: str, username: str) -> str:
        uname = hash_username(username)
        holder = self._username_owner.get(uname)
        if holder is not None and holder != sender:
            raise ValidationError("username taken")
        if sender in self._policyholders and self._policyholders[sender] != uname:
            raise ValidationError("address already registered under another username")
        if sender in self._investors and self._investors[sender] != uname:
            raise ValidationError("address already registered under another username")
        self._username_owner[uname] = sender
        return uname

    def _pull(self, sender: str, amount: Decimal) -> None:
        if amount <= 0:
            raise ValidationError("amount must be positive")
        if self.ledger.allowance(sender, self.address) < amount:
            raise InsufficientFunds(
                f"approve at least {amount} {self.ledger.symbol} to {self.address} first"
            )
        self.ledger.transfer_from(self.address, sender, self.address, amount)
        self._cash_flows[sender] -= amount

    def _token(self, token_id: str) -> RiskToken:
        if token_id not in self.tokens:
            raise ValidationError("token not valid")
        return self.tokens[token_id]

    def _open_trade(self, trade_id: int) -> Trade:
        trade = self.trades.get(trade_id)
        if trade is None or trade.status is not TradeStatus.OPEN:
            raise ValidationError("trade is not open")
        return trade

    def _transition(self, sender: str, frm: Phase, to: Phase) -> None:
        self._only_owner(sender)
        self._require_phase(frm)
        self.phase = to
        self._emit("PhaseChanged", frm=frm.value, to=to.value)

    def _only_owner(self, sender: str) -> None:
        if sender != self.owner:
            raise PermissionDenied("only the platform owner can do this")

    def _require_phase(self, *allowed: Phase) -> None:
        if self.phase not in allowed:
            raise PhaseError(f"currently closed (phase is {self.phase.value})")

    def _emit(self, event_name: str, /, **data: Any) -> None:
        self.events.append(Event(event_name, data))
