import asyncio
import time

from engine.ai_analyst import scan_market_opportunities
from engine.ai_quota import ai_quota, scout_priority
from engine.db import load_config_item, log_trade
from engine.exchange_time import ClockStepDetector, sync_time_offset
from engine.logger import logger
from engine.risk_manager import risk_manager
from engine.state import state
from engine.strategies import calculate_wilder_rsi
from engine.trades import refresh_cost_bases
from engine.ws_manager import broadcast_state


async def trade_timeout_watchdog():
    last_spend_refresh = 0.0
    while True:
        await asyncio.sleep(1)
        now = time.time()
        if (now - last_spend_refresh) >= 60.0:
            last_spend_refresh = now
            try:
                await risk_manager.refresh_daily_spend(state.testnet, force=True)
            except Exception as e:
                logger.warning(f"Could not refresh rolling daily spend: {e}")

        if state.pending_trades:
            now = time.time()
            expired_ids = []
            for tid, trade in list(state.pending_trades.items()):
                created_at = float(trade.get("created_at", now))
                timeout_total = float(trade.get("timeout_sec_total", trade.get("timeout_sec", 600)))
                trade["timeout_sec_total"] = timeout_total
                remaining = int(timeout_total - (now - created_at))
                trade["timeout_sec"] = max(0, remaining)
                if remaining <= 0:
                    expired_ids.append((tid, trade))

            if expired_ids:
                for tid, trade in expired_ids:
                    logger.info(f"Pending trade {tid} ({trade.get('pair')}) EXPIRED (timeout). Auto-cancelling.")
                    await log_trade(
                        trade['pair'], trade['action'], trade['amount_usdt'],
                        trade.get('price', 0.0), "EXPIRED_TIMEOUT", is_testnet=state.testnet
                    )
                    state.remove_pending_trade(tid)
                await broadcast_state()

async def cost_basis_watchdog():
    while True:
        # Periodic background refresh throttled to 30m to protect Binance rate limits
        await asyncio.sleep(1800)
        await refresh_cost_bases()

_last_scout_time = time.time()
_scout_cooldowns = {}

def scout_interval_factor(price_histories: dict[str, list[float]], pairs: list[str], samples: int = 10) -> float:
    """
    Scales the scan interval by how far RSI moved over the last samples: calm markets are
    scanned more often, volatile ones less often. RSI is comparable across pairs, prices are not.
    """
    ranges = []
    for pair in pairs:
        hist = price_histories.get(pair, [])
        if len(hist) >= 15 + samples:
            recent = [calculate_wilder_rsi(hist[: len(hist) - i]) for i in range(samples)]
            ranges.append(max(recent) - min(recent))
    avg_range = sum(ranges) / len(ranges) if ranges else 20.0
    if avg_range <= 15:
        return 0.8
    if avg_range <= 30:
        return 1.0
    return 1.3


