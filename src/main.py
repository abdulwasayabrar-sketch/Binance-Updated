"""Main trading bot orchestrator — latency-optimised build."""
import asyncio
import logging
import time
import sys
from pathlib import Path

# Add src to path
sys.path.insert(0, str(Path(__file__).parent))

from config_manager import ConfigManager
from binance_client import BinanceClient
from candle_tracker import CandleTracker
from market_scanner import MarketScanner
from entry_conditions import EntryConditions
from risk_manager import RiskManager
from state_manager import StateManager
from trade_manager import TradeManager
from trade_history import TradeHistory
import web_server

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('logs/bot.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


class TradingBot:
    """Main trading bot orchestrator."""

    def __init__(self):
        self.running = False
        self.config_manager = ConfigManager()

        # Initialize components
        self.binance_client = None
        self.candle_tracker = None
        self.market_scanner = None
        self.entry_conditions = None
        self.risk_manager = None
        self.state_manager = None
        self.trade_manager = None
        self.trade_history = TradeHistory()

        # ── LATENCY OPT: reduced from 2 s → 0.5 s ──────────────────
        self.scan_interval = 0.5

        # How often (in cycles) to re-scan top-gainers list.
        # At 0.5 s per cycle, 120 cycles ≈ 60 s — avoids hammering
        # get_ticker() every half-second.
        self._scan_cycle_interval = 120   # re-scan every ~60 s
        self._cycles_since_scan = 999     # force scan on first cycle

        self.monitored_symbols = []

        # ── LATENCY OPT: pre-fetched USDT balance cache ──────────────
        # Refreshed at the start of each scan cycle so it is ready the
        # instant a signal fires, avoiding a blocking balance fetch on
        # the hot path.
        self._cached_usdt_balance: float = 0.0
        self._balance_last_fetched: float = 0.0
        self._balance_cache_ttl: float = 4.0   # seconds

        # ── LATENCY OPT: sync_with_binance throttle ──────────────────
        # Only run a full Binance sync every N cycles during active
        # trade monitoring, not every single loop iteration.
        self._sync_cycle_interval = 20    # every ~10 s
        self._cycles_since_sync = 0

    # ────────────────────────────────────────────────────────────────
    def initialize(self):
        """Initialize all bot components."""
        try:
            api_key = self.config_manager['api_key']
            api_secret = self.config_manager['api_secret']

            if not api_key or not api_secret:
                raise ValueError("API key and secret must be configured")

            self.binance_client = BinanceClient(api_key, api_secret)
            self.binance_client.connect()

            self.candle_tracker = CandleTracker(self.binance_client)
            self.market_scanner = MarketScanner(self.binance_client)
            self.entry_conditions = EntryConditions(self.config_manager)
            self.risk_manager = RiskManager(self.config_manager)
            self.state_manager = StateManager(
                cooldown_minutes=self.config_manager['cooldown_minutes']
            )
            self.trade_manager = TradeManager(
                self.binance_client,
                self.risk_manager
            )

            logger.info("Bot initialized successfully")
            return True

        except Exception as e:
            logger.error(f"Error initializing bot: {e}")
            return False

    # ────────────────────────────────────────────────────────────────
    async def start(self):
        """Start the trading bot."""
        if self.running:
            logger.warning("Bot is already running")
            return

        if not self.initialize():
            await self.log_to_ui("❌ Failed to initialize bot. Check API credentials.", "error")
            return

        self.running = True
        logger.info("🚀 Trading bot started")
        await self.log_to_ui("🚀 Bot started and scanning markets...")

        asyncio.create_task(self.main_loop())

    # ────────────────────────────────────────────────────────────────
    async def stop(self):
        """Stop the trading bot and close any active trades."""
        self.running = False

        active_trade = self.trade_manager.get_active_trade()

        if active_trade:
            symbol = active_trade['symbol']
            logger.info(f"FORCE closing active trade {symbol} due to bot stop")
            await self.log_to_ui(f"🛑 Force closing active trade {symbol} (bot stopped)...")

            exit_details = self.trade_manager.force_exit_on_stop()

            if exit_details:
                self.trade_history.add_trade(exit_details)
                pnl_emoji = "📈" if exit_details['pnl_percent'] > 0 else "📉"
                await self.log_to_ui(
                    f"{pnl_emoji} Trade force-closed - PnL: {exit_details['pnl_percent']:+.2f}%"
                )
            else:
                logger.error(
                    f"Force sell failed for {symbol}. Clearing state to prevent lock."
                )
                await self.log_to_ui(
                    f"⚠️ Force sell failed for {symbol}. State cleared.", "error"
                )

            # HARD GUARANTEE — always clear state
            self.trade_manager.active_trade = None
            self.trade_manager.save_trade_state()
            self.state_manager.release_trade_lock()

        if self.binance_client:
            self.binance_client.disconnect()

        logger.info("⏹️ Trading bot stopped")
        await self.log_to_ui("⏹️ Bot stopped")

    # ────────────────────────────────────────────────────────────────
    async def main_loop(self):
        """Main bot execution loop."""
        while self.running:
            try:
                # ── Step 1: Re-scan top-gainers only every ~60 s ────────
                self._cycles_since_scan += 1
                if self._cycles_since_scan >= self._scan_cycle_interval:
                    await self.scan_markets()
                    self._cycles_since_scan = 0

                # ── Step 2: Update candle data for all symbols ───────────
                await self.update_candles()

                # ── Step 3: Pre-fetch USDT balance (ready for entry) ─────
                await self._refresh_balance_cache()

                # ── Step 4: Entry OR trade monitoring ────────────────────
                if not self.state_manager.is_trade_active():
                    await self.check_entry_signals()
                else:
                    await self.monitor_active_trade()

                # ── Step 5: Broadcast UI updates ─────────────────────────
                await self.broadcast_updates()

                await asyncio.sleep(self.scan_interval)

            except Exception as e:
                logger.error(f"Error in main loop: {e}")
                await self.log_to_ui(f"❌ Error: {str(e)}", "error")
                await asyncio.sleep(5)

    # ────────────────────────────────────────────────────────────────
    async def _refresh_balance_cache(self):
        """
        Pre-fetch and cache the USDT balance in the background so it is
        instantly available when a signal fires.  Only hits the API if the
        cache is stale (older than _balance_cache_ttl seconds).
        """
        now = time.monotonic()
        if now - self._balance_last_fetched < self._balance_cache_ttl:
            return  # Cache still fresh — skip

        if self.state_manager.is_trade_active():
            return  # No need to pre-fetch while in a trade

        try:
            balance = await asyncio.to_thread(
                self.binance_client.get_account_balance, 'USDT'
            )
            if balance is not None:
                self._cached_usdt_balance = balance
                self._balance_last_fetched = now
                logger.debug(f"[BALANCE CACHE] Refreshed: {balance:.2f} USDT")
        except Exception as e:
            logger.warning(f"[BALANCE CACHE] Failed to refresh: {e}")

    # ────────────────────────────────────────────────────────────────
    async def scan_markets(self):
        """Scan and update top gainers."""
        top_gainers_count = self.config_manager['top_gainers_count']
        scan_buffer = max(int(top_gainers_count * 1.5), top_gainers_count + 10)
        symbols = self.market_scanner.scan_top_gainers(count=scan_buffer)

        if symbols:
            self.monitored_symbols = symbols
            self.requested_count = top_gainers_count
            logger.debug(
                f"Scanned {len(symbols)} symbols "
                f"(requested: {top_gainers_count}, buffer: {scan_buffer})"
            )

    # ────────────────────────────────────────────────────────────────
    async def update_candles(self):
        """Update candle data for all monitored symbols concurrently."""
        interval = "1h"
        sem = asyncio.Semaphore(10)

        async def update_one(symbol):
            async with sem:
                await asyncio.to_thread(
                    self.candle_tracker.update_candles, symbol, interval
                )

        await asyncio.gather(*[update_one(s) for s in self.monitored_symbols])

    # ────────────────────────────────────────────────────────────────
    async def check_entry_signals(self):
        """Check for entry signals across monitored symbols."""
        for symbol in self.monitored_symbols:
            prev_candle = self.candle_tracker.get_previous_candle(symbol)
            current_candle = self.candle_tracker.get_current_candle(symbol)

            if not prev_candle or not current_candle:
                continue

            # Use price from kline data — no extra REST call needed here
            current_price = current_candle.get('price')
            if not current_price:
                continue

            elapsed_minutes = current_candle.get('elapsed_minutes')
            if elapsed_minutes is None or elapsed_minutes < 0 or elapsed_minutes > 60:
                continue

            result = self.entry_conditions.check_all_conditions(
                symbol=symbol,
                prev_candle_close=prev_candle.close_price,
                prev_candle_volume=prev_candle.volume,
                current_price=current_price,
                current_volume=current_candle['volume'],
                elapsed_minutes=elapsed_minutes,
                is_trade_active=self.state_manager.is_trade_active(),
                is_in_cooldown=self.state_manager.is_in_cooldown(symbol)
            )

            if result['signal']:
                # ── LATENCY OPT: timestamp the exact moment signal fired ──
                t_signal = time.perf_counter()
                logger.info(
                    f"[LATENCY] ① Signal generated for {symbol} "
                    f"@ perf_counter={t_signal:.4f}"
                )

                # Use cached kline price — skip redundant get_current_price() call
                # (saves ~100-200 ms on the hot path)
                await self.execute_entry(symbol, current_price, result['reason'], t_signal)
                break

    # ────────────────────────────────────────────────────────────────
    async def execute_entry(
        self, symbol: str, current_price: float, reason: str,
        t_signal: float = None
    ):
        """Execute entry trade with latency timestamps."""
        if t_signal is None:
            t_signal = time.perf_counter()

        logger.info(f"🔥 Entry signal: {symbol} @ {current_price} - {reason}")
        await self.log_to_ui(f"🔥 Entry signal detected: {symbol}")

        # Pass the pre-cached balance AND the signal timestamp into
        # execute_entry so it can avoid a redundant balance fetch.
        trade = self.trade_manager.execute_entry(
            symbol,
            current_price,
            t_signal=t_signal,
            cached_usdt_balance=self._cached_usdt_balance
        )

        if trade:
            self.state_manager.set_trade_active(symbol)
            self.state_manager.add_cooldown(symbol)
            # Invalidate balance cache — balance has changed
            self._balance_last_fetched = 0.0

            await self.log_to_ui(f"✅ BUY executed @ {trade['entry_price']}")
            await self.log_to_ui(
                f"🛡️ SL: {trade['stop_loss']:.8f} | TP trigger: {trade['tp_trigger']:.8f}"
            )
        else:
            error_msg = f"❌ Failed to execute entry for {symbol}"
            try:
                usdt_balance = (
                    self.trade_manager.client.get_account_balance('USDT')
                    if self.trade_manager.client else None
                )
                if usdt_balance is None:
                    error_msg += " - Failed to fetch balance (connection/rate limit)"
                elif usdt_balance < 10:
                    error_msg += (
                        f" - Insufficient balance: {usdt_balance:.2f} USDT "
                        f"(minimum 10 USDT required)"
                    )
                else:
                    error_msg += f" - Order placement failed (balance: {usdt_balance:.2f} USDT)"
            except Exception as e:
                error_msg += f" - Error checking balance: {type(e).__name__}"
            await self.log_to_ui(error_msg, "error")
            logger.error(f"Trade execution failed for {symbol}. Entry price: {current_price}")

    # ────────────────────────────────────────────────────────────────
    async def monitor_active_trade(self):
        """Monitor and update active trade."""
        trade = self.trade_manager.get_active_trade()

        if not trade:
            if self.state_manager.is_trade_active():
                logger.warning("Active trade missing but lock exists. Releasing lock.")
                self.state_manager.release_trade_lock()
            return

        symbol = trade['symbol']

        # ── LATENCY OPT: only sync with Binance every ~10 s, not every cycle ──
        self._cycles_since_sync += 1
        if self._cycles_since_sync >= self._sync_cycle_interval:
            self._cycles_since_sync = 0
            if not self.trade_manager.sync_with_binance():
                logger.info(
                    f"Trade {symbol} was closed manually, clearing from bot state"
                )
                await self.log_to_ui(
                    f"ℹ️ Trade {symbol} was closed manually, state cleared"
                )
                self.state_manager.release_trade_lock()
                return

        # ── LATENCY OPT: use cached kline price — no extra REST call ──────────
        current_candle = self.candle_tracker.get_current_candle(symbol)
        if current_candle and current_candle.get('price'):
            current_price = current_candle['price']
        else:
            # Fallback to REST only if kline cache is empty
            current_price = self.binance_client.get_current_price(symbol)

        if not current_price:
            return

        exit_result = self.trade_manager.update_trade_status(current_price)

        if exit_result and exit_result['should_exit']:
            exit_details = exit_result['reason']

            if exit_details:
                self.trade_history.add_trade(exit_details)
                self.state_manager.release_trade_lock()

                pnl_emoji = "📈" if exit_details['pnl_percent'] > 0 else "📉"
                await self.log_to_ui(
                    f"{pnl_emoji} Trade closed - PnL: {exit_details['pnl_percent']:+.2f}%"
                )

    # ────────────────────────────────────────────────────────────────
    async def execute_exit(self, reason: str):
        """Execute exit trade."""
        logger.info(f"🔚 Exit signal: {reason}")
        await self.log_to_ui(f"🔚 Exit signal: {reason}")

        exit_details = self.trade_manager.execute_exit(reason)

        if exit_details:
            active_trade = self.trade_manager.get_active_trade()
            entry_time = active_trade.get('entry_time') if active_trade else None
            if entry_time:
                exit_details['entry_time'] = entry_time
            else:
                from datetime import datetime
                exit_details['entry_time'] = datetime.now().isoformat()
                logger.warning(
                    f"Entry time not found for {exit_details.get('symbol', 'unknown')}, "
                    f"using current time"
                )

            self.trade_history.add_trade(exit_details)
            logger.info(
                f"Trade history updated: {len(self.trade_history.get_all_trades())} total trades"
            )
            self.state_manager.release_trade_lock()

            pnl_emoji = "📈" if exit_details['pnl_percent'] > 0 else "📉"
            await self.log_to_ui(
                f"{pnl_emoji} Trade closed - PnL: {exit_details['pnl_percent']:+.2f}%"
            )

    # ────────────────────────────────────────────────────────────────
    async def broadcast_updates(self):
        """Broadcast updates to web UI."""
        market_data = []
        requested_count = getattr(
            self, 'requested_count', self.config_manager['top_gainers_count']
        )

        for symbol in self.monitored_symbols:
            if len(market_data) >= requested_count:
                break

            prev_candle = self.candle_tracker.get_previous_candle(symbol)
            current_candle = self.candle_tracker.get_current_candle(symbol)
            # ── LATENCY OPT: use cached kline price, no REST call per symbol ──
            current_price = current_candle.get('price') if current_candle else None

            elapsed_minutes = current_candle.get('elapsed_minutes') if current_candle else None

            if elapsed_minutes is None or elapsed_minutes < 0 or elapsed_minutes > 60:
                continue

            if prev_candle and current_candle and current_price:
                result = self.entry_conditions.check_all_conditions(
                    symbol=symbol,
                    prev_candle_close=prev_candle.close_price,
                    prev_candle_volume=prev_candle.volume,
                    current_price=current_price,
                    current_volume=current_candle['volume'],
                    elapsed_minutes=elapsed_minutes,
                    is_trade_active=self.state_manager.is_trade_active(),
                    is_in_cooldown=self.state_manager.is_in_cooldown(symbol)
                )

                market_data.append({
                    'symbol': symbol,
                    'price': current_price,
                    'prev_close_price': prev_candle.close_price,
                    'current_volume': current_candle['volume'],
                    'prev_volume': prev_candle.volume,
                    'elapsed_minutes': elapsed_minutes,
                    'status': result['status']
                })
            else:
                if elapsed_minutes is not None and 0 <= elapsed_minutes <= 60:
                    market_data.append({
                        'symbol': symbol,
                        'price': current_price if current_price else 0.0,
                        'prev_close_price': prev_candle.close_price if prev_candle else 0.0,
                        'current_volume': current_candle['volume'] if current_candle else 0.0,
                        'prev_volume': prev_candle.volume if prev_candle else 0.0,
                        'elapsed_minutes': elapsed_minutes,
                        'status': 'LOADING'
                    })

        market_data = market_data[:requested_count]

        await web_server.broadcast_message({
            'type': 'market_update',
            'markets': market_data,
            'filtered_count': len(market_data),
            'total_scanned': len(self.monitored_symbols),
            'requested_count': requested_count
        })

        # ── LATENCY OPT: no sync_with_binance() here — only update display ──
        # Balance sync is handled on a throttled schedule in monitor_active_trade().
        active_trade = self.trade_manager.get_active_trade()

        if active_trade:
            symbol = active_trade['symbol']
            # Use cached kline price for display — no REST call
            current_candle = self.candle_tracker.get_current_candle(symbol)
            current_price = (
                current_candle.get('price')
                if current_candle else None
            )
            if current_price:
                active_trade = dict(active_trade)  # shallow copy — don't mutate original
                active_trade['usdt_amount'] = active_trade.get('quantity', 0) * current_price

        await web_server.broadcast_message({
            'type': 'trade_update',
            'trade': active_trade
        })

        await web_server.broadcast_message({
            'type': 'history_update',
            'history': self.trade_history.get_all_trades()
        })

    # ────────────────────────────────────────────────────────────────
    async def log_to_ui(self, message: str, level: str = "info"):
        """Send log message to UI."""
        await web_server.broadcast_message({
            'type': 'log',
            'message': message,
            'level': level
        })

    # ────────────────────────────────────────────────────────────────
    def reload_config(self):
        """Reload configuration."""
        self.config_manager.load()
        self.state_manager.update_cooldown_duration(
            self.config_manager['cooldown_minutes']
        )
        logger.info("Configuration reloaded")


# ─────────────────────────────────────────────────────────────────────────────
async def run_server():
    """Run the FastAPI server."""
    import uvicorn
    config = uvicorn.Config(
        web_server.app,
        host="0.0.0.0",
        port=8001,
        log_level="info"
    )
    server = uvicorn.Server(config)
    await server.serve()


async def main():
    """Main entry point."""
    bot = TradingBot()
    web_server.set_bot_instance(bot)
    logger.info("Starting web server on http://localhost:8000")
    await run_server()


if __name__ == "__main__":
    asyncio.run(main())