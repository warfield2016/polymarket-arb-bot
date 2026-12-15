"""
Fair value calculator for Up/Down binary options.

Uses a simplified probability model based on current price,
strike price, time to expiry, and realized volatility.
"""

import math
from dataclasses import dataclass, field
from typing import ClassVar, Dict, Optional, Tuple
from collections import deque
import time

import sys
sys.path.insert(0, str(__file__).rsplit("/", 2)[0])
from utils.logger import get_logger

logger = get_logger("fair_value")

SECONDS_PER_YEAR = 365.25 * 24 * 3600


@dataclass
class FairValueCalculator:
    """
    Calculates fair probability for Up/Down markets.
    
    Uses a normal distribution approximation based on:
    - Current price vs strike
    - Time to expiry
    - Recent realized volatility
    
    The probability P(price > strike at expiry) is approximated as:
    P = Φ((log(S/K) - σ²T/2) / (σ√T))
    
    Where:
    - S = current spot price
    - K = strike price  
    - T = time to expiry (in years)
    - σ = annualized volatility
    - Φ = standard normal CDF
    """
    
    VOL_WINDOW: ClassVar[int] = 300  # one-second samples, about 5 minutes
    MIN_VOL_SAMPLES: ClassVar[int] = 60
    DEFAULT_VOL: ClassVar[Dict[str, float]] = {"BTC": 0.50, "ETH": 0.70}
    
    _returns: Dict[str, deque] = field(default_factory=dict)
    _last_sample: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    
    def update_price(self, asset: str, price: float, now: Optional[float] = None) -> None:
        """Record a price. Returns are sampled at most once per second.

        The trade stream can deliver hundreds of prints per second, so using
        every print would make the volatility estimate depend on trade count.
        """
        now = time.time() if now is None else now
        last = self._last_sample.get(asset)
        if last is None:
            self._last_sample[asset] = (now, price)
            return
        elapsed = now - last[0]
        if elapsed >= 1.0:
            self._returns.setdefault(asset, deque(maxlen=self.VOL_WINDOW)).append(
                (math.log(price / last[1]), elapsed)
            )
            self._last_sample[asset] = (now, price)
    
    def get_volatility(self, asset: str) -> float:
        """Annualized realized volatility, or a default until enough samples exist."""
        samples = self._returns.get(asset, ())
        if len(samples) < self.MIN_VOL_SAMPLES:
            return self.DEFAULT_VOL.get(asset, 0.70)
        
        variance_per_second = sum(r * r for r, _ in samples) / sum(dt for _, dt in samples)
        annualized = math.sqrt(variance_per_second * SECONDS_PER_YEAR)
        return max(0.10, min(annualized, 3.0))
    
    def calculate_fair_value(
        self,
        asset: str,
        direction: str,
        current_price: float,
        strike_price: float,
        time_to_expiry_seconds: float,
    ) -> float:
        """
        Calculate fair probability for an Up/Down market.
        
        Args:
            asset: "BTC" or "ETH"
            direction: "UP" or "DOWN"
            current_price: Current spot price from CEX
            strike_price: Strike price of the binary option
            time_to_expiry_seconds: Seconds until market expires
        
        Returns:
            Fair probability (0 to 1)
        """
        if time_to_expiry_seconds <= 0:
            # Already expired - determine by price
            if direction == "UP":
                return 1.0 if current_price > strike_price else 0.0
            else:
                return 1.0 if current_price < strike_price else 0.0
        
        # Get volatility
        vol = self.get_volatility(asset)
        
        # Convert time to fraction of year
        T = time_to_expiry_seconds / SECONDS_PER_YEAR
        
        # Calculate d1 for Black-Scholes style probability
        # For a binary "above" option, P(S_T > K) = N(d2)
        # d2 = (ln(S/K) + (r - σ²/2)T) / (σ√T)
        # Assuming r ≈ 0 for short-term crypto
        
        try:
            ln_moneyness = math.log(current_price / strike_price)
            vol_sqrt_t = vol * math.sqrt(T)
            
            if vol_sqrt_t < 0.0001:
                # Near-zero variance - use simple comparison
                if direction == "UP":
                    return 1.0 if current_price > strike_price else 0.0
                else:
                    return 1.0 if current_price < strike_price else 0.0
            
            d2 = (ln_moneyness - 0.5 * vol * vol * T) / vol_sqrt_t
            
            # Standard normal CDF
            prob_above = self._normal_cdf(d2)
            
            # Return probability based on direction
            if direction == "UP":
                return prob_above
            else:  # DOWN
                return 1.0 - prob_above
                
        except (ValueError, ZeroDivisionError) as e:
            logger.warning(f"Fair value calc error: {e}")
            return 0.5
    
    def _normal_cdf(self, x: float) -> float:
        """
        Approximate standard normal CDF using error function.
        """
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
    
    def get_edge(
        self,
        market_price: float,
        fair_value: float,
        side: str,
    ) -> float:
        """
        Calculate edge (expected value) for a trade.
        
        Args:
            market_price: Current Polymarket price for YES token
            fair_value: Calculated fair probability
            side: "BUY" or "SELL"
        
        Returns:
            Edge as fraction (e.g., 0.05 = 5% edge)
        """
        if side == "BUY":
            # Buying YES: edge = fair_value - price
            return fair_value - market_price
        else:
            # Selling YES: edge = price - fair_value
            return market_price - fair_value
