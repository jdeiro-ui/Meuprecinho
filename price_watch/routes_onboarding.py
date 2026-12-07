"""Boas-vindas: como o app funciona, primeiro alerta e onde receber os avisos (uma vez, após o cadastro)."""

import asyncio

from fastapi import APIRouter, Form, Request
from sqlalchemy import select

from . import item_rules, push
from .models import Offer, PushSubscription, Rule, utcnow
from .offers import RETENTION, search_keyword
from .pricing import parse_brl
from .telegram import manager
from .web import DB, Auth, Me, back, flash, render

router = APIRouter(dependencies=[Auth])


def ideas(db, limit: int = 6, skip: set[str] = frozenset()) -> list[dict]:
    """Ideias de alerta a partir das ofertas recentes: {"label": "kindle 16gb", "offer": Offer}.
    skip: palavras-chave que a pessoa já tem (não sugere de novo)."""
    seen, out = {k.lower() for k in skip}, []
    for o in db.scalars(select(Offer).where(Offer.updated_at >= utcnow() - RETENTION)
                        .order_by(Offer.image.desc(), Offer.seen_count.desc(), Offer.updated_at.desc()).limit(80)):
        kw = item_rules.keyword_for(o.title)  # o essencial do produto: "kindle + 16gb"
        label = (kw.replace(" + ", " ") if kw else " ".join(o.title.split()[:4]))[:32].lower()
        if label in seen or label.startswith("oferta ") or search_keyword(label) in seen:
            continue
        seen.add(label)
        out.append({"label": label, "offer": o})
        if len(out) >= limit:
            break
    return out


def suggestions(db, limit: int = 6) -> list[str]:
    return [i["label"] for i in ideas(db, limit)]


def progress(db, me) -> dict:
    """Primeiros passos que dá para saber no servidor (a instalação do app o navegador informa)."""
    has_rule = db.scalar(select(Rule.id).where(Rule.user_id == me.id).limit(1)) is not None
    has_push = db.scalar(select(PushSubscription.id).where(PushSubscription.user_id == me.id).limit(1)) is not None
    notify = has_push or (bool(me.telegram_chat_id) and me.notify_channel in ("telegram", "both"))
    return {"rule": has_rule, "notify": notify}


@router.get("/bem-vindo")
def welcome(request: Request, db: DB, me: Me, passo: int = 1):
    step = min(max(passo, 1), 3)
    rules = db.scalars(select(Rule).where(Rule.user_id == me.id).order_by(Rule.id.desc()).limit(5)).all()
    return render(request, "bem_vindo.html", step=step, rules=rules, ideas=suggestions(db) if step == 2 else [],
                  push_ok=push.available())


@router.post("/bem-vindo/alerta")
async def welcome_alert(request: Request, db: DB, me: Me, q: str = Form(""), max_price: str = Form("")):
    keyword = search_keyword(q)
    if not keyword:
        flash(request, "Escreva o nome do produto que você procura", "err")
        return back("/bem-vindo?passo=2")
    if db.scalar(select(Rule.id).where(Rule.user_id == me.id, Rule.keyword == keyword)) is None:
        db.add(Rule(user_id=me.id, keyword=keyword, max_price_cents=parse_brl(max_price)))
        db.commit()
        await asyncio.to_thread(manager.reload)
    flash(request, f"Alerta criado: avisamos quando aparecer “{q.strip()}”")
    return back("/bem-vindo?passo=2")


@router.post("/bem-vindo/fim")
def welcome_done(request: Request, db: DB, me: Me):
    if me.onboarded_at is None:
        me.onboarded_at = utcnow()
        db.commit()
    flash(request, "Tudo pronto! Estas são as ofertas de agora.")
    return back("/ofertas")
