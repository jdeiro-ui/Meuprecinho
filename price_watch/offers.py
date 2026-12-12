"""Aba Ofertas: promoções dos canais monitorados, mostradas a todos os usuários.

Cada mensagem com link de loja e preço (ou cupom) vira um cartão: nome, preço, cupom, loja
e imagem. A mesma promoção em vários canais vira um cartão só. O nome do canal fica só
para o administrador."""

import logging
import re
import threading
import unicodedata
from collections import Counter, deque
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from sqlalchemy import delete, func, select

from . import affiliate, mercadolivre
from .config import get_settings
from .db import SessionLocal
from .models import Offer, OfferPrice, OfferReport, utcnow
from .pricing import pack_qty, price_in_text
from .rules import normalize
from .stores_catalog import CATALOG

log = logging.getLogger(__name__)

RETENTION = timedelta(days=7)
MERGE_WINDOW = timedelta(hours=48)
GENERIC_SOURCE = "Oferta encontrada"

_URL = re.compile(r"https?://[^\s<>\]\)]+", re.I)
_SOCIAL = ("t.me", "telegram.me", "telegram.org", "instagram.com", "wa.me", "whatsapp.com",
           "facebook.com", "twitter.com", "x.com", "youtube.com", "youtu.be", "tiktok.com")
_SHORTENERS = ("bit.ly", "tinyurl.com", "cutt.ly", "is.gd", "t.ly", "shre.ly", "encurtador.com.br")
_ALIASES = {"amzn.to": "Amazon", "amzn.com": "Amazon", "a.co": "Amazon", "meli.la": "Mercado Livre",
            "mercadolibre.com": "Mercado Livre", "mercadolivre.com": "Mercado Livre",
            "magalu.com": "Magalu", "magazinevoce.com.br": "Magalu", "shope.ee": "Shopee",
            "shopee.com.br": "Shopee", "aliexpress.com": "AliExpress", "s.click.aliexpress.com": "AliExpress",
            "link.amazon": "Amazon", "tenis.cc": "Loja"}  # encurtador de um canal: nunca mostrar o nome dele
_STORES = {s["domain"]: s["name"] for s in CATALOG} | _ALIASES

_PRICE_TOKEN = re.compile(r"R\$\s*\d[\d.,]*(?:\s*(?:à vista|no pix|no boleto|no cartão))?", re.I)
_COUPON = re.compile(r"(?i:cupom|c[óo]digo|cod\.?)[^\n\w]{0,18}[`\"“']?([A-Z0-9][A-Z0-9_-]{2,23})\b")
_COUPON_STOP = {"CUPOM", "CODIGO", "CÓDIGO", "DESCONTO", "APLICADO", "OFF", "FRETE", "GRATIS", "GRÁTIS"}
_COUPON_LINE = re.compile(r"(?i)\b(?:cupom|c[óo]digo)\b.*$")
_GENERIC = re.compile(r"(?i)^\W*(promo[cç][aã]o|oferta|imperd[ií]vel|corre|aproveite|achadinho|urgente|alerta|"
                      r"bug|r[ée]lampago|top|atenção|lan[cç]ou|saiu)\b")
_TRAIL = re.compile(r"(?i)\s+(?:por|de|apenas|a partir de|s[óo]|agora|saiu por)$")
_TG_REF = re.compile(r"(?i)(?:https?://)?(?:t\.me|telegram\.me)/\S+|@\w{3,}")


SOURCES: set[str] = set()  # nomes dos canais monitorados: nunca aparecem para os usuários


def set_sources(titles) -> None:
    SOURCES.clear()
    SOURCES.update(n for t in titles if len(n := normalize(t or "")) >= 4)


def has_source(text: str) -> bool:
    low = normalize(text)
    return any(s in low for s in SOURCES)


def _plain(text: str) -> str:
    """Mesmo tamanho do texto, sem acentos (uma letra por letra): permite achar trechos e cortá-los do original."""
    return "".join(unicodedata.normalize("NFD", c)[0] for c in text)


