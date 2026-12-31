import asyncio
import os
import time
from typing import Any

from engine.db import get_average_buy_price, log_trade
from engine.exchange_time import signed_call
from engine.logger import logger
from engine.risk_manager import risk_manager
from engine.state import state
from engine.ws_manager import broadcast_state


async def refresh_asset_performance():
    try:
        from engine.history_analyzer import analyze_and_reconcile_history
        analysis = await analyze_and_reconcile_history(is_testnet=state.testnet, update_db=True)
        state.asset_performance = analysis
        state.seed_cost_bases_from_ledger(analysis)
    except Exception as e:
        logger.warning(f"Could not refresh asset performance: {e}")

async def fetch_binance_cost_basis(client, pair: str, current_qty: float) -> float:
    try:
        trades = await signed_call(client, "get_my_trades", symbol=pair)
        if not trades:
            return 0.0

        trades.reverse() # Newest first
        accumulated_qty = 0.0
        accumulated_cost = 0.0

        for t in trades:
            if t.get('isBuyer'):
                qty = float(t.get('qty', 0))
                price = float(t.get('price', 0))

                # Only average the buys that make up our current holdings
                needed = current_qty - accumulated_qty
                if needed <= 0:
                    break

                use_qty = min(qty, needed)
                accumulated_qty += use_qty
                accumulated_cost += use_qty * price

        if accumulated_qty > 0:
            return accumulated_cost / accumulated_qty
    except Exception as e:
        logger.error(f"Error fetching Binance trades for {pair}: {e}")
    return 0.0

async def sync_binance_balances():
    if state.binance_client:
        try:
            account = await signed_call(state.binance_client, "get_account")
            new_portfolio = {}
            for asset in account.get("balances", []):
                free_val = float(asset.get("free", 0.0))
                locked_val = float(asset.get("locked", 0.0))
                total_val = free_val + locked_val
                if total_val > 0:
                    new_portfolio[asset["asset"]] = total_val
                if asset["asset"] == "USDT":
                    state.usdt_balance = total_val
            state.portfolio_balances = new_portfolio
            logger.info(f"Synced live Binance account balances: USDT=${state.usdt_balance:.2f}")
        except Exception as e:
            logger.warning(f"Could not sync Binance account balances: {e}")

async def refresh_cost_bases():
    held = {f"{a}USDT": q for a, q in list(state.portfolio_balances.items()) if q > 0 and a != "USDT"}
    if state.portfolio_balances:
        # A closed position must not lend its old basis to a later re-buy
        for pair in [p for p in state.cost_bases if p not in held]:
            state.cost_bases.pop(pair, None)

    for pair, qty in held.items():
        binance_avg = 0.0
        if state.binance_client and (not state.exchange_filters or pair in state.exchange_filters):
            binance_avg = await fetch_binance_cost_basis(state.binance_client, pair, qty)

        if binance_avg > 0:
            state.cost_bases[pair] = binance_avg
        elif not state.cost_bases.get(pair):
            # Last resort only: averaging old buys ignores sells, so never replace a known basis
            state.cost_bases[pair] = await get_average_buy_price(pair, state.testnet)


def execution_block_reason() -> str | None:
    """Why an order cannot reach the exchange now. None means it is live, or a keyless testnet simulation."""
    if state.binance_client:
        return None if state.is_active else "Bot is paused. Resume it before trading."
    if state.api_key:
        return "Binance is reconnecting. Try again in a few seconds."
    if not state.testnet:
        return "Binance API keys are not configured."
    return None


async def settle_signal(trade: dict[str, Any], executed: bool):
    """Tells the originating strategy whether its SELL filled, so failed exits are retried."""
    source = trade.get("source")
    if trade.get("action") != "SELL" or not source:
        return
    for strategy in (state.tpsl_strategy, state.rsi_strategy):
        if strategy.name == source:
            if executed:
                strategy.confirm_signal(trade["pair"])
            else:
                strategy.release_signal(trade["pair"])
            from engine.shared import save_strategy_state

            await save_strategy_state()

import math


