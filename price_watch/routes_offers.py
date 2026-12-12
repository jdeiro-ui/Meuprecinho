"""Aba Ofertas: feed das promoções dos canais monitorados."""

import asyncio
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy import select

from . import item_rules, offers, routes_onboarding as onboarding
from .models import Offer, OfferReport, Rule
from .telegram import manager
from .web import DB, Auth, Me, back, flash, render
from .pricing import format_brl, parse_brl

router = APIRouter(dependencies=[Auth])
PAGE = 40


@router.get("/ofertas")
def feed_page(request: Request, db: DB, me: Me, q: str = "", loja: str = "", p: int = 0, cat: str = ""):
    p = max(p, 0)
    cat = cat if cat in offers.CATEGORY_LABELS else ""
    items = offers.feed(db, q.strip(), loja, limit=PAGE + 1, offset=p * PAGE, category=cat)
    keyword = offers.search_keyword(q)
    has_rule = bool(keyword and db.scalar(select(Rule.id).where(Rule.user_id == me.id, Rule.keyword == keyword)))
    return render(request, "ofertas.html", offers=items[:PAGE], more=len(items) > PAGE, page=p, q=q, loja=loja,
                  keyword=keyword, has_rule=has_rule,
                  firsts=None if me.is_admin else onboarding.progress(db, me),
                  stores=offers.stores_in_feed(db), cat=cat, n_coupons=offers.count_coupons(db), cats=offers.categories_in_feed(db), diag=offers.stats() if me.is_admin else None)


@router.post("/ofertas/regra")
async def rule_from_search(request: Request, db: DB, me: Me, q: str = Form(""), max_price: str = Form(""),
                           next: str = Form("")):
    keyword = offers.search_keyword(q)
    to = next if next.startswith("/") and not next.startswith("//") else "/ofertas?q=" + quote(q.strip())
    if not keyword:
        return back(to)
    if db.scalar(select(Rule.id).where(Rule.user_id == me.id, Rule.keyword == keyword)) is None:
        db.add(Rule(user_id=me.id, keyword=keyword, max_price_cents=parse_brl(max_price)))
        db.commit()
        await asyncio.to_thread(manager.reload)
    flash(request, f"Pronto: você será avisado quando aparecer “{q.strip()}”")
    return back(to)


@router.get("/oferta/{ref}")
def offer_page(request: Request, db: DB, me: Me, ref: str):
    """Página da oferta: /oferta/123-nome-do-produto (o nome é só para o link ficar legível)."""
    head = ref.split("-", 1)[0]
    o = db.get(Offer, int(head)) if head.isdigit() else None
    if o is None:
        flash(request, "Essa oferta não está mais disponível", "err")
        return back("/ofertas")
    reported = db.scalar(select(OfferReport.id).where(OfferReport.offer_id == o.id,
                                                      OfferReport.user_id == me.id)) is not None
    others = offers.other_stores(db, o)
    return render(request, "oferta.html", o=o, similar=[s for s in offers.similar(db, o) if s not in others],
                  others=others, reported=reported)


@router.post("/oferta/{offer_id}/acabou")
def offer_expired(request: Request, db: DB, me: Me, offer_id: int):
    o = db.get(Offer, offer_id)
    if o is None:
        return back("/ofertas")
    gone = offers.report_expired(db, o, me)
    flash(request, "Obrigado! A oferta saiu da lista." if gone else "Obrigado! Vamos conferir com outros avisos.")
    return back(f"/oferta/{o.id}")


@router.get("/cupons")
def coupons_page(request: Request, db: DB, me: Me, loja: str = ""):
    items = offers.coupons(db, loja)
    stores = sorted({o.store for o in offers.coupons(db)})
    return render(request, "cupons.html", items=items, loja=loja, stores=stores)


@router.get("/ofertas/img/{offer_id}")
def offer_image(offer_id: int):
    path = offers.image_path(offer_id)
    if not path.is_file():
        return Response(status_code=404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


@router.get("/o/{offer_id}")
def offer_go(db: DB, offer_id: int):
    """Abre a loja (e conta o clique). O endereço vem só do que o app guardou da mensagem."""
    o = db.get(Offer, offer_id)
    if o is None:
        return RedirectResponse("/ofertas", status_code=303)
    o.clicks += 1
    db.commit()
    return RedirectResponse(o.url, status_code=302)


@router.post("/ofertas/{offer_id}/seguir")
async def offer_follow(request: Request, db: DB, me: Me, offer_id: int):
    """Cria uma regra para avisar quando esse produto aparecer de novo (até o preço da oferta)."""
    o = db.get(Offer, offer_id)
    keyword = item_rules.keyword_for(o.title) if o else None
    if not keyword:
        flash(request, "Não consegui montar uma regra para essa oferta; crie a sua em Regras", "err")
        return back("/ofertas")
    if db.scalar(select(Rule).where(Rule.user_id == me.id, Rule.keyword == keyword)) is None:
        db.add(Rule(user_id=me.id, keyword=keyword, max_price_cents=o.price_cents))
        db.commit()
        await asyncio.to_thread(manager.reload)
    until = f" até {format_brl(o.price_cents)}" if o.price_cents else ""
    flash(request, f"Pronto: você será avisado quando aparecer{until}")
    return back("/ofertas")
