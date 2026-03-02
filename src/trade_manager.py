"""Trade manager for executing and managing trades — latency-optimised build."""
import time
import json
import logging
from typing import Dict, Optional
from datetime import datetime
from pathlib import Path
from decimal import Decimal, ROUND_DOWN


logger = logging.getLogger(__name__)


class TradeManager:
    """Manages trade execution and position tracking."""

    def __init__(
        self,
        binance_client,
        risk_manager,
        trade_state_file: str = "logs/active_trade.json"
    ):
        self.client = binance_client
        self.risk_manager = risk_manager
        self.active_trade: Optional[Dict] = None
        self.trade_state_file = Path(trade_state_file)

        # ── LATENCY OPT: symbol-info cache ───────────────────────────────
        # get_symbol_info() is called on every exit in the original code.
        # We cache it per-symbol so exit orders never wait for this REST call.
        self._symbol_info_cache: Dict[str, Dict] = {}

        self.load_trade_state()

    # ────────────────────────────────────────────────────────────────
    def _quantize_qty(self, qty, step):
        q = Decimal(str(qty))
        s = Decimal(str(step))
        return float((q // s) * s)

    # ────────────────────────────────────────────────────────────────
    def _get_lot_size(self, symbol: str) -> tuple:
        """
        Return (step_size, min_qty) for a symbol.

        LATENCY OPT: Results are cached in _symbol_info_cache so subsequent
        calls (e.g., during exit) do NOT make a REST call.
        """
        if symbol in self._symbol_info_cache:
            cached = self._symbol_info_cache[symbol]
            return cached['step_size'], cached['min_qty']

        info = self.client.get_symbol_info(symbol)
        step_size = 1.0
        min_qty = 0.0

        if info:
            for f in info.get('filters', []):
                if f.get('filterType') == 'LOT_SIZE':
                    step_size = float(f.get('stepSize', 1))
                    min_qty = float(f.get('minQty', 0))
                    break

        self._symbol_info_cache[symbol] = {
            'step_size': step_size,
            'min_qty': min_qty
        }
        logger.debug(
            f"[SYMBOL CACHE] Cached LOT_SIZE for {symbol}: "
            f"step={step_size}, min_qty={min_qty}"
        )
        return step_size, min_qty

    # ────────────────────────────────────────────────────────────────
    def execute_entry(
        self,
        symbol: str,
        entry_price: float,
        t_signal: float = None,
        cached_usdt_balance: float = None
    ) -> Optional[Dict]:
        """
        Execute market buy order with entire spot balance.

        LATENCY OPT parameters
        ----------------------
        t_signal : float
            perf_counter value from the moment the signal was generated.
            Used purely for latency logging — pass None to skip.
        cached_usdt_balance : float
            Pre-fetched USDT balance from the background cache in main.py.
            If provided AND > 10 USDT, the live balance fetch is SKIPPED,
            saving ~150-300 ms on the hot path.
        """
        _t0 = t_signal if t_signal is not None else time.perf_counter()

        try:
            # ── Step 1: balance ─────────────────────────────────────────────
            # Use pre-fetched cached balance if it looks valid; otherwise
            # fall back to a live API call.
            if cached_usdt_balance is not None and cached_usdt_balance >= 10:
                usdt_balance = cached_usdt_balance
                logger.info(
                    f"[LATENCY] Using cached USDT balance: {usdt_balance:.2f} "
                    f"(saved balance REST call)"
                )
            else:
                usdt_balance = self.client.get_account_balance('USDT')

                if usdt_balance is None:
                    logger.error(
                        "Failed to fetch USDT balance from Binance API — "
                        "check connection and API credentials"
                    )
                    return None

            _t_balance = time.perf_counter()
            logger.info(
                f"[LATENCY] ② Balance ready: {(_t_balance - _t0)*1000:.1f} ms "
                f"(from signal)"
            )

            if usdt_balance < 10:
                logger.error(
                    f"Insufficient balance: {usdt_balance:.2f} USDT "
                    f"(minimum 10 USDT required)"
                )
                return None

            # ── Step 2: pre-fetch symbol info BEFORE placing order ──────────
            # This is done here (at entry) rather than at exit so that the
            # cache is already warm when we need it for the sell.
            step_size, min_qty = self._get_lot_size(symbol)
            logger.debug(
                f"[SYMBOL CACHE] LOT_SIZE ready for {symbol} before order "
                f"(step={step_size}, min_qty={min_qty})"
            )

            # ── Step 3: place order ──────────────────────────────────────────
            logger.info(f"Executing buy order for {symbol} with {usdt_balance:.2f} USDT")

            order = self.client.place_market_buy(
                symbol=symbol,
                quote_amount=usdt_balance
            )

            _t_response = time.perf_counter()
            logger.info(
                f"[LATENCY] ③ Exchange responded: {(_t_response - _t_balance)*1000:.1f} ms"
            )

            if not order:
                logger.error(f"Failed to place order for {symbol} — order returned None")
                return None

            if 'executedQty' not in order or float(order.get('executedQty', 0)) == 0:
                logger.error(
                    f"Order for {symbol} was not filled — "
                    f"executedQty: {order.get('executedQty', 'N/A')}"
                )
                return None

            # ── Step 4: parse fill ────────────────────────────────────────────
            filled_qty = float(order['executedQty'])
            filled_price = (
                float(order['fills'][0]['price']) if order['fills'] else entry_price
            )
            usdt_amount = filled_price * filled_qty

            stop_loss = self.risk_manager.calculate_stop_loss(filled_price)
            tp_trigger = self.risk_manager.calculate_take_profit_trigger(filled_price)

            trade = {
                'symbol': symbol,
                'entry_price': filled_price,
                'entry_time': datetime.now().isoformat(),
                'quantity': filled_qty,
                'usdt_amount': usdt_amount,
                'stop_loss': stop_loss,
                'tp_trigger': tp_trigger,
                'trailing_stop': None,
                'highest_price': filled_price,
                'current_price': filled_price,
                'trailing_active': False,
                'state': 'ACTIVE',
                'pnl_percent': 0.0,
                'entry_timestamp': time.time(),
                # ── LATENCY OPT: store cached lot-size so exit needs no REST ──
                'step_size': step_size,
                'min_qty': min_qty,
            }

            _t_confirmed = time.perf_counter()
            logger.info(
                f"[LATENCY] ④ Fill confirmed & trade record created: "
                f"{(_t_confirmed - _t_response)*1000:.1f} ms"
            )
            logger.info(
                f"[LATENCY] ─── TOTAL signal→fill: "
                f"{(_t_confirmed - _t0)*1000:.1f} ms ───"
            )

            self.active_trade = trade
            self.save_trade_state()
            logger.info(f"Trade opened: {symbol} @ {filled_price}")
            return trade

        except Exception as e:
            logger.error(f"Error executing entry for {symbol}: {e}")
            return None

    # ────────────────────────────────────────────────────────────────
    def execute_exit(self, reason: str) -> Optional[Dict]:
        """
        Execute market sell order to close position.

        LATENCY OPT: LOT_SIZE values are read from the trade dict (stored at
        entry time) instead of calling get_symbol_info() — saves ~150-300 ms.
        """
        if not self.active_trade:
            logger.warning("No active trade to exit")
            return None

        try:
            symbol = self.active_trade['symbol']
            base_asset = symbol.replace('USDT', '')

            if not self.client or not self.client.connected:
                logger.error("Cannot execute exit: Binance client not connected")
                return None

            # Get actual on-exchange balance (required for correct sell qty)
            actual_balance = self.client.get_account_balance(base_asset)

            if actual_balance is None:
                logger.error(
                    f"Failed to fetch {base_asset} balance — cannot execute exit"
                )
                return None

            if actual_balance <= 0:
                logger.error(f"Zero or negative balance for {symbol}: {actual_balance}")
                return None

            # ── LATENCY OPT: read LOT_SIZE from trade dict — NO REST call ────
            step_size = self.active_trade.get('step_size')
            min_qty_stored = self.active_trade.get('min_qty')

            if step_size is not None and min_qty_stored is not None:
                # Cache hit — use stored values
                logger.debug(
                    f"[LATENCY] LOT_SIZE from trade dict (no REST): "
                    f"step={step_size}, min_qty={min_qty_stored}"
                )
            else:
                # Fallback: values missing (old trade restored from file)
                logger.debug(
                    f"[LATENCY] LOT_SIZE not in trade dict, fetching from API"
                )
                step_size, min_qty_stored = self._get_lot_size(symbol)

            rounded_quantity = self._quantize_qty(actual_balance, step_size)

            if rounded_quantity < min_qty_stored:
                logger.warning(
                    f"Rounded quantity {rounded_quantity} for {symbol} is below "
                    f"minimum {min_qty_stored}. Original balance: {actual_balance}, "
                    f"step size: {step_size}"
                )
                if actual_balance < min_qty_stored:
                    logger.error(
                        f"Balance {actual_balance} for {symbol} is below "
                        f"minimum quantity {min_qty_stored}"
                    )
                    return None
                rounded_quantity = min_qty_stored

            if abs(rounded_quantity - actual_balance) > step_size * 0.1:
                logger.info(
                    f"Rounded quantity for {symbol}: "
                    f"{actual_balance} -> {rounded_quantity} (step={step_size})"
                )
            actual_balance = rounded_quantity

            # Cancel any open orders first
            open_orders = self.client.get_open_orders(symbol)
            if open_orders:
                logger.info(
                    f"Found {len(open_orders)} open order(s) for {symbol}, "
                    f"cancelling before market sell..."
                )
                for order in open_orders:
                    logger.info(
                        f"  - Order ID {order.get('orderId')}: "
                        f"{order.get('type')} {order.get('side')} "
                        f"@ {order.get('price', 'N/A')}"
                    )

                if not self.client.cancel_all_orders(symbol):
                    logger.warning(
                        f"Failed to cancel some orders for {symbol}, "
                        f"but proceeding with market sell"
                    )
                else:
                    logger.info(
                        f"Successfully cancelled all open orders for {symbol}"
                    )
            else:
                logger.debug(f"No open orders found for {symbol}")

            stored_quantity = self.active_trade.get('quantity', 0)
            if abs(actual_balance - stored_quantity) > stored_quantity * 0.01:
                logger.info(
                    f"Balance difference for {symbol}: "
                    f"stored={stored_quantity}, actual={actual_balance}. "
                    f"Using actual balance for sell order."
                )

            logger.info(
                f"Executing sell order for {symbol}: {actual_balance} "
                f"(actual balance from Binance)"
            )

            order = self.client.place_market_sell(symbol=symbol, quantity=actual_balance)

            if not order:
                logger.error(
                    f"Failed to place sell order for {symbol} — order returned None"
                )
                return None

            executed_qty = float(order.get('executedQty', 0))
            if executed_qty <= 0:
                logger.error(
                    f"Sell order for {symbol} was not filled. "
                    f"Status: {order.get('status')}, executedQty: {executed_qty}"
                )
                return None

            if order.get('fills') and len(order['fills']) > 0:
                exit_price = float(order['fills'][0]['price'])
            else:
                exit_price = self.active_trade.get(
                    'current_price', self.active_trade['entry_price']
                )
                logger.warning(
                    f"Using fallback exit price {exit_price} for {symbol} "
                    f"(no fills in order)"
                )

            pnl_percent = self.risk_manager.calculate_pnl_percent(
                self.active_trade['entry_price'], exit_price
            )

            entry_time = self.active_trade.get('entry_time')
            usdt_amount = self.active_trade.get('usdt_amount', 0)
            executed_qty = float(order.get('executedQty', 0))
            exit_usdt_amount = exit_price * executed_qty

            exit_details = {
                'symbol': symbol,
                'entry_price': self.active_trade['entry_price'],
                'exit_price': exit_price,
                'exit_time': datetime.now().isoformat(),
                'pnl_percent': pnl_percent,
                'exit_reason': reason,
                'usdt_amount': usdt_amount,
                'exit_usdt_amount': exit_usdt_amount
            }

            if entry_time:
                exit_details['entry_time'] = entry_time

            logger.info(f"Trade closed: {symbol} @ {exit_price}, PnL: {pnl_percent:.2f}%")

            self.active_trade = None
            self.save_trade_state()
            return exit_details

        except Exception as e:
            logger.error(
                f"Error executing exit for "
                f"{self.active_trade.get('symbol', 'unknown') if self.active_trade else 'unknown'}: "
                f"{type(e).__name__}: {e}",
                exc_info=True
            )
            return None

    # ────────────────────────────────────────────────────────────────
    def update_trade_status(self, current_price: float) -> Dict:
        if not self.active_trade:
            return {'should_exit': False, 'reason': None}

        trade = self.active_trade
        trade['current_price'] = current_price

        # 1. Update highest price FIRST
        if current_price > trade['highest_price']:
            trade['highest_price'] = current_price

            if trade['trailing_active']:
                new_ts = self.risk_manager.calculate_trailing_stop(trade['highest_price'])
                if trade['trailing_stop'] is None or new_ts > trade['trailing_stop']:
                    trade['trailing_stop'] = new_ts

        # 2. Update PnL
        trade['pnl_percent'] = self.risk_manager.calculate_pnl_percent(
            trade['entry_price'], current_price
        )

        # 3. TIME-BASED EXIT
        cfg = self.risk_manager.config
        if cfg.get('time_exit_enabled', False):
            max_minutes = cfg.get('max_trade_duration_minutes', 0)
            if max_minutes > 0:
                entry_ts = trade.get('entry_timestamp')

                if entry_ts is None:
                    entry_time_str = trade.get('entry_time')
                    if entry_time_str:
                        entry_ts = datetime.fromisoformat(entry_time_str).timestamp()
                        trade['entry_timestamp'] = entry_ts
                    else:
                        entry_ts = time.time()
                        trade['entry_timestamp'] = entry_ts

                elapsed_minutes = (time.time() - entry_ts) / 60

                if elapsed_minutes >= max_minutes:
                    logger.warning(
                        f"Exit: Time-based exit | "
                        f"Elapsed={elapsed_minutes:.2f}m | Limit={max_minutes}m"
                    )
                    exit_details = self.execute_exit(
                        reason=f"Time exit after {max_minutes} minutes"
                    )
                    return {'should_exit': True, 'reason': exit_details}

        # 4. Activate trailing ONCE
        if not trade['trailing_active'] and current_price >= trade['tp_trigger']:
            trade['trailing_active'] = True
            trade['state'] = 'TRAILING ACTIVE'
            trade['highest_price'] = current_price
            trade['trailing_stop'] = self.risk_manager.calculate_trailing_stop(
                current_price
            )
            logger.info(
                f"Trailing activated | price={current_price} | "
                f"TS={trade['trailing_stop']}"
            )

        # 5. TRAILING STOP EXIT
        if trade['trailing_active'] and trade['trailing_stop'] is not None:
            if current_price <= trade['trailing_stop']:
                logger.warning(
                    f"Exit: Trailing stop hit | "
                    f"price={current_price} <= TS={trade['trailing_stop']}"
                )
                exit_details = self.execute_exit(
                    reason=f"Trailing stop hit at {trade['trailing_stop']}"
                )
                return {'should_exit': True, 'reason': exit_details}

        # 6. STOP LOSS EXIT
        if current_price <= trade['stop_loss']:
            logger.warning(
                f"Exit: Stop loss hit | "
                f"price={current_price} <= SL={trade['stop_loss']}"
            )
            exit_details = self.execute_exit(
                reason=f"Stop loss hit at {trade['stop_loss']}"
            )
            return {'should_exit': True, 'reason': exit_details}

        self.save_trade_state()
        return {'should_exit': False, 'reason': None}

    # ────────────────────────────────────────────────────────────────
    def force_exit_on_stop(self):
        """
        Force-close trade on bot stop.
        Market sell with LOT_SIZE handling and order cleanup.

        LATENCY OPT: uses cached LOT_SIZE from trade dict.
        """
        trade = self.active_trade
        if not trade:
            return None

        symbol = trade['symbol']
        base_asset = symbol.replace('USDT', '')

        try:
            balance = self.client.get_account_balance(base_asset)
            if not balance or balance <= 0:
                raise Exception("No balance available to sell")

            # Cancel open orders FIRST
            try:
                self.client.cancel_all_orders(symbol)
            except Exception:
                pass

            # ── LATENCY OPT: read from trade dict — NO REST call ────────────
            step = trade.get('step_size')
            min_qty = trade.get('min_qty', 0.0)

            if step is None:
                # Fallback for old trade state files that don't have cached values
                step, min_qty = self._get_lot_size(symbol)

            qty = self._quantize_qty(balance, step)

            if qty < min_qty:
                raise Exception(f"Quantity {qty} < minQty {min_qty}")

            order = self.client.place_market_sell(symbol, qty)
            if not order:
                raise Exception("Market sell failed")

            exit_price = float(order['fills'][0]['price'])

            return {
                "symbol": symbol,
                "entry_price": trade['entry_price'],
                "exit_price": exit_price,
                "exit_time": datetime.now().isoformat(),
                "pnl_percent": (
                    (exit_price - trade['entry_price']) / trade['entry_price']
                ) * 100,
                "exit_reason": "Bot stopped (force exit)",
                "usdt_amount": trade.get('usdt_amount', 0),
                "exit_usdt_amount": exit_price * float(order.get('executedQty', 0))
            }

        except Exception as e:
            logger.error(f"FORCE EXIT FAILED for {symbol}: {e}")
            return None

    # ────────────────────────────────────────────────────────────────
    def get_active_trade(self) -> Optional[Dict]:
        """Get current active trade details."""
        return self.active_trade

    def has_active_trade(self) -> bool:
        """Check if there's an active trade."""
        return self.active_trade is not None

    # ────────────────────────────────────────────────────────────────
    def save_trade_state(self) -> None:
        """Save active trade state to file."""
        try:
            self.trade_state_file.parent.mkdir(parents=True, exist_ok=True)
            state = {
                'active_trade': self.active_trade,
                'saved_at': datetime.now().isoformat()
            }
            with open(self.trade_state_file, 'w') as f:
                json.dump(state, f, indent=2, default=str)
            logger.debug(f"Trade state saved to {self.trade_state_file}")
        except Exception as e:
            logger.error(f"Error saving trade state: {e}")

    # ────────────────────────────────────────────────────────────────
    def load_trade_state(self) -> None:
        """Load active trade state from file."""
        try:
            if not self.trade_state_file.exists():
                logger.info("No saved trade state found")
                return

            with open(self.trade_state_file, 'r') as f:
                state = json.load(f)

            self.active_trade = state.get('active_trade')

            if self.active_trade:
                logger.info(
                    f"Restored active trade: "
                    f"{self.active_trade.get('symbol')} @ "
                    f"{self.active_trade.get('entry_price')}"
                )
                # Warm the symbol-info cache from stored trade values
                symbol = self.active_trade.get('symbol')
                if symbol and self.active_trade.get('step_size') is not None:
                    self._symbol_info_cache[symbol] = {
                        'step_size': self.active_trade['step_size'],
                        'min_qty': self.active_trade.get('min_qty', 0.0)
                    }
                    logger.debug(
                        f"[SYMBOL CACHE] Restored from trade file for {symbol}"
                    )
                self.sync_with_binance()

        except Exception as e:
            logger.error(f"Error loading trade state: {e}")
            self.active_trade = None

    # ────────────────────────────────────────────────────────────────
    def sync_with_binance(self) -> bool:
        """
        Sync active trade state with Binance account.
        If trade was manually closed, clear the active trade.
        Ignores trades with less than 1 USDT remaining (dust).

        Returns True if trade still exists, False if it was closed.
        """
        if not self.active_trade:
            return False

        try:
            symbol = self.active_trade['symbol']
            base_asset = symbol.replace('USDT', '')

            balance = self.client.get_account_balance(base_asset)

            if balance is None:
                logger.warning(
                    f"Failed to fetch {base_asset} balance during sync — "
                    f"assuming trade still exists"
                )
                return True

            current_price = self.client.get_current_price(symbol)
            if not current_price:
                logger.warning(
                    f"Could not get current price for {symbol} during sync, "
                    f"skipping USDT check"
                )
                current_price = self.active_trade.get('entry_price', 0)

            usdt_value = balance * current_price

            if usdt_value < 1:
                logger.info(
                    f"Trade {symbol} has less than 1 USDT remaining "
                    f"({usdt_value:.4f} USDT). Clearing (likely dust)."
                )
                self.active_trade = None
                self.save_trade_state()
                return False

            expected_qty = self.active_trade.get('quantity', 0)

            if balance < expected_qty * 0.95:
                logger.warning(
                    f"Trade sync: {symbol} balance ({balance}) is less than "
                    f"expected ({expected_qty}). May have been closed manually."
                )

                if balance < expected_qty * 0.01:
                    logger.info(
                        f"Trade {symbol} appears closed manually. "
                        f"Clearing active trade."
                    )
                    self.active_trade = None
                    self.save_trade_state()
                    return False
                else:
                    logger.info(
                        f"Updating trade quantity from {expected_qty} to {balance}"
                    )
                    self.active_trade['quantity'] = balance
                    self.active_trade['usdt_amount'] = balance * current_price
                    self.save_trade_state()
                    return True
            else:
                if abs(balance - expected_qty) > expected_qty * 0.01:
                    logger.info(
                        f"Updating trade quantity from {expected_qty} to {balance}"
                    )
                    self.active_trade['quantity'] = balance
                    self.active_trade['usdt_amount'] = balance * current_price
                    self.save_trade_state()
                return True

        except Exception as e:
            logger.error(f"Error syncing trade with Binance: {e}")
            return True