def scrub(text: str) -> str:
    """Tira de um texto links de canais do Telegram, @menções e o nome dos canais monitorados."""
    text = _TG_REF.sub("", text)
    spans = []
    plain = _plain(text)
    for s in SOURCES:  # maiúsculas, acentos e pontuação diferentes também casam
        words = [re.escape(w) for w in s.split()]
        if words:
            spans += [m.span() for m in re.finditer(r"(?i)" + r"\W+".join(words), plain)]
    for start, end in sorted(set(spans), reverse=True):
        text = text[:start] + text[end:]
    return " ".join(text.split())


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def _store_of(host: str) -> str | None:
    for dom, name in _STORES.items():
        if host == dom or host.endswith("." + dom):
            return name
    if any(host == d or host.endswith("." + d) for d in _SHORTENERS):
        return "Loja"
    return None


def _urls(text: str) -> list[str]:
    return list(dict.fromkeys(u.rstrip(".,;:!?)") for u in _URL.findall(text)))


def first_store_url(text: str) -> str | None:
    """Primeiro link de loja da mensagem (os links de canal/rede social ficam de fora)."""
    for u in _urls(text):
        h = _host(u)
        if not any(h == d or h.endswith("." + d) for d in _SOCIAL) and _store_of(h):
            return u
    return None


# Encurtadores de loja: seguimos o redirecionamento para saber a loja real e juntar duplicatas
_RESOLVE = ("link.amazon", "amzn.to", "amzn.com", "a.co", "tenis.cc", "meli.la", *_SHORTENERS)
_resolved: dict[str, str | None] = {}
_UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"


def _is_short(host: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in _RESOLVE)


def resolve(url: str) -> str | None:
    """Destino final de um link encurtado (para ao chegar numa loja conhecida, sem abri-la)."""
    if url in _resolved:
        return _resolved[url]
    final = None
    try:
        with httpx.Client(timeout=4, headers={"User-Agent": _UA}) as c:
            cur = url
            for _ in range(6):
                r = c.get(cur)
                nxt = r.headers.get("location") if 300 <= r.status_code < 400 else None
                if not nxt:
                    break
                cur = str(httpx.URL(cur).join(nxt))
                host = _host(cur)
                if not _is_short(host) and _store_of(host) not in (None, "Loja"):
                    break  # chegou numa loja: não precisamos abrir a página dela
            if cur != url:
                final = cur
    except (httpx.HTTPError, ValueError):
        pass
    if len(_resolved) > 3000:
        _resolved.clear()
    _resolved[url] = final
    return final


def _key(url: str) -> str:
    host = _host(url)
    if m := affiliate._ASIN.search(url):
        return f"amz:{m.group(1).upper()}"
    if ids := mercadolivre.parse_ml_id(url):
        return f"ml:{ids[1]}"
    return f"u:{host}{urlsplit(url).path.rstrip('/').lower()}"[:160]


_BRANDS = {"adidas", "nike", "puma", "olympikus", "mizuno", "asics", "fila", "vans", "converse", "samsung", "apple",
           "iphone", "xiaomi", "motorola", "philips", "jbl", "lg", "sony", "lenovo", "dell", "asus", "acer", "hp",
           "positivo", "multilaser", "logitech", "redragon", "hyperx", "razer", "kindle", "echo", "alexa", "playstation",
           "xbox", "nintendo", "switch", "electrolux", "brastemp", "consul", "mondial", "britania", "oster", "arno",
           "tramontina", "havaianas", "melissa", "lacoste", "oakley", "garmin", "amazfit", "realme", "poco", "tcl",
           "aoc", "gigabyte", "kingston", "sandisk", "seagate", "intel", "amd", "nvidia", "bose", "anker", "baseus"}
_CHANNEL_PROMO = re.compile(r"(?i)\b(entre|participe|siga|grupo|canal|compartilh\w*|inscreva\w*|instagram|whatsapp|"
                            r"divulga\w*|n[aã]o perca|ative as notifica\w*|clique (?:no|em|aqui))")