def get_symbol_filter(pair: str) -> dict[str, float]:
    return state.exchange_filters.get(pair, {
        "minQty": 0.00001,
        "maxQty": 999999.0,
        "stepSize": 0.0001,
        "minNotional": 5.0,
        "tickSize": 0.01
    })

def format_and_validate_order(pair: str, action: str, amount_usdt: float, price: float, raw_qty: float = 0.0) -> tuple[bool, float, float, str]:
    filters = get_symbol_filter(pair)
    step = filters.get("stepSize", 0.0001)
    min_notional = filters.get("minNotional", 5.0)
    min_qty = filters.get("minQty", 0.00001)

    if price <= 0:
        return False, 0.0, 0.0, f"Invalid price {price}"

    if action == "BUY":
        raw_calc_qty = amount_usdt / price
        if step >= 1.0:
            qty = float(math.floor(raw_calc_qty / step) * step)
        else:
            precision = max(0, -int(math.floor(math.log10(step)))) if step > 0 else 4
            qty = math.floor(raw_calc_qty / step) * step
            qty = round(qty, precision)

        effective_usdt = round(qty * price, 2)
        if effective_usdt < min_notional and amount_usdt >= min_notional:
            if step >= 1.0:
                ceil_qty = float(math.ceil(raw_calc_qty / step) * step)
            else:
                precision = max(0, -int(math.floor(math.log10(step)))) if step > 0 else 4
                ceil_qty = math.ceil(raw_calc_qty / step) * step
                ceil_qty = round(ceil_qty, precision)
            ceil_usdt = round(ceil_qty * price, 2)
            if ceil_usdt <= state.usdt_balance:
                qty = ceil_qty
                effective_usdt = ceil_usdt

        if effective_usdt < min_notional:
            return False, qty, effective_usdt, f"Order ${effective_usdt:.2f} is below Binance minNotional (${min_notional:.2f})"
        if qty < min_qty:
            return False, qty, effective_usdt, f"Quantity {qty} is below minQty ({min_qty})"
        return True, qty, effective_usdt, "OK"
    else: # SELL
        if raw_qty <= 0:
            return False, 0.0, 0.0, "No asset balance to sell"

        if step >= 1.0:
            qty = float(math.floor(raw_qty / step) * step)
        else:
            precision = max(0, -int(math.floor(math.log10(step)))) if step > 0 else 4
            qty = math.floor(raw_qty / step) * step
            qty = round(qty, precision)

        effective_usdt = round(qty * price, 2)
        if effective_usdt < min_notional:
            return False, qty, effective_usdt, f"Sell value ${effective_usdt:.2f} is below minNotional (${min_notional:.2f}) - Dust"
        if qty < min_qty:
            return False, qty, effective_usdt, f"Quantity {qty} is below minQty ({min_qty})"
        return True, qty, effective_usdt, "OK"

def extract_actual_order_price(order: dict[str, Any], fallback_price: float) -> tuple[float, float, float]:
    if not order or not isinstance(order, dict):
        return fallback_price, 0.0, 0.0

    executed_qty = float(order.get('executedQty', 0.0))
    cummulative_usdt = float(order.get('cummulativeQuoteQty', 0.0))
    fills = order.get('fills', [])

    if fills:
        total_qty = sum(float(f.get('qty', 0.0)) for f in fills)
        total_quote = sum(float(f.get('qty', 0.0)) * float(f.get('price', 0.0)) for f in fills)
        if total_qty > 0 and total_quote > 0:
            avg_price = total_quote / total_qty
            return avg_price, total_qty, total_quote

    if executed_qty > 0 and cummulative_usdt > 0:
        return cummulative_usdt / executed_qty, executed_qty, cummulative_usdt

    return fallback_price, executed_qty, cummulative_usdt

