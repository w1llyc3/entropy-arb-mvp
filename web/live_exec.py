"""Place one admitted dual-leg probe through the CLI engine.

The panel recorder stays ``--record-only``. This module is the only order
path the confirm button and the manual flatten button use. Both call
``Engine.execute_confirmed`` (or ``execute_reduce_legs`` when the book is
not one symmetric overlap) with ``reduce_only`` on a flatten. A blank
confirm id never reaches a venue.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import aiohttp

from entropy_arb.book import sync_size_grid
from entropy_arb.config import load_config
from entropy_arb.engine import Engine
from web.accounts import missing_live_env
from web.probe import MIN_ORDER_USD

_BOOK_WAIT_SEC = 12.0


def execute_admitted(req: dict) -> dict:
    """Synchronous entry used by the panel. Refuses before any network if
    the confirm id is missing. Opens must clear the $10.50 venue floor;
    a reduce-only close or flatten is not ceiled up to that floor."""
    confirm_id = str((req or {}).get("confirm_id") or "").strip()
    if not confirm_id:
        raise RuntimeError("refusing order without an admitted confirm id")
    order = float(req.get("order_notional_usd") or 0.0)
    position = float(req.get("max_position_usd") or 0.0)
    reduce_only = bool(req.get("reduce_only"))
    if not reduce_only and order + 1e-9 < MIN_ORDER_USD:
        raise RuntimeError(
            f"probe order is below the ${MIN_ORDER_USD:.2f} venue floor")
    if order <= 0 or position <= 0:
        raise RuntimeError("probe caps must be positive")
    kind = str(req.get("flatten_kind") or "")
    if reduce_only and kind == "legs":
        legs = req.get("flatten_legs")
        if not isinstance(legs, list) or not legs:
            raise RuntimeError("flatten requires a position qty")
        for leg in legs:
            if not isinstance(leg, dict):
                raise RuntimeError("flatten requires a position qty")
            try:
                qty = float(leg.get("qty"))
            except (TypeError, ValueError):
                raise RuntimeError("flatten requires a position qty")
            if qty <= 0 or leg.get("venue") not in ("entropy", "lighter"):
                raise RuntimeError("flatten requires a position qty")
    elif reduce_only:
        try:
            close_qty = float(req.get("close_qty"))
        except (TypeError, ValueError):
            raise RuntimeError("close requires a position qty")
        if close_qty <= 0:
            raise RuntimeError("close requires a position qty")
    # ``order`` and ``position`` are locals of this function. ``_route``
    # runs in its own scope, so the caps have to be passed in. Reading
    # them there by name raised NameError before any venue send.
    return asyncio.run(_route(req, confirm_id, order, position))


async def _route(req: dict, confirm_id: str, order: float, position: float) -> dict:
    """Apply the admitted caps, then send. ``order`` and ``position`` are
    the floats ``execute_admitted`` already checked."""
    root = Path(req["root"])
    if missing_live_env(root):
        return _idle(confirm_id, "credentials incomplete")
    cfg_path = root / ".web" / "probe.yaml"
    env_path = root / ".env"
    cfg = load_config(str(cfg_path), str(env_path),
                      symbol="SNDK", hedge_venue="lighter")
    cfg.max_order_notional = order
    cfg.entropy.cap_usd = position
    cfg.hedge.cap_usd = position
    eng = Engine(cfg, record_only=False)
    eng.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(
        keepalive_timeout=75.0, ttl_dns_cache=300))
    tasks = []
    try:
        eng.entropy = eng._make_venue(cfg.entropy)
        eng.hedge = eng._make_venue(cfg.hedge)
        eng.venues = {"entropy": eng.entropy, "hedge": eng.hedge}
        await asyncio.gather(eng.entropy.load_market(), eng.hedge.load_market())
        if not cfg.creds_complete:
            return _idle(confirm_id, "credentials incomplete")
        eng.entropy.init_signer()
        eng.hedge.init_signer()
        eng._step, eng._min_base, eng._min_notional = sync_size_grid(
            eng.entropy, eng.hedge, cfg.min_order_notional)
        for venue in eng.venues.values():
            tasks += venue.start_tasks(eng.stop, eng._update_evt.set, True)
        fresh = await _wait_books(eng)
        if not fresh:
            return _idle(confirm_id, "books not fresh")
        if str(req.get("flatten_kind") or "") == "legs":
            result = await eng.execute_reduce_legs(
                confirm_id=confirm_id,
                legs=list(req.get("flatten_legs") or []),
            )
        else:
            result = await eng.execute_confirmed(
                direction=str(req.get("direction") or ""),
                confirm_id=confirm_id,
                cap_notional=float(req.get("order_notional_usd") or order),
                reduce_only=bool(req.get("reduce_only")),
                close_qty=(float(req["close_qty"])
                           if req.get("reduce_only") else None),
            )
        if result.get("sent") and result.get("entropy_fee_bps") is None:
            fee = await _entropy_fee(eng, result)
            if fee is not None:
                result["entropy_fee_bps"] = fee
        return result
    finally:
        eng.request_stop()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for venue in (eng.venues or {}).values():
            closer = getattr(venue, "close", None)
            if closer is None:
                continue
            try:
                await closer()
            except Exception:
                pass
        await eng.session.close()


async def _wait_books(eng: Engine) -> bool:
    deadline = time.time() + _BOOK_WAIT_SEC
    while time.time() < deadline:
        ready = True
        for venue in eng.venues.values():
            if not venue.book.is_fresh(eng.cfg.staleness_sec):
                ready = False
            if not venue.ready_to_trade():
                ready = False
        if ready:
            return True
        await asyncio.sleep(0.2)
    return False


async def _entropy_fee(eng: Engine, result: dict):
    """Read the Entropy leg fee from the venue that already filled, if it can."""
    venue = eng.entropy
    reader = getattr(venue, "recent_fill_fee_bps", None)
    if reader is None:
        return None
    try:
        return await reader()
    except Exception:
        return None


def _idle(confirm_id: str, error: str) -> dict:
    return {
        "ok": False, "routed": False, "sent": False, "halted": False,
        "confirm_id": confirm_id, "error": error,
        "buy_fill": 0.0, "sell_fill": 0.0, "net_base": 0.0,
        "entropy_fee_bps": None, "status": error,
    }
