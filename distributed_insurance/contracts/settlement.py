"""End-of-term distribution of benefits, interest and losses (report §2.1, §2.5).

Rule (reverse-engineered from the report's Figure 1, which it reproduces exactly):

1. The premium pool must fund every approved claim benefit plus the interest
   promised to investors.
2. If it can, nobody loses capital and the platform keeps the excess.
3. If it can't, the shortfall is charged to investors first, but each holder
   loses at most ``max_loss`` of their capital (their "risk"). The shortfall is
   shared in proportion to each holder's risk, so higher-max-loss tokens absorb
   more of it (and are paid a higher rate for doing so).
4. Anything beyond the investors' total risk is covered by the platform.

The report plans to move this computation off-chain behind an oracle. Here
that is the ``SettlementModel`` protocol: pass a different model to
``InsurancePlatform`` to change the allocation rule without touching the rest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Protocol

from ..core.money import CENT, round_down


@dataclass(frozen=True)
class Position:
    """One investor's holding of one token at the end of the term."""
    address: str
    token_id: str
    stakes: int
    capital: Decimal        # stakes * amount_per_stake
    interest: Decimal       # capital * interest_rate
    risk: Decimal           # capital * max_loss


@dataclass
class InvestorPayout:
    address: str
    capital: Decimal = Decimal(0)
    interest: Decimal = Decimal(0)
    loss: Decimal = Decimal(0)

    @property
    def payout(self) -> Decimal:
        return self.capital - self.loss + self.interest


@dataclass
class SettlementPlan:
    premiums: Decimal
    benefits_due: Decimal
    interest_due: Decimal
    shortfall: Decimal                       # benefits + interest - premiums, floored at 0
    investor_loss: Decimal                   # part of shortfall charged to investors
    platform_cover: Decimal                  # part of shortfall the platform must fund
    platform_surplus: Decimal                # premiums left over when there is no shortfall
    investors: Dict[str, InvestorPayout] = field(default_factory=dict)


class SettlementModel(Protocol):
    def plan(
        self, premiums: Decimal, benefits_due: Decimal, positions: List[Position]
    ) -> SettlementPlan: ...


class ProRataRiskSettlement:
    """Default model described in the module docstring."""

    def plan(
        self, premiums: Decimal, benefits_due: Decimal, positions: List[Position]
    ) -> SettlementPlan:
        interest_due = sum((p.interest for p in positions), Decimal(0))
        total_risk = sum((p.risk for p in positions), Decimal(0))
        gap = benefits_due + interest_due - premiums

        shortfall = max(gap, Decimal(0))
        investor_loss_target = min(shortfall, total_risk)

        losses = self._allocate(round_down(investor_loss_target), positions, total_risk)

        investors: Dict[str, InvestorPayout] = {}
        for p, loss in zip(positions, losses):
            inv = investors.setdefault(p.address, InvestorPayout(p.address))
            inv.capital += p.capital
            inv.interest += p.interest
            inv.loss += loss
        charged = sum(losses, Decimal(0))

        return SettlementPlan(
            premiums=premiums,
            benefits_due=benefits_due,
            interest_due=interest_due,
            shortfall=shortfall,
            investor_loss=charged,
            platform_cover=shortfall - charged,
            platform_surplus=max(-gap, Decimal(0)),
            investors=investors,
        )

    @staticmethod
    def _allocate(target: Decimal, positions: List[Position], total_risk: Decimal) -> List[Decimal]:
        """Split ``target`` pro rata to risk, in whole cents, summing exactly to
        ``target`` (largest-remainder method) and never exceeding a position's risk."""
        if target <= 0 or total_risk <= 0:
            return [Decimal(0)] * len(positions)
        exact = [target * p.risk / total_risk for p in positions]
        shares = [round_down(x) for x in exact]
        leftover_cents = int((target - sum(shares, Decimal(0))) / CENT)
        order = sorted(range(len(positions)), key=lambda i: exact[i] - shares[i], reverse=True)
        for i in order:
            if leftover_cents <= 0:
                break
            if shares[i] + CENT <= positions[i].risk:
                shares[i] += CENT
                leftover_cents -= 1
        return shares