async def decide_trade(approved: bool, trade_id: int | None = None, pair: str | None = None, override_usdt: float | None = None) -> dict[str, Any]:
    trade = None
    if trade_id is not None:
        trade = state.pending_trades.get(trade_id)
    elif pair is not None:
        for t in state.pending_trades.values():
            if t.get("pair") == pair:
                trade = t
                break
    else:
        trade = state.pending_trade

    if trade:
        tid = trade.get("id")
        block_reason = execution_block_reason() if approved else None
        if block_reason:
            # Leave the trade pending: nothing was sent, so nothing may be recorded as executed
            logger.warning(f"Trade {trade['action']} {trade['pair']} not executed: {block_reason}")
            return {"status": "blocked", "reason": block_reason, "message": block_reason, "trade": trade}

        if approved and override_usdt is not None and override_usdt > 0:
            trade['amount_usdt'] = override_usdt
            if trade['price'] > 0:
                trade['amount_asset'] = override_usdt / trade['price']

        if tid is not None:
            state.remove_pending_trade(tid)
        else:
            state.pending_trade = None

        if approved:
            logger.info(f"Trade APPROVED: {trade['action']} {trade['pair']} (ID: {tid})")

            # 1. Risk Manager validation
            await risk_manager.refresh_daily_spend(state.testnet, force=True)
            valid, reason = risk_manager.validate_trade(trade['action'], trade['amount_usdt'], state.usdt_balance)
            if not valid:
                logger.warning(f"Trade blocked by RiskManager: {reason}")
                await log_trade(trade['pair'], trade['action'], trade['amount_usdt'], trade['price'], f"BLOCKED: {reason}", is_testnet=state.testnet)
                await settle_signal(trade, executed=False)
                await broadcast_state()
                return {"status": "blocked", "reason": reason, "trade": trade}

            # 2. Exchange Filter & Lot Size validation
            raw_qty = trade.get('amount_asset', 0.0)
            ex_valid, adj_qty, adj_usdt, ex_reason = format_and_validate_order(
                trade['pair'], trade['action'], trade['amount_usdt'], trade['price'], raw_qty
            )
            if not ex_valid:
                logger.warning(f"Trade blocked by Exchange Filter: {ex_reason}")
                await log_trade(trade['pair'], trade['action'], trade['amount_usdt'], trade['price'], f"BLOCKED: {ex_reason}", is_testnet=state.testnet)
                await settle_signal(trade, executed=False)
                await broadcast_state()
                return {"status": "blocked", "reason": ex_reason, "trade": trade}

            order_id = "SIMULATED_ORDER"
            exec_price = trade['price']
            exec_usdt = adj_usdt

            if state.binance_client:
                try:
                    if trade['action'] == 'BUY':
                        order = await signed_call(
                            state.binance_client,
                            "create_order",
                            symbol=trade['pair'],
                            side='BUY',
                            type='MARKET',
                            quoteOrderQty=adj_usdt
                        )
                    else:
                        logger.info(f"Executing SELL order on Binance: {adj_qty} {trade['pair']}")
                        order = await signed_call(
                            state.binance_client,
                            "create_order",
                            symbol=trade['pair'],
                            side='SELL',
                            type='MARKET',
                            quantity=adj_qty
                        )
                    order_id = str(order.get('orderId', ''))
                    exec_price, real_qty, real_usdt = extract_actual_order_price(order, trade['price'])
                    if real_usdt > 0:
                        exec_usdt = real_usdt
                    logger.info(f"Binance order executed: {order_id} at avg fill price ${exec_price:.4f}")
                except Exception as e:
                    err_msg = str(e)
                    logger.error(f"Binance order failed: {err_msg}")
                    await log_trade(trade['pair'], trade['action'], trade['amount_usdt'], trade['price'], f"FAILED: {err_msg[:60]}", is_testnet=state.testnet)
                    outcome_unknown = getattr(e, "code", None) in (None, -1006, -1007)
                    if outcome_unknown:
                        # Timeout or dropped connection: the order may have filled, so check first
                        await sync_binance_balances()
                    if not (outcome_unknown and trade.get("is_partial_tp")):
                        await settle_signal(trade, executed=False)
                    await broadcast_state()
                    return {"status": "error", "message": f"Binance order failed: {err_msg}", "trade": trade}

            # Calculate realized PnL if SELL
            realized_pnl_usdt = 0.0
            realized_pnl_percent = 0.0
            if trade['action'] == 'SELL':
                cost_basis = state.cost_bases.get(trade['pair'], 0.0)
                if cost_basis > 0 and exec_price > 0:
                    sell_qty = adj_qty if adj_qty > 0 else (exec_usdt / exec_price)
                    realized_pnl_usdt = round((exec_price - cost_basis) * sell_qty, 2)
                    realized_pnl_percent = round(((exec_price - cost_basis) / cost_basis) * 100, 2)
                    logger.info(f"Realized PnL for {trade['pair']}: ${realized_pnl_usdt:+.2f} ({realized_pnl_percent:+.2f}%)")

            if trade['action'] == 'BUY':
                risk_manager.record_spend(exec_usdt)
            await log_trade(
                trade['pair'],
                trade['action'],
                exec_usdt,
                exec_price,
                "EXECUTED",
                order_id,
                is_testnet=state.testnet,
                realized_pnl_usdt=realized_pnl_usdt,
                realized_pnl_percent=realized_pnl_percent
            )

            if state.binance_client:
                await sync_binance_balances()
            else:
                asset = trade['pair'].replace("USDT", "")
                if trade['action'] == 'BUY':
                    state.usdt_balance = max(0.0, state.usdt_balance - exec_usdt)
                    state.portfolio_balances[asset] = state.portfolio_balances.get(asset, 0.0) + adj_qty
                else:
                    state.usdt_balance += exec_usdt
                    state.portfolio_balances[asset] = max(0.0, state.portfolio_balances.get(asset, 0.0) - adj_qty)

            await settle_signal(trade, executed=True)
            # Awaited: the next tick must not judge the new position against the old basis
            await refresh_cost_bases()
            asyncio.create_task(refresh_asset_performance())
            await broadcast_state()
            return {
                "status": "approved",
                "trade": trade,
                "order_id": order_id,
                "realized_pnl_usdt": realized_pnl_usdt,
                "realized_pnl_percent": realized_pnl_percent
            }
        else:
            logger.info(f"Trade REJECTED: {trade['action']} {trade['pair']} (ID: {tid})")
            await log_trade(trade['pair'], trade['action'], trade['amount_usdt'], trade['price'], "REJECTED", is_testnet=state.testnet)
            await broadcast_state()
            return {"status": "rejected", "trade": trade}
    return {"status": "no_pending_trade"}

