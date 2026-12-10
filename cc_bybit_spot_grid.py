"""Paper-only Bybit-style BTC/USDT spot grid configuration and level math.

This module deliberately contains no exchange client and cannot place orders.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class SpotGridConfig:
    symbol: str = "BTCUSDT"
    lower_price: float = 62_000.0
    upper_price: float = 68_000.0
    grid_count: int = 5
    investment_usdt: float = 41.0
    stop_loss: float = 61_000.0
    take_profit: float = 68_100.0
    fee_rate: float = 0.001
    slippage_rate: float = 0.0002

    @property
    def spacing(self) -> float:
        return (self.upper_price - self.lower_price) / self.grid_count

    @property
    def levels(self) -> tuple[float, ...]:
        return tuple(self.lower_price + i * self.spacing
                     for i in range(self.grid_count + 1))

    @property
    def estimated_net_grid_return_pct(self) -> float:
        buy = (self.lower_price + self.upper_price) / 2 - self.spacing / 2
        sell = buy + self.spacing
        gross = sell / buy - 1
        round_trip_cost = 2 * (self.fee_rate + self.slippage_rate)
        return (gross - round_trip_cost) * 100

    def validate(self) -> None:
        if self.symbol != "BTCUSDT":
            raise ValueError("This paper grid is configured only for BTCUSDT")
        if not (0 < self.stop_loss < self.lower_price < self.upper_price < self.take_profit):
            raise ValueError("Expected stop-loss < lower < upper < take-profit")
        if self.grid_count != 5 or self.investment_usdt != 41.0:
            raise ValueError("Unexpected grid count or paper allocation")
        if self.spacing != 1_200:
            raise ValueError("Unexpected grid spacing")
        if self.fee_rate < 0 or self.slippage_rate < 0:
            raise ValueError("Fees and slippage cannot be negative")


DEFAULT_CONFIG = SpotGridConfig()
DEFAULT_CONFIG.validate()
