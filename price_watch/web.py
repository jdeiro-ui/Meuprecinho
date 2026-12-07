"""Auxiliares compartilhados pelas rotas: templates, sessão e autenticação."""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from .config import get_settings
from .db import get_db
from .models import User
from .affiliate import click_sig
from .pricing import format_brl
from .telegram import manager

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=BASE / "templates")
DB = Annotated[Session, Depends(get_db)]


def _ago(dt: datetime | None) -> str:
    if dt is None:
        return "nunca"
    if dt.tzinfo is None:  # SQLite devolve sem fuso
        dt = dt.replace(tzinfo=UTC)
    s = int((datetime.now(UTC) - dt).total_seconds())
    if s < 60:
        return "agora"
    if s < 3600:
        return f"há {s // 60} min"
    if s < 86400:
        return f"há {s // 3600} h"
    return f"há {s // 86400} d"


_TZ = ZoneInfo(get_settings().TIMEZONE)


def _local(dt: datetime | None, fmt: str = "%d/%m %H:%M") -> str:
    """Data no fuso do usuário (o banco guarda em UTC, às vezes sem fuso)."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(_TZ).strftime(fmt)


templates.env.globals["asset_v"] = int((BASE / "static/style.css").stat().st_mtime)
templates.env.globals["products_open"] = lambda me: bool(me and (me.is_admin or get_settings().PRODUCTS_FOR_USERS))
templates.env.filters["local"] = _local
templates.env.globals["buy_link"] = lambda p: f"/r/{p.id}?s={click_sig(p.id)}"
templates.env.filters["brl"] = format_brl
templates.env.filters["ago"] = _ago


class LoginRequired(Exception):
    pass


class AdminRequired(Exception):
    pass


class ProductsClosed(Exception):
    """Monitor de lojas (Produtos) fechado para convidados no soft launch."""


DISCLOSURE = ("O Gerto é gratuito. Compras feitas pelos links do app podem gerar créditos "
              "(comissão) para o Gerto, sem custo extra para você.")
templates.env.globals["disclosure"] = DISCLOSURE

# Selo da loja: inicial + cor (sem logos de terceiros)
_STORE_COLORS = {"amazon": ("#232f3e", "#ff9900"), "mercado livre": ("#ffe600", "#2d3277"),
                 "magalu": ("#0086ff", "#ffffff"), "shopee": ("#ee4d2d", "#ffffff"),
                 "aliexpress": ("#e62e04", "#ffffff"), "kabum!": ("#ff6500", "#ffffff"),
                 "americanas": ("#e60014", "#ffffff"), "casas bahia": ("#0033a0", "#ffffff"),
                 "netshoes": ("#5a2d82", "#ffffff"), "carrefour": ("#1e4b9b", "#ffffff"),
                 "submarino": ("#0068b3", "#ffffff"), "pichau": ("#c3002f", "#ffffff"),
                 "terabyte": ("#111111", "#ffffff"), "fast shop": ("#e3001b", "#ffffff")}
_FALLBACK = [("#2f5bea", "#ffffff"), ("#0f8a5f", "#ffffff"), ("#7a3cd6", "#ffffff"), ("#c2410c", "#ffffff")]


def store_badge(name: str | None) -> dict:
    name = (name or "Loja").strip()
    bg, fg = _STORE_COLORS.get(name.lower()) or _FALLBACK[sum(map(ord, name)) % len(_FALLBACK)]
    return {"letter": (name[:1] or "L").upper(), "bg": bg, "fg": fg, "name": name}


def _slug(text: str | None) -> str:
    import unicodedata
    plain = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:60] or "oferta"


templates.env.globals["store_badge"] = store_badge
templates.env.filters["slug"] = _slug


def require_user(request: Request) -> int:
    uid = request.session.get("uid")
    if not uid:
        raise LoginRequired
    return uid


def current_user(request: Request, db: Annotated[Session, Depends(get_db)]) -> User:
    user = db.get(User, require_user(request))
    if user is None:  # conta removida com a sessão ainda aberta
        request.session.clear()
        raise LoginRequired
    if user.is_admin and request.session.get("guest_view"):
        # Modo convidado do administrador: vale só nesta requisição e nunca é gravado no banco
        set_committed_value(user, "is_admin", False)
    request.state.user = user
    return user


def require_admin(user: Annotated[User, Depends(current_user)]) -> User:
    if not user.is_admin:
        raise AdminRequired
    return user


def products_gate(user: Annotated[User, Depends(current_user)]) -> None:
    if not (user.is_admin or get_settings().PRODUCTS_FOR_USERS):
        raise ProductsClosed


Auth = Depends(current_user)
AdminOnly = Depends(require_admin)
Me = Annotated[User, Depends(current_user)]


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("flash", request.session.pop("flash", None))
    ctx.setdefault("tg", manager)
    ctx.setdefault("me", getattr(request.state, "user", None))
    return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, msg: str, kind: str = "ok") -> None:
    request.session["flash"] = {"msg": msg, "kind": kind}


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)
