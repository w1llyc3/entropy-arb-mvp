"""FastAPI panel for the SNDK Entropy ↔ Lighter probe.

Binds nowhere by itself. ``python3 -m web`` listens on 127.0.0.1 only.
Secrets stay in the server ``.env`` and are scrubbed from every response.
Starting the panel does not arm live trading. Confirm admits an id and then
calls ``Engine.execute_confirmed``. Outside US RTH a human confirm waits
for a second 「强制确认」. ``auto_confirm`` can send an open or a
close-on-revert at any clock time without that click, and it still
defaults off. Arming outside US RTH waits for a second 「强制启动」
only when the task has ``rth_only`` on; a new task defaults that flag off.
Manual flatten (``POST /api/flatten``) is reduce-only and is allowed
outside RTH without that second click; a person still confirms the modal.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

from entropy_arb.config import HEDGE_VENUES

from web.basis import build_basis
from web.recorder_ctl import RecorderControl, RecorderError
from web.report import assemble_status, run_analyze
from web.session import ProbeError, ProbeSession

_INDEX = Path(__file__).with_name("index.html")
_SYMBOL = re.compile(r"^[A-Z0-9]{1,16}$")


class StartIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    symbol: str = "SNDK"
    hedge: str = "lighter"
    force_start_outside_rth: bool = False


def normalize_symbol(value: str) -> str:
    text = (value or "").strip().upper()
    if not _SYMBOL.fullmatch(text):
        raise HTTPException(
            status_code=400,
            detail="symbol must be 1–16 letters or digits")
    return text


def normalize_hedge(value: str) -> str:
    key = (value or "").strip().lower()
    for venue in HEDGE_VENUES:
        if venue == key:
            return venue
    raise HTTPException(
        status_code=400,
        detail=f"hedge must be one of: {', '.join(HEDGE_VENUES)}")


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    midline_bps: float = -1.7
    upper_bps: float = 1.0
    lower_bps: float = 1.0
    order_notional_usd: float = 11.0
    max_position_usd: float = 11.0
    mode: str = "record"
    manual_confirm: bool = True
    auto_confirm: bool = False
    auto_confirm_max_usd: Optional[float] = None
    auto_daily_max_notional_usd: Optional[float] = None
    auto_daily_max_count: Optional[float] = None
    sizing_mode: str = "cash"
    margin_safety: float = 0.80
    rth_only: bool = False


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="allow")


def _probe(exc: ProbeError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc))


def _recorder(exc: RecorderError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc))


def create_app(root: Optional[Path] = None, command_builder=None,
               now=None, account_reader=None, executor=None) -> FastAPI:
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    ctl = RecorderControl(root, command_builder=command_builder)
    session = ProbeSession(root, ctl, now=now, account_reader=account_reader,
                           executor=executor)
    app = FastAPI(
        title="SNDK Entropy Lighter probe",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.root = root
    app.state.ctl = ctl
    app.state.session = session

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(
            _INDEX.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store"},
        )

    def _status() -> dict:
        try:
            proc = ctl.snapshot()
        except Exception as exc:
            proc = {
                "running": False,
                "paused": False,
                "warnings": [
                    "recorder status unavailable "
                    f"({type(exc).__name__})"
                ],
                "log_tail": [],
            }
        base = assemble_status(root, proc)
        base["paused"] = bool(proc.get("paused"))
        return session.overlay(base)

    @app.get("/api/probe")
    def probe_defaults() -> dict:
        return session.defaults()

    @app.get("/api/status")
    def status() -> dict:
        return _status()

    @app.post("/api/task")
    def save_task(body: TaskIn) -> dict:
        try:
            return session.save_task(body.model_dump())
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/task/clear")
    def clear_task() -> dict:
        try:
            return session.clear_task()
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/start")
    def start_record_only(body: StartIn) -> dict:
        """Record-only start. Extra fields such as a live flag are ignored."""
        symbol = normalize_symbol(body.symbol)
        hedge = normalize_hedge(body.hedge)
        try:
            info = ctl.start(symbol, hedge)
        except RecorderError as exc:
            _recorder(exc)
        spec = session.task()
        if spec and spec.get("mode") != "live":
            session._mark_armed(spec, False)
        return info

    @app.post("/api/session/start")
    def session_start(body: Optional[StartIn] = Body(default=None)) -> dict:
        """Start the saved task. An empty body is a normal start.

        ``force_start_outside_rth`` is the only field this route reads.
        Symbol and hedge stay on the saved task. Record mode ignores the flag.
        """
        force = bool(body.force_start_outside_rth) if body is not None else False
        try:
            return session.start(force_start_outside_rth=force)
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/pause")
    def pause() -> dict:
        try:
            return session.pause()
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/stop")
    def stop() -> dict:
        try:
            return session.stop()
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/reconcile")
    def reconcile() -> dict:
        try:
            return session.reconcile()
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/confirm")
    def confirm(body: ConfirmIn) -> dict:
        try:
            return session.admit_confirm(body.model_dump())
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/confirm/cancel")
    def confirm_cancel() -> dict:
        try:
            return session.cancel_confirm()
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/flatten")
    def flatten(body: ConfirmIn) -> dict:
        """Reduce-only flatten. Requires confirm=true. Refuses a flat book."""
        try:
            return session.admit_flatten(body.model_dump())
        except ProbeError as exc:
            _probe(exc)

    @app.post("/api/analyze")
    def analyze() -> dict:
        return run_analyze(root)

    @app.get("/api/basis")
    def basis(hours: float = 0.0) -> JSONResponse:
        """Historical minute chart. Polled by the page; not a push feed."""
        if hours != hours or hours < 0 or hours > 24 * 366:
            hours = 0.0
        return JSONResponse(
            build_basis(root, hours=hours),
            headers={"Cache-Control": "no-store"},
        )

    return app


app = create_app()