async def decide_all_trades(approved: bool) -> list[dict[str, Any]]:
    trade_ids = list(state.pending_trades.keys())
    results = []
    for tid in trade_ids:
        res = await decide_trade(approved=approved, trade_id=tid)
        results.append(res)
    return results


async def execute_manual_sell(asset: str, percent: float, pin: str) -> dict[str, Any]:
    asset = asset.upper().strip()
    if asset == "USDT":
        return {"status": "error", "message": "Cannot sell USDT for USDT."}

    if pin != state.auth_pin:
        return {"status": "error", "message": "Invalid PIN code."}

    block_reason = execution_block_reason()
    if block_reason:
        return {"status": "error", "message": block_reason}

    total_qty = state.portfolio_balances.get(asset, 0.0)
    if total_qty <= 0:
        return {"status": "error", "message": f"No {asset} balance available in portfolio."}

    percent = max(1.0, min(100.0, float(percent)))
    raw_qty = total_qty * (percent / 100.0)

    pair = f"{asset}USDT"
    curr_price = state.prices.get(pair, 0.0)
    if curr_price <= 0 and state.binance_client:
        try:
            ticker = await state.binance_client.get_symbol_ticker(symbol=pair)
            curr_price = float(ticker.get("price", 0.0))
        except Exception as e:
            logger.warning(f"Could not fetch ticker for {pair}: {e}")

    if curr_price <= 0:
        return {"status": "error", "message": f"Unable to determine current price for {pair}."}

    # Validate against exchange filters & minNotional
    ex_valid, adj_qty, adj_usdt, ex_reason = format_and_validate_order(
        pair, "SELL", raw_qty * curr_price, curr_price, raw_qty
    )
    if not ex_valid:
        return {"status": "error", "message": ex_reason}

    order_id = "SIMULATED_MANUAL_SELL"
    exec_price = curr_price
    exec_usdt = adj_usdt

    if state.binance_client:
        try:
            logger.info(f"Executing MANUAL SELL on Binance: {adj_qty} {pair}")
            order = await signed_call(
                state.binance_client,
                "create_order",
                symbol=pair,
                side='SELL',
                type='MARKET',
                quantity=adj_qty
            )
            order_id = str(order.get('orderId', ''))
            exec_price, real_qty, real_usdt = extract_actual_order_price(order, curr_price)
            if real_usdt > 0:
                exec_usdt = real_usdt
            logger.info(f"Manual Binance sell executed: {order_id} at avg fill price ${exec_price:.4f}")
        except Exception as e:
            logger.error(f"Manual Binance sell failed: {e}")
            return {"status": "error", "message": f"Binance error: {e}"}

    # Calculate realized PnL using actual executed price
    cost_basis = state.cost_bases.get(pair, 0.0)
    realized_pnl_usdt = 0.0
    realized_pnl_percent = 0.0
    if cost_basis > 0 and exec_price > 0:
        realized_pnl_usdt = round((exec_price - cost_basis) * adj_qty, 2)
        realized_pnl_percent = round(((exec_price - cost_basis) / cost_basis) * 100, 2)
        logger.info(f"Manual sell PnL for {pair}: ${realized_pnl_usdt:+.2f} ({realized_pnl_percent:+.2f}%)")

    await log_trade(
        pair,
        "SELL",
        exec_usdt,
        exec_price,
        "EXECUTED",
        order_id,
        is_testnet=state.testnet,
        realized_pnl_usdt=realized_pnl_usdt,
        realized_pnl_percent=realized_pnl_percent
    )

    if state.binance_client:
        await sync_binance_balances()
    else:
        # Update local portfolio state in simulated mode
        state.portfolio_balances[asset] = max(0.0, total_qty - adj_qty)
        state.usdt_balance += exec_usdt

    await refresh_cost_bases()
    asyncio.create_task(refresh_asset_performance())
    await broadcast_state()

    return {
        "status": "success",
        "pair": pair,
        "sold_qty": adj_qty,
        "amount_usdt": adj_usdt,
        "price": curr_price,
        "order_id": order_id,
        "realized_pnl_usdt": realized_pnl_usdt,
        "realized_pnl_percent": realized_pnl_percent
    }

