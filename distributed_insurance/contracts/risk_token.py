"""Risk tokens: the tranches investors buy stakes in.

In the report each token is its own ERC-20 contract exposing ``investorInterest``,
``stopLoss`` (the max-loss ratio) and ``_getAmountPerStake``. One stake of a
token costs ``amount_per_stake`` stablecoins of capital, earns
``interest_rate`` on that capital and can lose at most ``max_loss`` of it.
Higher ``max_loss`` should come with a higher ``interest_rate``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict

from ..core.errors import InsufficientFunds, ValidationError
from ..core.money import Money, to_money, to_rate


@dataclass
class RiskToken:
    token_id: str
    interest_rate: Decimal
    max_loss: Decimal
    amount_per_stake: Decimal
    name: str = ""
    _balances: Dict[str, int] = field(default_factory=lambda: defaultdict(int), repr=False)
    _locked: Dict[str, int] = field(default_factory=lambda: defaultdict(int), repr=False)

    @classmethod
    def create(
        cls,
        token_id: str,
        interest_rate: Money,
        max_loss: Money,
        amount_per_stake: Money,
        name: str = "",
    ) -> "RiskToken":
        per_stake = to_money(amount_per_stake)
        if per_stake <= 0:
            raise ValidationError("amount_per_stake must be positive")
        return cls(
            token_id=token_id,
            interest_rate=to_rate(interest_rate),
            max_loss=to_rate(max_loss),
            amount_per_stake=per_stake,
            name=name or token_id,
        )

    # -- derived quantities (per stake) -----------------------------------
    @property
    def interest_per_stake(self) -> Decimal:
        return self.amount_per_stake * self.interest_rate

    @property
    def risk_per_stake(self) -> Decimal:
        """Capital at risk per stake (the most one stake can lose)."""
        return self.amount_per_stake * self.max_loss

    # -- balances ---------------------------------------------------------
    @property
    def total_supply(self) -> int:
        return sum(self._balances.values())

    def balance_of(self, address: str) -> int:
        """Stakes owned, including any locked in an open sell order."""
        return self._balances[address]

    def available_of(self, address: str) -> int:
        """Stakes owned and free to sell."""
        return self._balances[address] - self._locked[address]

    def holders(self) -> Dict[str, int]:
        return {a: n for a, n in self._balances.items() if n > 0}

    def mint(self, to: str, stakes: int) -> None:
        self._check_count(stakes)
        self._balances[to] += stakes

    def lock(self, owner: str, stakes: int) -> None:
        self._check_count(stakes)
        if self.available_of(owner) < stakes:
            raise InsufficientFunds("requested sell size larger than stake size")
        self._locked[owner] += stakes

    def unlock(self, owner: str, stakes: int) -> None:
        self._locked[owner] -= stakes

    def transfer_locked(self, sender: str, to: str, stakes: int) -> None:
        self.unlock(sender, stakes)
        self._balances[sender] -= stakes
        self._balances[to] += stakes

    @staticmethod
    def _check_count(stakes: int) -> None:
        if not isinstance(stakes, int) or stakes <= 0:
            raise ValidationError("stake count must be a positive integer")

    def describe(self) -> Dict[str, str]:
        """What an investor sees when browsing token options."""
        return {
            "token_id": self.token_id,
            "name": self.name,
            "interest_rate": f"{self.interest_rate:.2%}",
            "max_loss": f"{self.max_loss:.2%}",
            "minimum_investment": str(self.amount_per_stake),
            "stakes_outstanding": str(self.total_supply),
        }