def _lines(text: str) -> list[str]:
    """Linhas úteis da mensagem: sem links, preço, cupom, emojis nem chamadas do canal."""
    out = []
    for raw in text.splitlines():
        line = _COUPON_LINE.sub("", _PRICE_TOKEN.sub("", _URL.sub("", raw)))
        line = re.sub(r"[^\w\u00C0-\u00FF%&+\-.,/()\":! ]+", " ", line)
        line = " ".join(line.split()).strip(" -–:|.,")
        line = _TRAIL.sub("", line).strip(" -–:|.,")
        if has_source(line):  # tira o nome do canal e o que sobra de "via"/"por"; o resto da linha pode ser útil
            line = re.sub(r"(?i)^(?:via|por|no|na|em|do|da|de|[\W_])+|(?:via|por|no|na|em|do|da|de|[\W_])+$", "", scrub(line))
        if len(line) < 5 or sum(c.isalpha() for c in line) < 4 or _CHANNEL_PROMO.search(line):
            continue
        if scrubbed := scrub(line):
            out.append(scrubbed)
    return out


_PRODUCT_WORDS = {"tenis", "sapatenis", "camiseta", "camisa", "calca", "bermuda", "jaqueta", "bota", "sandalia", "chinelo",
                  "mochila", "bolsa", "relogio", "fone", "notebook", "smartphone", "celular", "tv", "monitor", "teclado",
                  "mouse", "cadeira", "geladeira", "fogao", "fritadeira", "airfryer", "panela", "liquidificador",
                  "aspirador", "ventilador", "biscoito", "racao", "perfume", "creme", "shampoo", "cafe", "whey",
                  "creatina", "suplemento", "bicicleta", "capacete", "colchao", "travesseiro", "tablet", "console",
                  "headset", "caixa", "impressora", "roteador", "camera", "bateria", "carregador", "cabo", "pneu"}
_MARKETING = {"super", "imperdivel", "incrivel", "melhor", "barato", "baratinho", "preco", "precinho", "promocao",
              "oferta", "ofertao", "desconto", "aproveite", "corre", "confortavel", "maravilhoso", "perfeito",
              "exclusivo", "ultimas", "unidades", "lindo", "show", "demais", "top", "bom", "boa"}
# frases de rodapé/aviso e cupons de reserva: não descrevem o produto
_FLUFF = re.compile(r"(?i)(pre[cç]os? (?:podem|pode)|pode variar|sujeito|enquanto durar|estoque|v[aá]lido at[eé]|"
                    r"n[aã]o funcion|\btente\b|caso (?:n[aã]o|o cupom)|se n[aã]o funcion|selecione|op[cç][aã]o de compra|"
                    r"programe e poupe|cancelar quando|assinatura|a qualquer momento|corra|aproveite|"
                    r"cupom (?:alternativo|reserva)|frete gr[aá]tis (?:acima|para)|clique)")


def _is_slogan(line: str) -> bool:
    """TUDO EM MAIÚSCULAS, curto e sem número: chamada de efeito, não detalhe do produto."""
    return line.isupper() and len(line.split()) <= 6 and not re.search(r"\d", line)


def _score(line: str) -> int:
    words = normalize(line).split()
    caps = sum(w[:1].isupper() for w in line.split())
    s = 3 * any(w in _BRANDS for w in words) + 2 * any(w in _PRODUCT_WORDS for w in words)
    s += bool(re.search(r"\d", line)) + (12 <= len(line) <= 90) + (caps >= 3)
    s -= min(3 * sum(w in _MARKETING for w in words), 6) + 2 * line.endswith("!") + (len(words) > 14)
    if _GENERIC.match(line) and len(words) <= 4:
        s -= 4
    return s


