"""A minimal stablecoin ledger (stand-in for the USDT ERC-20 contract).

The report's contracts move USDT with ``transfer``/``transferFrom`` after the
owner grants an ``allowance``. This class reproduces those semantics in memory
so the platform logic can run and be tested without a blockchain.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Dict, Tuple

from .errors import InsufficientFunds, ValidationError
from .money import Money, to_money


class StablecoinLedger:
    """ERC-20-style balances and allowances, keyed by address string."""

    def __init__(self, symbol: str = "USDT") -> None:
        self.symbol = symbol
        self._balances: Dict[str, Decimal] = defaultdict(Decimal)
        self._allowances: Dict[Tuple[str, str], Decimal] = defaultdict(Decimal)
        self.total_supply = Decimal(0)

    # -- views -------------------------------------------------------------
    def balance_of(self, address: str) -> Decimal:
        return self._balances[address]

    def allowance(self, owner: str, spender: str) -> Decimal:
        return self._allowances[(owner, spender)]

    # -- mutations ---------------------------------------------------------
    def mint(self, to: str, amount: Money) -> None:
        """Faucet used by simulations and tests to fund wallets."""
        amount = self._positive(amount)
        self._balances[to] += amount
        self.total_supply += amount

    def approve(self, owner: str, spender: str, amount: Money) -> None:
        amount = to_money(amount)
        if amount < 0:
            raise ValidationError("allowance cannot be negative")
        self._allowances[(owner, spender)] = amount

    def transfer(self, sender: str, to: str, amount: Money) -> None:
        amount = self._positive(amount, allow_zero=True)
        if self._balances[sender] < amount:
            raise InsufficientFunds(
                f"{sender} has {self._balances[sender]} {self.symbol}, needs {amount}"
            )
        self._balances[sender] -= amount
        self._balances[to] += amount

    def transfer_from(self, spender: str, owner: str, to: str, amount: Money) -> None:
        amount = self._positive(amount, allow_zero=True)
        if self._allowances[(owner, spender)] < amount:
            raise InsufficientFunds(
                f"allowance from {owner} to {spender} is "
                f"{self._allowances[(owner, spender)]}, needs {amount}"
            )
        self.transfer(owner, to, amount)
        self._allowances[(owner, spender)] -= amount

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _positive(amount: Money, allow_zero: bool = False) -> Decimal:
        amount = to_money(amount)
        if amount < 0 or (amount == 0 and not allow_zero):
            raise ValidationError(f"invalid amount {amount}")
        return amount
