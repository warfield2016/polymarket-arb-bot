"""
Performance metrics tracking for the bot.
Tracks trades, PnL, win rate, latency, and other key metrics.
"""

import csv
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from collections import deque

from .logger import get_logger

logger = get_logger("metrics")


@dataclass
class TradeRecord:
    """Record of a single trade."""
    timestamp: datetime
    market_id: str
    side: str  # "BUY" or "SELL"
    token: str  # "YES" or "NO"
    size: float  # USDC amount
    price: float  # Execution price
    fair_value: float  # Calculated fair value at signal
    edge: float  # Difference between fair value and price
    latency_ms: float  # Time from signal to execution
    pnl: Optional[float] = None  # Realized PnL (set when position closes)
    is_paper: bool = True


@dataclass
class MetricsTracker:
    """Tracks and reports trading performance metrics."""
    
    trades: List[TradeRecord] = field(default_factory=list)
    daily_pnl: float = 0.0
    total_pnl: float = 0.0
    
    # Rolling windows for real-time stats
    _recent_latencies: deque = field(default_factory=lambda: deque(maxlen=100))
    _recent_edges: deque = field(default_factory=lambda: deque(maxlen=100))
    
    # Session tracking
    session_start: datetime = field(default_factory=datetime.now)
    trades_today: int = 0
    wins_today: int = 0
    
    def record_trade(self, trade: TradeRecord) -> None:
        """Record a new trade."""
        self.trades.append(trade)
        self.trades_today += 1
        self._recent_latencies.append(trade.latency_ms)
        self._recent_edges.append(abs(trade.edge))
        
        logger.info(
            f"TRADE | {trade.side} {trade.token} @ {trade.price:.4f} | "
            f"FV: {trade.fair_value:.4f} | Edge: {trade.edge:+.2%} | "
            f"Latency: {trade.latency_ms:.0f}ms | Paper: {trade.is_paper}"
        )
    
    def record_pnl(self, trade_index: int, pnl: float) -> None:
        """Record realized PnL for a closed position."""
        if 0 <= trade_index < len(self.trades):
            self.trades[trade_index].pnl = pnl
            self.daily_pnl += pnl
            self.total_pnl += pnl
            
            if pnl > 0:
                self.wins_today += 1
            
            logger.info(f"CLOSED | PnL: ${pnl:+.2f} | Daily: ${self.daily_pnl:+.2f}")
    
    @property
    def win_rate(self) -> float:
        """Calculate win rate from closed trades."""
        closed = [t for t in self.trades if t.pnl is not None]
        if not closed:
            return 0.0
        wins = sum(1 for t in closed if t.pnl > 0)
        return wins / len(closed)
    
    @property
    def avg_latency_ms(self) -> float:
        """Average latency from recent trades."""
        if not self._recent_latencies:
            return 0.0
        return sum(self._recent_latencies) / len(self._recent_latencies)
    
    @property
    def avg_edge(self) -> float:
        """Average edge captured from recent trades."""
        if not self._recent_edges:
            return 0.0
        return sum(self._recent_edges) / len(self._recent_edges)
    
    def get_summary(self) -> Dict:
        """Get summary statistics."""
        closed_trades = [t for t in self.trades if t.pnl is not None]
        
        return {
            "session_duration_mins": (datetime.now() - self.session_start).seconds / 60,
            "total_trades": len(self.trades),
            "closed_trades": len(closed_trades),
            "win_rate": f"{self.win_rate:.1%}",
            "daily_pnl": f"${self.daily_pnl:+.2f}",
            "total_pnl": f"${self.total_pnl:+.2f}",
            "avg_latency_ms": f"{self.avg_latency_ms:.0f}",
            "avg_edge": f"{self.avg_edge:.2%}",
        }
    
    def print_summary(self) -> None:
        """Print formatted summary to console."""
        summary = self.get_summary()
        logger.info("=" * 50)
        logger.info("PERFORMANCE SUMMARY")
        logger.info("=" * 50)
        for key, value in summary.items():
            logger.info(f"  {key}: {value}")
        logger.info("=" * 50)
    
    def export_to_csv(self, filepath: Path) -> None:
        """Export trade history to CSV."""
        with open(filepath, "w", newline="") as f:
            if not self.trades:
                return
            
            writer = csv.DictWriter(f, fieldnames=[
                "timestamp", "market_id", "side", "token", "size", 
                "price", "fair_value", "edge", "latency_ms", "pnl", "is_paper"
            ])
            writer.writeheader()
            
            for trade in self.trades:
                writer.writerow({
                    "timestamp": trade.timestamp.isoformat(),
                    "market_id": trade.market_id,
                    "side": trade.side,
                    "token": trade.token,
                    "size": trade.size,
                    "price": trade.price,
                    "fair_value": trade.fair_value,
                    "edge": trade.edge,
                    "latency_ms": trade.latency_ms,
                    "pnl": trade.pnl if trade.pnl else "",
                    "is_paper": trade.is_paper,
                })
        
        logger.info(f"Exported {len(self.trades)} trades to {filepath}")
    
    def reset_daily(self) -> None:
        """Reset daily counters (call at midnight)."""
        self.daily_pnl = 0.0
        self.trades_today = 0
        self.wins_today = 0
        logger.info("Daily metrics reset")
