"""
Position tracker for managing open positions and PnL.

Tracks entry prices, current values, and handles position exits.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Optional
import time

import sys
sys.path.insert(0, str(__file__).rsplit("/", 2)[0])
from utils.logger import get_logger
from config import settings
from markets.updown_scanner import UpDownMarket

logger = get_logger("position_tracker")


class PositionStatus(Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    EXPIRED = "EXPIRED"


@dataclass
class Position:
    """Represents an open or closed position."""
    
    # Identifiers
    position_id: str
    market_id: str
    token_id: str
    token_type: str  # "YES" or "NO"
    
    # Entry details
    entry_time: datetime
    entry_price: float
    size_usdc: float
    shares: float
    
    # Market info
    asset: str
    direction: str
    strike_price: float
    expiry_time: datetime
    
    # Current state
    status: PositionStatus = PositionStatus.OPEN
    current_price: float = 0.0
    
    # Exit details (when closed)
    exit_time: Optional[datetime] = None
    exit_price: Optional[float] = None
    realized_pnl: Optional[float] = None
    
    # Flags
    is_paper: bool = True
    
    @property
    def unrealized_pnl(self) -> float:
        """Calculate unrealized PnL based on current price."""
        if self.status != PositionStatus.OPEN:
            return 0.0
        return (self.current_price - self.entry_price) * self.shares
    
    @property
    def unrealized_pnl_percent(self) -> float:
        """Unrealized PnL as percentage of entry cost."""
        if self.size_usdc == 0:
            return 0.0
        return self.unrealized_pnl / self.size_usdc
    
    @property
    def time_to_expiry_seconds(self) -> float:
        """Seconds until position expires."""
        now = datetime.now(timezone.utc)
        return (self.expiry_time - now).total_seconds()
    
    def update_price(self, price: float) -> None:
        """Update current market price."""
        self.current_price = price
    
    def close(self, exit_price: float, realized_pnl: float) -> None:
        """Mark position as closed with final PnL."""
        self.status = PositionStatus.CLOSED
        self.exit_time = datetime.now(timezone.utc)
        self.exit_price = exit_price
        self.realized_pnl = realized_pnl
    
    def expire(self, outcome_value: float) -> None:
        """Mark position as expired with settlement value."""
        self.status = PositionStatus.EXPIRED
        self.exit_time = datetime.now(timezone.utc)
        self.exit_price = outcome_value  # 1.0 if won, 0.0 if lost
        self.realized_pnl = (outcome_value - self.entry_price) * self.shares


@dataclass
class PositionTracker:
    """
    Tracks all open and closed positions.
    
    Monitors position values, handles auto-exit logic,
    and enforces position limits.
    """
    
    # All positions by position_id
    positions: Dict[str, Position] = field(default_factory=dict)
    
    # Position counter for ID generation
    _position_count: int = 0
    
    # Configuration
    max_concurrent: int = field(
        default_factory=lambda: settings.trading.max_concurrent_positions
    )
    daily_loss_limit: float = field(
        default_factory=lambda: settings.trading.daily_loss_limit
    )
    
    # Daily tracking
    daily_pnl: float = 0.0
    daily_closed: int = 0
    
    # Circuit breaker
    _circuit_breaker_triggered: bool = False
    
    def add_position(
        self,
        market: UpDownMarket,
        token_id: str,
        token_type: str,
        entry_price: float,
        size_usdc: float,
        is_paper: bool = True,
    ) -> Optional[Position]:
        """
        Add a new position.
        
        Returns None if position limit reached or circuit breaker triggered.
        """
        if self._circuit_breaker_triggered:
            logger.warning("Circuit breaker active - rejecting new position")
            return None
        
        if self.open_position_count >= self.max_concurrent:
            logger.warning(
                f"Max positions ({self.max_concurrent}) reached - rejecting"
            )
            return None
        
        self._position_count += 1
        position_id = f"pos-{self._position_count}"
        
        shares = size_usdc / entry_price
        
        position = Position(
            position_id=position_id,
            market_id=market.market_id,
            token_id=token_id,
            token_type=token_type,
            entry_time=datetime.now(timezone.utc),
            entry_price=entry_price,
            size_usdc=size_usdc,
            shares=shares,
            asset=market.asset,
            direction=market.direction,
            strike_price=market.strike_price,
            expiry_time=market.end_time,
            current_price=entry_price,
            is_paper=is_paper,
        )
        
        self.positions[position_id] = position
        
        logger.info(
            f"POSITION OPENED | {position_id} | "
            f"{market.asset} {market.direction} {token_type} | "
            f"Entry: {entry_price:.3f} | Shares: {shares:.2f}"
        )
        
        return position
    
    def close_position(
        self,
        position_id: str,
        exit_price: float,
    ) -> Optional[float]:
        """
        Close a position and calculate realized PnL.
        
        Returns realized PnL or None if position not found.
        """
        position = self.positions.get(position_id)
        if not position or position.status != PositionStatus.OPEN:
            return None
        
        realized_pnl = (exit_price - position.entry_price) * position.shares
        position.close(exit_price, realized_pnl)
        
        # Update daily tracking
        self.daily_pnl += realized_pnl
        self.daily_closed += 1
        
        logger.info(
            f"POSITION CLOSED | {position_id} | "
            f"Exit: {exit_price:.3f} | PnL: ${realized_pnl:+.2f}"
        )
        
        # Check circuit breaker
        if self.daily_pnl <= -self.daily_loss_limit:
            self._trigger_circuit_breaker()
        
        return realized_pnl
    
    def expire_position(
        self,
        position_id: str,
        won: bool,
    ) -> Optional[float]:
        """
        Handle position expiration.
        
        Args:
            position_id: Position to expire
            won: True if the position's outcome was correct
        
        Returns realized PnL or None if position not found.
        """
        position = self.positions.get(position_id)
        if not position or position.status != PositionStatus.OPEN:
            return None
        
        # Settlement value: 1.0 if won, 0.0 if lost
        outcome_value = 1.0 if won else 0.0
        position.expire(outcome_value)
        
        # Update daily tracking
        self.daily_pnl += position.realized_pnl
        self.daily_closed += 1
        
        logger.info(
            f"POSITION EXPIRED | {position_id} | "
            f"{'WON' if won else 'LOST'} | PnL: ${position.realized_pnl:+.2f}"
        )
        
        # Check circuit breaker
        if self.daily_pnl <= -self.daily_loss_limit:
            self._trigger_circuit_breaker()
        
        return position.realized_pnl
    
    def update_price(self, token_id: str, price: float) -> None:
        """Update price for all positions with given token."""
        for position in self.positions.values():
            if position.token_id == token_id and position.status == PositionStatus.OPEN:
                position.update_price(price)
    
    def get_open_positions(self) -> List[Position]:
        """Get all open positions."""
        return [p for p in self.positions.values() if p.status == PositionStatus.OPEN]
    
    def get_expiring_positions(self, threshold_seconds: float = 30) -> List[Position]:
        """Get positions expiring within threshold."""
        return [
            p for p in self.get_open_positions()
            if p.time_to_expiry_seconds <= threshold_seconds
        ]
    
    @property
    def open_position_count(self) -> int:
        """Count of open positions."""
        return len(self.get_open_positions())
    
    @property
    def total_unrealized_pnl(self) -> float:
        """Sum of all unrealized PnL."""
        return sum(p.unrealized_pnl for p in self.get_open_positions())
    
    @property
    def is_trading_allowed(self) -> bool:
        """Check if new positions are allowed."""
        return (
            not self._circuit_breaker_triggered and
            self.open_position_count < self.max_concurrent
        )
    
    def _trigger_circuit_breaker(self) -> None:
        """Trigger circuit breaker to stop trading."""
        self._circuit_breaker_triggered = True
        logger.critical(
            f"CIRCUIT BREAKER TRIGGERED | "
            f"Daily loss: ${self.daily_pnl:.2f} exceeds limit ${self.daily_loss_limit:.2f}"
        )
    
    def reset_daily(self) -> None:
        """Reset daily counters (call at midnight)."""
        self.daily_pnl = 0.0
        self.daily_closed = 0
        self._circuit_breaker_triggered = False
        logger.info("Daily position counters reset")
    
    def get_summary(self) -> Dict:
        """Get position summary stats."""
        open_positions = self.get_open_positions()
        closed_positions = [
            p for p in self.positions.values() 
            if p.status != PositionStatus.OPEN
        ]
        
        total_realized = sum(
            p.realized_pnl for p in closed_positions 
            if p.realized_pnl is not None
        )
        
        wins = sum(
            1 for p in closed_positions 
            if p.realized_pnl and p.realized_pnl > 0
        )
        
        return {
            "open_positions": len(open_positions),
            "closed_positions": len(closed_positions),
            "total_positions": len(self.positions),
            "unrealized_pnl": f"${self.total_unrealized_pnl:+.2f}",
            "daily_pnl": f"${self.daily_pnl:+.2f}",
            "total_realized_pnl": f"${total_realized:+.2f}",
            "win_count": wins,
            "circuit_breaker": self._circuit_breaker_triggered,
        }