async def execute_manual_buy(asset: str, usdt_amount: float, pin: str) -> dict[str, Any]:
    """
    Executes a manual market BUY order for a specified USDT amount.
    Validates auth PIN, risk manager rules, minNotional, and executes order on Binance.
    """
    if pin != state.auth_pin:
        return {"status": "error", "message": "Invalid Auth PIN."}

    block_reason = execution_block_reason()
    if block_reason:
        return {"status": "error", "message": block_reason}

    asset = asset.upper().replace("USDT", "").strip()
    pair = f"{asset}USDT"
    try:
        usdt_amount = float(usdt_amount)
    except (ValueError, TypeError):
        return {"status": "error", "message": "Invalid USDT amount."}

    if usdt_amount < 5.0:
        return {"status": "error", "message": "Minimum buy order value is $5.00 USDT."}

    # Validate against Risk Manager rules
    await risk_manager.refresh_daily_spend(state.testnet, force=True)
    valid, reason = risk_manager.validate_trade("BUY", usdt_amount, state.usdt_balance)
    if not valid:
        return {"status": "error", "message": f"Risk Manager blocked trade: {reason}"}

    curr_price = state.prices.get(pair, 0.0)
    if curr_price <= 0 and state.binance_client:
        try:
            ticker = await state.binance_client.get_symbol_ticker(symbol=pair)
            curr_price = float(ticker.get("price", 0.0))
        except Exception as e:
            logger.warning(f"Could not fetch ticker for {pair}: {e}")

    if curr_price <= 0:
        return {"status": "error", "message": f"Unable to determine current price for {pair}."}

    raw_qty = usdt_amount / curr_price
    ex_valid, adj_qty, adj_usdt, ex_reason = format_and_validate_order(
        pair, "BUY", usdt_amount, curr_price, raw_qty
    )
    if not ex_valid:
        return {"status": "error", "message": ex_reason}

    order_id = "SIMULATED_MANUAL_BUY"
    exec_price = curr_price
    exec_usdt = adj_usdt

    if state.binance_client:
        try:
            logger.info(f"Executing MANUAL BUY on Binance: ${adj_usdt:.2f} USDT of {pair}")
            order = await signed_call(
                state.binance_client,
                "create_order",
                symbol=pair,
                side='BUY',
                type='MARKET',
                quoteOrderQty=adj_usdt
            )
            order_id = str(order.get('orderId', ''))
            exec_price, real_qty, real_usdt = extract_actual_order_price(order, curr_price)
            if real_usdt > 0:
                exec_usdt = real_usdt
            logger.info(f"Manual Binance buy executed: {order_id} at avg fill price ${exec_price:.4f}")
        except Exception as e:
            logger.error(f"Manual Binance buy failed: {e}")
            return {"status": "error", "message": f"Binance error: {e}"}

    await log_trade(
        pair,
        "BUY",
        exec_usdt,
        exec_price,
        "EXECUTED",
        order_id,
        is_testnet=state.testnet
    )

    if state.binance_client:
        await sync_binance_balances()
    else:
        # Update local portfolio state in simulated mode
        bought_qty = exec_usdt / exec_price
        state.portfolio_balances[asset] = state.portfolio_balances.get(asset, 0.0) + bought_qty
        state.usdt_balance = max(0.0, state.usdt_balance - exec_usdt)

    await refresh_cost_bases()
    asyncio.create_task(refresh_asset_performance())
    await broadcast_state()

    return {
        "status": "success",
        "pair": pair,
        "bought_usdt": round(exec_usdt, 2),
        "bought_qty": round(exec_usdt / exec_price, 6),
        "price": round(exec_price, 4),
        "order_id": order_id
    }