async def ai_opportunity_scout_watchdog():
    global _last_scout_time
    logger.info("Started AI Opportunity Scout Watchdog.")
    while True:
        try:
            if getattr(state, "ai_scout_enabled", True) and state.is_active and state.gemini_api_key:
                _vol_factor = scout_interval_factor(state.rsi_strategy.price_histories, state.favorite_pairs)
                interval_hours = max(0.25, float(getattr(state, "ai_scout_interval_hours", 2.0)) * _vol_factor)
                # Never plan more scans than the model's free daily limit allows
                interval_hours = max(interval_hours, ai_quota.min_scan_interval_hours(state.gemini_model))
                ai_quota.scan_interval_hours = interval_hours
                interval_sec = interval_hours * 3600.0
                now = time.time()

                if (now - _last_scout_time) >= interval_sec:
                    _last_scout_time = now
                    logger.info(f"AI Opportunity Scout running scheduled market scan (interval: {interval_hours:.1f}h)...")

                    market_ctx = state.to_dict()

                    # Extract market regime from indicators for AI context
                    _indicators = market_ctx.get("indicators", {})
                    _rsi_vals = []
                    for _pair, _ind in _indicators.items():
                        _rsi = _ind.get("rsi", 50)
                        if isinstance(_rsi, (int, float)):
                            _rsi_vals.append(_rsi)
                    _avg_rsi = sum(_rsi_vals) / len(_rsi_vals) if _rsi_vals else 50
                    if _avg_rsi >= 55:
                        _market_regime = "BULLISH_GREED"
                    elif _avg_rsi <= 45:
                        _market_regime = "BEARISH_FEAR"
                    else:
                        _market_regime = "NEUTRAL"

                    with scout_priority():
                        result = await scan_market_opportunities(market_ctx, state.gemini_api_key, model=state.gemini_model, market_regime=_market_regime)
                    opps = result.get("top_opportunities", [])
                    if result.get("is_fallback") and not risk_manager.require_human_approval:
                        # The rule-based screener has a fixed confidence, not an AI judgement
                        logger.info("AI Scout: AI unavailable. Backup rules never auto-execute; no trades staged.")
                        opps = []
                    now = time.time()
                    min_conf = float(getattr(state, "ai_scout_min_confidence", 0.85))

                    evaluated_count = len(opps)
                    staged_trades = []
                    pending_pairs = {t.get("pair") for t in state.pending_trades.values()}

                    for opp in opps:
                        pair = opp.get("pair", "")
                        stype = opp.get("setup_type", "")
                        conf = float(opp.get("confidence", 0.0))
                        analysis = opp.get("analysis", "")

                        if not pair or conf < min_conf:
                            logger.info(f"AI Scout: Skipping {pair} ({int(conf*100)}% Conf) - Below {int(min_conf*100)}% threshold.")
                            continue

                        if pair in pending_pairs:
                            logger.info(f"AI Scout: Skipping {pair} - Already has a pending trade in queue.")
                            continue

                        last_sig_time = _scout_cooldowns.get(pair, 0.0)
                        if (now - last_sig_time) < (state.signal_cooldown_hours * 3600):
                            logger.info(f"AI Scout: Skipping {pair} - In cooldown ({state.signal_cooldown_hours}h).")
                            continue

                        curr_price = state.prices.get(pair, 0.0)
                        if curr_price <= 0 and state.binance_client:
                            try:
                                ticker = await state.binance_client.get_symbol_ticker(symbol=pair)
                                curr_price = float(ticker.get("price", 0.0))
                            except Exception:
                                pass

                        if curr_price <= 0:
                            logger.info(f"AI Scout: Skipping {pair} - Live price unavailable.")
                            continue

                        action = "SELL" if "PROFIT" in stype.upper() or "EXIT" in stype.upper() else "BUY"

                        if action == "BUY":
                            await risk_manager.refresh_daily_spend(state.testnet)
                            max_buy = risk_manager.get_max_allowed_buy(state.usdt_balance)
                            if max_buy < 5.0:
                                logger.info(f"AI Scout: Skipping BUY {pair} - Insufficient USDT balance (${state.usdt_balance:.2f} < $5 min).")
                                continue
                            amount_usdt = max_buy
                            amount_asset = amount_usdt / curr_price
                        else:
                            asset = pair.replace("USDT", "")
                            qty = state.portfolio_balances.get(asset, 0.0)
                            asset_val = qty * curr_price
                            if asset_val < 5.0:
                                logger.info(f"AI Scout: Skipping SELL {pair} - Insufficient {asset} holding (${asset_val:.2f} < $5.00 Binance min).")
                                continue

                            # Safety check: Never sell at a loss if stop-loss is disabled or setup is TAKE_PROFIT
                            cost_basis = float(state.cost_bases.get(pair, 0.0))
                            profit_pct = ((curr_price - cost_basis) / cost_basis) * 100.0 if cost_basis > 0 else 0.0
                            if "PROFIT" in stype.upper() and profit_pct <= 0:
                                logger.info(f"AI Scout: Skipping TAKE_PROFIT SELL {pair} - Position is not in profit ({profit_pct:.2f}%).")
                                continue
                            if not getattr(state.tpsl_strategy, "sl_enabled", True) and profit_pct < 0:
                                logger.info(f"AI Scout: Skipping SELL {pair} - Stop loss is disabled and position is at loss ({profit_pct:.2f}%).")
                                continue

                            tpsl = state.tpsl_strategy
                            amount_asset = qty * tpsl.partial_tp_ratio if tpsl.partial_tp_enabled else qty
                            amount_usdt = amount_asset * curr_price
                            if amount_usdt < 5.0:
                                amount_asset = qty
                                amount_usdt = qty * curr_price

                        _scout_cooldowns[pair] = now
                        trade_id = int(now * 1000) + len(staged_trades)
                        trade_payload = {
                            "id": trade_id,
                            "action": action,
                            "pair": pair,
                            "amount_usdt": amount_usdt,
                            "amount_asset": amount_asset,
                            "price": curr_price,
                            "reason": f"AI Scout Setup: {stype} ({int(conf*100)}% Conf) - {analysis[:120]}",
                            "created_at": now,
                            "timeout_sec": 600,
                            "is_ai_scout": True,
                            "confidence": conf,
                            "setup_type": stype,
                            "analysis": analysis,
                            "key_levels": opp.get("key_levels", "")
                        }
                        state.add_pending_trade(trade_payload)
                        pending_pairs.add(pair)
                        staged_trades.append(trade_payload)
                        logger.info(f"AI Opportunity Scout staged trade: {action} {pair} (Conf: {conf}, ID: {trade_id})")

                    if staged_trades:
                        await broadcast_state()
                        if not risk_manager.require_human_approval:
                            logger.info(f"AI Scout: Auto-executing {len(staged_trades)} trades (approval not required)...")
                            from engine.trades import decide_trade
                            for st in staged_trades:
                                result = await decide_trade(approved=True, trade_id=st["id"])
                                logger.info(f"AI Scout auto-execution result for {st['pair']}: {result.get('status')}")
                                if result.get("status") != "approved":
                                    state.remove_pending_trade(st["id"])
                                    _scout_cooldowns.pop(st["pair"], None)

                            from engine.notifier import send_discord_notification
                            cfg = await load_config_item("risk_config") or {}
                            subject = f"Crypto Bot Alert: AI Scout Auto-Executed {len(staged_trades)} Trades"
                            body = f"AI Opportunity Scout automatically executed {len(staged_trades)} setups:\n" + "\n".join(
                                f"• {t['action']} {t['pair']} @ ${t['price']:.4f}" for t in staged_trades
                            )
                            asyncio.create_task(send_discord_notification(subject, body, cfg))
                        else:
                            from engine.notifier import send_discord_notification
                            cfg = await load_config_item("risk_config") or {}
                            subject = f"Crypto Bot Alert: AI Scout Discovered {len(staged_trades)} Setups"
                            body = f"AI Opportunity Scout detected {len(staged_trades)} high-probability setups requiring authorization."
                            asyncio.create_task(send_discord_notification(subject, body, cfg, trades=staged_trades))
                    else:
                        logger.info(f"AI Scout: Completed scan across {evaluated_count} setups. No eligible trades to stage (market overbought / in cooldown / insufficient balance).")
        except Exception as e:
            logger.error(f"Error in AI Opportunity Scout watchdog: {e}")

        await asyncio.sleep(15)