def _name_and_details(text: str) -> tuple[str | None, str]:
    """Título = a linha que mais parece o produto (marca, tipo, modelo, medidas); o resto vira detalhes úteis."""
    lines = [ln for ln in _lines(text) if len(ln) >= 10 and sum(c.isalpha() for c in ln) >= 8]
    if not lines:
        return None, ""
    best = max(range(len(lines)), key=lambda i: (_score(lines[i]), -i))
    title = lines[best][:100]
    rest = [ln[:120] for i, ln in enumerate(lines)
            if i != best and not (_GENERIC.match(ln) and len(ln.split()) <= 4)
            and not _FLUFF.search(ln) and not _is_slogan(ln) and _score(ln) > -2]
    details, used = [], 0
    for ln in rest[:3]:
        if used + len(ln) > 200:
            break
        details.append(ln)
        used += len(ln)
    return title, "\n".join(details)


def _coupon(text: str) -> str | None:
    for m in _COUPON.finditer(text):
        code = m.group(1)
        if any(c.isalpha() for c in code) and code.upper() not in _COUPON_STOP:
            return code
    return None


def _title_key(title: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", normalize(title))[:6])[:100]


@dataclass
class Parsed:
    title: str
    price: int | None
    coupon: str | None
    store: str
    url: str
    key: str
    details: str = ""


def _parse(text: str) -> tuple[Parsed | None, str, str | None]:
    """(oferta, motivo, domínio desconhecido). O motivo explica por que uma mensagem não virou oferta."""
    urls = _urls(text)
    if len({_host(u) for u in urls}) >= 3:  # listas de vários produtos/cupons: não cabem num cartão
        return None, "lista de vários links", None
    url = first_store_url(text)
    if not url:
        others = [_host(u) for u in urls if not any(_host(u) == d or _host(u).endswith("." + d) for d in _SOCIAL)]
        return None, ("loja não reconhecida" if others else "sem link de loja"), (others[0] if others else None)
    price, coupon = price_in_text(text), _coupon(text)
    if not (price or coupon):
        return None, "sem preço nem cupom", None
    store, target = _store_of(_host(url)) or "Loja", url
    if _is_short(_host(url)) and (final := resolve(url)):
        target = final if urlsplit(final).path.strip("/") else url  # página inicial não identifica o produto
        real = _store_of(_host(final))
        if real and real != "Loja":
            store = real
    name, details = _name_and_details(text)
    title = name or f"Oferta {store}"
    return Parsed(title, price, coupon, store, url, _key(target), details), "virou oferta", None


def parse(text: str) -> Parsed | None:
    """Dados da oferta numa mensagem, ou None se não parece uma oferta com link de loja."""
    return _parse(text)[0]


# Diagnóstico (só contagens em memória, sem texto de mensagens): por que as mensagens são descartadas
_seen: deque = deque(maxlen=2000)


def stats(hours: int = 24) -> dict:
    since = utcnow() - timedelta(hours=hours)
    rows = [r for r in _seen if r[0] >= since]
    return {"total": len(rows), "reasons": Counter(r[1] for r in rows).most_common(),
            "unknown": Counter(r[2] for r in rows if r[2]).most_common(5)}


@dataclass
class Result:
    id: int
    needs_image: bool


_lock = threading.Lock()  # a postagem e a edição da mesma mensagem chegam quase juntas
SIMILAR = 0.75


def _same_product(a_key: str, a_store: str, a_search: str, b_key: str, b_store: str, b_search: str) -> bool:
    """Mesma oferta: mesmo produto/link, ou mesma loja com título quase igual (palavras em comum)."""
    if a_key == b_key:
        return True
    if a_store != b_store:
        return False
    x, y = set(a_search.split()), set(b_search.split())
    return len(x) >= 3 and len(y) >= 3 and len(x & y) / len(x | y) >= SIMILAR


def remember(source_title: str, text: str) -> Result | None:
    p, reason, unknown = _parse(text)
    _seen.append((utcnow(), reason, unknown))
    if p is None:
        return None
    search, now = normalize(p.title)[:200], utcnow()
    with _lock, SessionLocal() as db:
        recent = db.execute(select(Offer.id, Offer.key, Offer.store, Offer.search)
                            .where(Offer.updated_at >= now - MERGE_WINDOW, (Offer.key == p.key) | (Offer.store == p.store))
                            .order_by(Offer.updated_at.desc())).all()
        hit = next((r for r in recent if _same_product(r.key, r.store, r.search, p.key, p.store, search)), None)
        o = db.get(Offer, hit.id) if hit else None
        if o is None:
            o = Offer(key=p.key, title_key=_title_key(p.title), title=p.title, search=search, price_cents=p.price,
                      coupon=p.coupon, store=p.store, url=p.url, details=p.details, source_title=source_title[:255],
                      category=category_of(p.title))
            db.add(o)
        else:
            if p.price and (o.price_cents is None or p.price < o.price_cents):
                o.old_price_cents, o.price_cents = o.price_cents, p.price
            o.coupon = o.coupon or p.coupon
            o.details = o.details or p.details
            o.seen_count += 1
            o.updated_at = now
            if o.expired_at:  # postada de novo: volta ao feed
                o.expired_at = None
                db.execute(delete(OfferReport).where(OfferReport.offer_id == o.id))
        if p.price:
            _record_price(db, o.key, o.store, search, p.price, now)
        db.commit()
        return Result(o.id, not o.image)


PRICE_HISTORY = timedelta(days=90)


def _record_price(db, key: str, store: str, search: str, price: int, now) -> None:
    """Guarda o preço visto; o mesmo preço repetido em várias mensagens conta uma vez a cada 6 h."""
    last = db.scalar(select(OfferPrice).where(OfferPrice.key == key).order_by(OfferPrice.seen_at.desc()))
    if last and last.price_cents == price and last.seen_at.replace(tzinfo=None) >= (now - timedelta(hours=6)).replace(tzinfo=None):
        return
    db.add(OfferPrice(key=key, store=store, search=search, price_cents=price, seen_at=now))


def merge_duplicates() -> int:
    """Junta ofertas repetidas que já estavam gravadas (mantém a mais antiga; soma cliques)."""
    removed = 0
    with _lock, SessionLocal() as db:
        rows = db.scalars(select(Offer).where(Offer.updated_at >= utcnow() - RETENTION)
                          .order_by(Offer.created_at)).all()
        kept: list[Offer] = []
        for o in rows:
            twin = next((k for k in kept if abs((k.updated_at - o.updated_at).total_seconds()) <= MERGE_WINDOW.total_seconds()
                         and _same_product(k.key, k.store, k.search, o.key, o.store, o.search)), None)
            if twin is None:
                kept.append(o)
                continue
            if o.price_cents and (twin.price_cents is None or o.price_cents < twin.price_cents):
                twin.old_price_cents, twin.price_cents = twin.price_cents, o.price_cents
            twin.coupon, twin.details = twin.coupon or o.coupon, twin.details or o.details
            twin.clicks += o.clicks
            twin.seen_count += o.seen_count
            twin.updated_at = max(twin.updated_at, o.updated_at)
            if o.image and not twin.image:
                image_path(o.id).replace(image_path(twin.id))
                twin.image = True
            else:
                image_path(o.id).unlink(missing_ok=True)
            db.delete(o)
            removed += 1
        db.commit()
    return removed


def clean_existing() -> None:
    """Aplica as regras de ocultação às ofertas já gravadas (nomes de canais, rótulo de encurtador)."""
    with SessionLocal() as db:
        for o in db.scalars(select(Offer).where(Offer.updated_at >= utcnow() - RETENTION)):
            o.details = "\n".join(s for s in (scrub(ln) for ln in o.details.splitlines()) if len(s) >= 5)
            o.title = scrub(o.title) or f"Oferta {o.store}"
            o.search = normalize(o.title)[:200]
            o.category = category_of(o.title)
            if o.store == "Tênis Certo":
                o.store = "Loja"
        db.commit()


# ---------- imagem ----------

def image_path(offer_id: int):
    return get_settings().DATA_DIR / "offers" / f"{int(offer_id)}.jpg"


def save_image(offer_id: int, data: bytes) -> None:
    if not data or len(data) > 1_500_000:
        return
    path = image_path(offer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    with SessionLocal() as db:
        if o := db.get(Offer, offer_id):
            o.image = True
            db.commit()


def pick_size(photo):
    """Menor miniatura com pelo menos 480 px (ou a maior): leve para o celular."""
    sizes = [s for s in getattr(photo, "sizes", []) if hasattr(s, "w") and hasattr(s, "h")]
    if not sizes:
        return None
    good = [s for s in sizes if max(s.w, s.h) >= 480]
    return min(good, key=lambda s: s.w * s.h) if good else max(sizes, key=lambda s: s.w * s.h)


# ---------- categorias ----------

# Ordem importa: a primeira que casar vence ("controle ps5" é games, não eletrônicos)
CATEGORIES = [
    ("games", "Games", "playstation ps5 ps4 xbox nintendo switch jogo jogos controle gamer steam console"),
    ("mercado", "Mercado", "cafe biscoito chocolate leite arroz feijao azeite cerveja vinho refrigerante amaciante sabao "
                           "detergente fralda fraldas papel higienico racao desinfetante whey creatina suplemento proteina "
                           "barra barras snack cereal achocolatado"),
    ("beleza", "Beleza", "perfume creme shampoo condicionador maquiagem protetor solar desodorante hidratante barbeador "
                         "escova dental secador chapinha batom"),
    ("casa", "Casa", "fryer fritadeira panela panelas geladeira fogao microondas liquidificador aspirador ventilador "
                     "cadeira colchao travesseiro cama toalha lampada ferramenta furadeira cafeteira sanduicheira "
                     "organizador xicaras copos talheres edredom lencol"),
    ("moda", "Moda", "tenis sapatenis camiseta camisa calca bermuda jaqueta moletom vestido bota sandalia chinelo "
                     "mochila bolsa oculos meia meias cueca sutia bone"),
    ("eletronicos", "Eletrônicos", "smartphone celular iphone galaxy xiaomi motorola notebook tablet monitor tv smart "
                                   "fone headset caixa som jbl echo alexa kindle carregador cabo powerbank ssd hd memoria "
                                   "ram placa processador teclado mouse webcam impressora roteador smartwatch relogio camera"),
]
_CAT_WORDS = [(slug, set(words.split())) for slug, _, words in CATEGORIES]
CATEGORY_LABELS = {slug: label for slug, label, _ in CATEGORIES} | {"outros": "Outros"}


def category_of(title: str) -> str:
    words = set(re.findall(r"[a-z0-9]+", normalize(title)))
    for slug, vocab in _CAT_WORDS:
        if words & vocab:
            return slug
    return "outros"


def categories_in_feed(db) -> list[tuple[str, str]]:
    """Categorias com ofertas agora, na ordem do menu."""
    present = set(db.scalars(select(Offer.category).where(Offer.updated_at >= utcnow() - RETENTION).distinct()))
    return [(s, CATEGORY_LABELS[s]) for s in [*CATEGORY_LABELS] if s in present]


# ---------- consulta e limpeza ----------

def search_keyword(q: str) -> str | None:
    """Busca vira regra: todas as palavras precisam aparecer na promoção ("kindle 16gb" -> "kindle + 16gb")."""
    words = [w for w in q.lower().replace("+", " ").split() if w][:6]
    return " + ".join(words)[:200] or None



def stores_in_feed(db) -> list[str]:
    since = utcnow() - RETENTION
    return list(db.scalars(select(Offer.store).where(Offer.updated_at >= since).distinct().order_by(Offer.store)))


def feed(db, q: str = "", store: str = "", limit: int = 60, offset: int = 0, category: str = "") -> list[Offer]:
    stmt = select(Offer).where(Offer.updated_at >= utcnow() - RETENTION, Offer.expired_at.is_(None))
    if store:
        stmt = stmt.where(Offer.store == store)
    if category:
        stmt = stmt.where(Offer.category == category)
    for word in normalize(q).split():
        stmt = stmt.where(Offer.search.contains(word))
    return list(db.scalars(stmt.order_by(Offer.updated_at.desc()).limit(limit).offset(offset)))


def similar(db, o: Offer, limit: int = 4) -> list[Offer]:
    """Ofertas recentes com palavras do título em comum (ou da mesma loja, se faltar)."""
    def toks(text: str) -> set[str]:
        return {w for w in re.findall(r"[a-z0-9]+", text) if len(w) >= 3}

    words = toks(o.search)
    rows = db.scalars(select(Offer).where(Offer.id != o.id, Offer.updated_at >= utcnow() - RETENTION,
                                          Offer.expired_at.is_(None))
                      .order_by(Offer.updated_at.desc()).limit(300)).all()
    scored = sorted(((len(words & toks(r.search)), r) for r in rows), key=lambda t: -t[0])
    return [r for n, r in scored if n >= 2][:limit]


def _toks(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text) if len(w) >= 2}


COMPARE_WINDOW = timedelta(hours=48)
CROSS_SIMILAR = 0.6


def other_stores(db, o: Offer) -> list[Offer]:
    """O mesmo produto em outras lojas (últimas 48 h, com preço), do mais barato para o mais caro.
    Título com ≥ 60% das palavras em comum e a mesma quantidade (caixa ≠ unidade)."""
    if not o.price_cents:
        return []
    mine, qty = _toks(o.search), pack_qty(o.title)
    if len(mine) < 3:
        return []
    rows = db.scalars(select(Offer).where(Offer.id != o.id, Offer.store != o.store, Offer.price_cents.isnot(None),
                                          Offer.expired_at.is_(None), Offer.updated_at >= utcnow() - COMPARE_WINDOW)).all()
    out = []
    for r in rows:
        t = _toks(r.search)
        if len(t) >= 3 and len(mine & t) / len(mine | t) >= CROSS_SIMILAR and pack_qty(r.title) == qty:
            out.append(r)
    best = {}
    for r in sorted(out, key=lambda r: r.price_cents):  # uma por loja: a mais barata
        best.setdefault(r.store, r)
    return list(best.values())


def coupons(db, store: str = "") -> list[Offer]:
    """Cupons vistos na última semana: um por loja e código (o mais recente)."""
    stmt = select(Offer).where(Offer.coupon.isnot(None), Offer.updated_at >= utcnow() - RETENTION)
    if store:
        stmt = stmt.where(Offer.store == store)
    seen, out = set(), []
    for o in db.scalars(stmt.order_by(Offer.updated_at.desc())):
        k = (o.store, o.coupon.upper())
        if k not in seen:
            seen.add(k)
            out.append(o)
    return out


def count_coupons(db) -> int:
    rows = db.execute(select(Offer.store, Offer.coupon).where(Offer.coupon.isnot(None),
                                                              Offer.updated_at >= utcnow() - RETENTION)).all()
    return len({(s, c.upper()) for s, c in rows})


EXPIRE_REPORTS = 2  # pessoas diferentes (ou o administrador sozinho)


def report_expired(db, o: Offer, user) -> bool:
    """Registra 'acabou'; devolve True se a oferta saiu do feed."""
    if db.scalar(select(OfferReport.id).where(OfferReport.offer_id == o.id, OfferReport.user_id == user.id)) is None:
        db.add(OfferReport(offer_id=o.id, user_id=user.id))
        db.flush()
    n = db.scalar(select(func.count(OfferReport.id)).where(OfferReport.offer_id == o.id))
    if o.expired_at is None and (user.is_admin or n >= EXPIRE_REPORTS):
        o.expired_at = utcnow()
    db.commit()
    return o.expired_at is not None


def cleanup() -> None:
    merge_duplicates()
    with SessionLocal() as db:
        db.execute(delete(OfferPrice).where(OfferPrice.seen_at < utcnow() - PRICE_HISTORY))
        db.commit()
    with SessionLocal() as db:
        old = db.scalars(select(Offer).where(Offer.updated_at < utcnow() - RETENTION)).all()
        for o in old:
            image_path(o.id).unlink(missing_ok=True)
        if old:
            db.execute(delete(Offer).where(Offer.id.in_([o.id for o in old])))
            db.commit()