async def sync_binance_2026_trades(client=None, pairs: list[str] | None = None) -> dict[str, Any]:
    """
    Backfills all real Binance transaction fills from 2026-01-01T00:00:00Z to present
    into the local SQLite database and reconciles accurate cost bases and realized PnL.
    """
    active_client = client or state.binance_client
    if not active_client:
        return {"status": "error", "message": "Binance client is not connected."}

    # 2026-01-01T00:00:00Z in milliseconds: 1767225600000
    start_time_ms = 1767225600000
    raw_pairs = pairs or state.favorite_pairs or ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
    target_pairs = list(dict.fromkeys(raw_pairs))

    total_imported = 0
    from engine.db import deduplicate_trade_history, log_trade, order_exists

    for pair in target_pairs:
        try:
            trades = await active_client.get_my_trades(symbol=pair, startTime=start_time_ms, limit=500)
            if not trades:
                continue

            for t in trades:
                oid = str(t.get("orderId", ""))
                tid = str(t.get("id", ""))
                trade_ref = f"{oid}_{tid}" if oid and tid else (oid or tid)
                if not trade_ref:
                    continue

                if await order_exists(trade_ref, is_testnet=state.testnet):
                    continue

                is_buyer = bool(t.get("isBuyer"))
                action = "BUY" if is_buyer else "SELL"
                qty = float(t.get("qty", 0.0))
                price = float(t.get("price", 0.0))
                quote_qty = float(t.get("quoteQty", 0.0)) or (qty * price)
                trade_time = float(t.get("time", 0.0)) / 1000.0

                await log_trade(
                    pair=pair,
                    action=action,
                    amount_usdt=round(quote_qty, 2),
                    price=price,
                    status="EXECUTED",
                    order_id=trade_ref,
                    is_testnet=state.testnet,
                    timestamp=trade_time
                )
                total_imported += 1
        except Exception as e:
            logger.warning(f"Error syncing 2026 trades for {pair}: {e}")

    await deduplicate_trade_history(state.testnet)
    await refresh_asset_performance()
    await refresh_cost_bases()
    await risk_manager.refresh_daily_spend(state.testnet)
    await broadcast_state()
    logger.info(f"Synchronized 2026 Binance trade ledger: {total_imported} new fills imported.")
    return {"status": "ok", "imported": total_imported}