async def binance_connection_watchdog(initial_delay: float = 15.0):
    """
    Supervises Binance WebSocket stream health.
    Detects dead/silent sockets, dead background tasks, and proactively rotates before 24h limit.
    """
    logger.info("Started Binance Connection Watchdog.")
    clock = ClockStepDetector()
    last_clock_sync = time.monotonic()
    if initial_delay > 0:
        await asyncio.sleep(initial_delay)
    while True:
        try:
            clock_stepped = clock.stepped()
            if state.binance_client and (clock_stepped or time.monotonic() - last_clock_sync > 1800.0):
                last_clock_sync = time.monotonic()
                if clock_stepped:
                    logger.warning("System clock jumped; resyncing Binance time offset.")
                await sync_time_offset(state.binance_client)

            if state.api_key and not state.is_reconnecting_ws:
                now = time.time()
                reconnect_reason = None

                if state.ws_tasks:
                    crashed_or_done = [t for t in state.ws_tasks if t.done()]
                    if crashed_or_done:
                        reconnect_reason = f"{len(crashed_or_done)} WS listener task(s) stopped unexpectedly"
                elif state.api_key:
                    reconnect_reason = "No active Binance WS listener tasks running"

                if not reconnect_reason and state.favorite_pairs and state.last_ws_message_time > 0:
                    silence_duration = now - state.last_ws_message_time
                    if silence_duration > 120.0:
                        reconnect_reason = f"Market data stream silent for {int(silence_duration)}s (exceeded 120s threshold)"

                if not reconnect_reason and state.ws_connect_time > 0:
                    connection_age = now - state.ws_connect_time
                    if connection_age > 72000.0:  # 20 hours
                        reconnect_reason = f"Proactive rotation: connection age reached {connection_age / 3600:.1f}h (approaching 24h limit)"

                if reconnect_reason:
                    logger.warning(f"Binance connection watchdog triggered reconnect: {reconnect_reason}")
                    from engine.binance_client import restart_binance_websocket
                    await restart_binance_websocket()
                    await broadcast_state()
        except Exception as e:
            logger.error(f"Error in Binance connection watchdog: {e}")

        await asyncio.sleep(30)

