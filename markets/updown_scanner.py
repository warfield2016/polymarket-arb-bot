"""
Scanner for BTC/ETH Up/Down markets on Polymarket.
Discovers and tracks active 15-minute binary options markets.
"""

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
import aiohttp

import sys
sys.path.insert(0, str(__file__).rsplit("/", 2)[0])
from utils.logger import get_logger
from config import settings

logger = get_logger("updown_scanner")

WINDOW_SECONDS = 15 * 60


def _as_list(value) -> list:
    """Accept either a list or a JSON-encoded list."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


@dataclass
class UpDownMarket:
    """Represents a BTC/ETH Up/Down market on Polymarket."""
    
    # Market identifiers
    market_id: str
    condition_id: str
    
    # Asset info
    asset: str  # "BTC" or "ETH"
    direction: str  # "UP" or "DOWN"
    
    # Strike/reference price
    strike_price: float
    
    # Token IDs for trading
    yes_token_id: str
    no_token_id: str
    
    # Timing
    start_time: datetime
    end_time: datetime
    
    # Current prices (updated by feed)
    yes_price: float = 0.5
    no_price: float = 0.5
    
    # Metadata
    title: str = ""
    slug: str = ""
    volume: float = 0.0
    fee_rate: float = 0.0
    fee_exponent: float = 1.0
    
    def taker_fee(self, price: float) -> float:
        """Taker fee per share: rate * (p * (1 - p)) ** exponent."""
        return self.fee_rate * (price * (1 - price)) ** self.fee_exponent
    
    @property
    def time_to_expiry_seconds(self) -> float:
        """Seconds until market expires."""
        now = datetime.now(timezone.utc)
        return (self.end_time - now).total_seconds()
    
    @property
    def time_to_expiry_minutes(self) -> float:
        """Minutes until market expires."""
        return self.time_to_expiry_seconds / 60
    
    @property
    def is_expired(self) -> bool:
        """Check if market has expired."""
        return self.time_to_expiry_seconds <= 0
    
    @property
    def is_tradeable(self) -> bool:
        """Check if market is within tradeable window."""
        tte = self.time_to_expiry_seconds
        return (
            settings.trading.min_time_to_expiry < tte < 
            settings.trading.max_time_to_expiry
        )


@dataclass 
class UpDownScanner:
    """
    Scans for and tracks active BTC/ETH Up/Down markets.
    
    Uses the Gamma API to discover markets and extract token IDs
    for trading via the CLOB API.
    """
    
    gamma_url: str = "https://gamma-api.polymarket.com"
    
    # Active markets by market_id
    markets: Dict[str, UpDownMarket] = field(default_factory=dict)
    
    # Scan state
    _last_scan: float = 0
    _scan_interval: float = 30.0  # Scan every 30 seconds
    
    async def scan(self) -> List[UpDownMarket]:
        """
        Scan for active BTC/ETH Up/Down markets.
        
        Returns list of active, tradeable markets.
        """
        logger.info("Scanning for Up/Down markets...")
        
        try:
            # Search for BTC and ETH up/down markets
            btc_markets = await self._search_markets("BTC")
            eth_markets = await self._search_markets("ETH")
            
            all_markets = btc_markets + eth_markets
            
            # Filter for tradeable markets
            tradeable = [m for m in all_markets if m.is_tradeable]
            
            # Update internal cache
            for market in all_markets:
                self.markets[market.market_id] = market
            
            # Clean expired markets
            self._clean_expired()
            
            logger.info(
                f"Found {len(all_markets)} Up/Down markets, "
                f"{len(tradeable)} tradeable"
            )
            
            self._last_scan = time.time()
            return tradeable
            
        except Exception as e:
            logger.error(f"Scan error: {e}")
            return []
    
    async def scan_if_stale(self) -> List[UpDownMarket]:
        """Scan only if interval has passed."""
        if time.time() - self._last_scan > self._scan_interval:
            return await self.scan()
        return self.get_tradeable_markets()
    
    def get_tradeable_markets(self) -> List[UpDownMarket]:
        """Get currently tradeable markets from cache."""
        return [m for m in self.markets.values() if m.is_tradeable]
    
    def get_market(self, market_id: str) -> Optional[UpDownMarket]:
        """Get a specific market by ID."""
        return self.markets.get(market_id)
    
    async def _search_markets(self, asset: str) -> List[UpDownMarket]:
        """Fetch the current and next 15-minute market for an asset.

        Slugs are deterministic: ``btc-updown-15m-<window start, unix seconds>``.
        """
        window = int(time.time()) // WINDOW_SECONDS * WINDOW_SECONDS
        markets: List[UpDownMarket] = []

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            for start in (window, window + WINDOW_SECONDS):
                slug = f"{asset.lower()}-updown-15m-{start}"
                try:
                    async with session.get(f"{self.gamma_url}/events", params={"slug": slug}) as resp:
                        if resp.status != 200:
                            logger.warning(f"{slug}: API returned {resp.status}")
                            continue
                        events = await resp.json()
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    logger.warning(f"{slug}: {e!r}")
                    continue

                for event in events:
                    for data in event.get("markets", []):
                        market = self.parse_market(data, asset, event)
                        if market:
                            markets.append(market)

        return markets

    @staticmethod
    def parse_market(data: dict, asset: str, event: dict) -> Optional[UpDownMarket]:
        """Build an UpDownMarket from a Gamma API market, or None if it is not usable yet."""
        # The opening price is published shortly after the window starts.
        strike = (event.get("eventMetadata") or {}).get("priceToBeat")
        if not strike:
            return None

        # Gamma returns these two lists as JSON-encoded strings.
        token_ids = _as_list(data.get("clobTokenIds"))
        outcomes = [str(o).lower() for o in _as_list(data.get("outcomes"))]
        if len(token_ids) != 2 or sorted(outcomes) != ["down", "up"]:
            return None

        end_time = _parse_time(data.get("endDate") or event.get("endDate"))
        start_time = _parse_time(data.get("eventStartTime") or event.get("startTime"))
        if end_time is None or start_time is None or end_time < datetime.now(timezone.utc):
            return None

        fees = data.get("feeSchedule") or {}
        return UpDownMarket(
            market_id=str(data.get("id", "")),
            condition_id=data.get("conditionId", ""),
            asset=asset.upper(),
            direction="UP",  # YES token = "Up" outcome
            strike_price=float(strike),
            yes_token_id=token_ids[outcomes.index("up")],
            no_token_id=token_ids[outcomes.index("down")],
            start_time=start_time,
            end_time=end_time,
            title=data.get("question", ""),
            slug=event.get("slug", ""),
            volume=float(data.get("volume") or 0),
            fee_rate=float(fees.get("rate") or 0) if data.get("feesEnabled") else 0.0,
            fee_exponent=float(fees.get("exponent") or 1),
        )

    def _clean_expired(self) -> None:
        """Remove expired markets from cache."""
        expired = [
            mid for mid, m in self.markets.items() 
            if m.is_expired
        ]
        for mid in expired:
            del self.markets[mid]
        
        if expired:
            logger.debug(f"Cleaned {len(expired)} expired markets")
