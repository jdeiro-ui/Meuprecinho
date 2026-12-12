import asyncio
import itertools
import random
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from price_watch import main, notifier, offers
from price_watch.db import SessionLocal, init_db
from price_watch.models import Alert, Offer, Rule, User, utcnow
from price_watch.security import hash_password
from price_watch.telegram import GroupInfo, TelegramManager

REAL_RESOLVE = offers.resolve  # a conftest troca por um falso; este teste usa o verdadeiro

MSG = """🔥 PROMOÇÃO IMPERDÍVEL 🔥
Kindle 16 GB (Geração 2024) Tela de 6" Preto
💰 R$ 399 à vista
🎟️ Cupom: KINDLE50
https://amzn.to/abc123
Entre no grupo: https://t.me/meucanal"""


def test_parse_extrai_nome_preco_cupom_e_loja():
    p = offers.parse(MSG)
    assert p.title.startswith("Kindle 16 GB")
    assert (p.price, p.coupon, p.store, p.url) == (39900, "KINDLE50", "Amazon", "https://amzn.to/abc123")


@pytest.mark.parametrize("text", [
    "Corre! https://t.me/canal R$ 10",                       # só link de canal
    "Galaxy A27 R$ 1.800 https://site-desconhecido.xyz/p",   # loja desconhecida
    "Air Fryer ótima https://amzn.to/x",                     # sem preço nem cupom
    "A https://amzn.to/1 B https://magalu.com/2 C https://kabum.com.br/3 R$ 9",  # lista de produtos
])
def test_parse_ignora_o_que_nao_e_oferta(text):
    assert offers.parse(text) is None


def test_cupom_nao_confunde_valor_em_reais():
    assert offers.parse("PS5 Slim R$ 3.299 com cupom de R$ 200 https://amzn.to/ps5").coupon is None


def test_scrub_remove_canal_e_mencao():
    assert offers.scrub("oferta @meucanal veja t.me/meucanal/123 agora") == "oferta veja agora"


@pytest.fixture
def clean():
    init_db()
    with SessionLocal() as db:
        db.query(Offer).delete()
        db.commit()


def test_mesma_oferta_em_dois_canais_vira_um_cartao_e_guarda_o_menor_preco(clean):
    offers.remember("Grupo A", MSG)
    offers.remember("Grupo B", MSG.replace("R$ 399", "R$ 379"))
    with SessionLocal() as db:
        (o,) = db.query(Offer).all()
        assert (o.price_cents, o.old_price_cents, o.seen_count, o.source_title) == (37900, 39900, 2, "Grupo A")


def test_aba_ofertas_so_admin_ve_o_canal_e_cliques_contam(clean):
    offers.remember("Canal Secreto", MSG)
    init_db()
    with SessionLocal() as db:
        for name, adm in (("adm_of", True), ("hosp_of", False)):
            if not db.query(User).filter_by(username=name).first():
                db.add(User(username=name, password_hash=hash_password("senha-" + name), is_admin=adm))
        db.commit()

    def login(name):
        main._fails.clear()
        c = TestClient(main.app)
        c.post("/login", data={"username": name, "password": "senha-" + name})
        return c

    hosp, adm = login("hosp_of"), login("adm_of")
    page = hosp.get("/ofertas").text
    assert "KINDLE50" in page and "R$ 399,00" in page and "comissão" in page and "Canal Secreto" not in page
    assert "Canal Secreto" in adm.get("/ofertas").text
    assert "Grupos" not in hosp.get("/ofertas").text.split('class="dock"')[1]      # convidado sem aba Grupos
    assert "Produtos" in adm.get("/ofertas").text.split('class="dock"')[1]

    with SessionLocal() as db:
        oid = db.query(Offer).one().id
    r = hosp.get(f"/o/{oid}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://amzn.to/abc123"
    assert hosp.get("/ofertas?q=kindle").text.count("deal-title") == 1
    assert hosp.get("/ofertas?q=geladeira").text.count("deal-title") == 0

    hosp.post(f"/ofertas/{oid}/seguir")
    with SessionLocal() as db:
        r = db.query(Rule).join(User).filter(User.username == "hosp_of").one()
        assert "kindle" in r.keyword and r.max_price_cents == 39900


def test_produtos_fechado_para_convidado(monkeypatch):
    from price_watch.config import get_settings
    monkeypatch.setattr(get_settings(), "PRODUCTS_FOR_USERS", False)
    init_db()
    with SessionLocal() as db:
        if not db.query(User).filter_by(username="hosp2").first():
            db.add(User(username="hosp2", password_hash=hash_password("senha-hosp2"), onboarded_at=utcnow()))
            db.commit()
    main._fails.clear()
    c = TestClient(main.app)
    c.post("/login", data={"username": "hosp2", "password": "senha-hosp2"})
    r = c.get("/products", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ofertas"
    assert c.get("/", follow_redirects=False).headers["location"] == "/ofertas"


def test_aviso_do_convidado_nao_revela_o_canal(monkeypatch, clean):
    sent = []

    async def fake_send(text, chat_id=None, **kw):
        sent.append(text)
        return True

    monkeypatch.setattr(notifier, "send", fake_send)
    init_db()
    with SessionLocal() as db:
        db.query(Alert).delete()
        db.query(Rule).delete()
        u = db.query(User).filter_by(username="hosp3").first() or \
            User(username="hosp3", password_hash=hash_password("senha-hosp3"), telegram_chat_id="88",
                 notify_channel="telegram")
        db.add(u)
        db.flush()
        db.add(Rule(user_id=u.id, keyword="kindle"))
        db.commit()
        uid = u.id
    m = TelegramManager()
    m.reload()
    m.groups = {-5001: GroupInfo("Canal Secreto", "canalsecreto")}
    asyncio.run(m._on_message(SimpleNamespace(chat_id=-5001, id=random.randint(10**6, 10**9), raw_text=MSG)))
    assert sent and all("Canal Secreto" not in t and "meucanal" not in t for t in sent)
    assert "Ver oferta" in sent[0] and "https://amzn.to/abc123" in sent[0]
    with SessionLocal() as db:
        a = db.query(Alert).filter_by(user_id=uid).one()
        assert a.group_title == offers.GENERIC_SOURCE and "t.me" not in (a.link or "") and "Canal" not in a.snippet
        assert db.query(Offer).count() == 1                      # a mesma mensagem também alimentou o feed


def test_link_escondido_em_hiperlink_ou_botao_entra_na_oferta(clean):
    from price_watch.telegram import _hidden_links

    class Msg:
        buttons = [[SimpleNamespace(url="https://www.magazineluiza.com.br/p/abc"), SimpleNamespace(url=None)]]

        def get_entities_text(self, kind):
            return [(SimpleNamespace(url="https://amzn.to/xyz"), "Comprar aqui")]

    links = _hidden_links(SimpleNamespace(message=Msg()))
    assert "https://amzn.to/xyz" in links and "magazineluiza" in links
    p = offers.parse("Echo Dot 5ª geração por R$ 279\nComprar aqui" + links)
    assert (p.store, p.price) == ("Amazon", 27900)


def test_diagnostico_conta_os_motivos_de_descarte(clean):
    offers._seen.clear()
    offers.remember("G", "bom dia grupo!")
    offers.remember("G", "Veja https://loja-nova.com.br/p/1 por R$ 50")
    offers.remember("G", MSG)
    s = offers.stats()
    reasons = dict(s["reasons"])
    assert reasons["sem link de loja"] == 1 and reasons["loja não reconhecida"] == 1 and reasons["virou oferta"] == 1
    assert s["unknown"] == [("loja-nova.com.br", 1)]


def test_encurtadores_amazon_e_tenis_certo_sao_reconhecidos(clean):
    a = offers.parse("Echo Pop por R$ 249 https://link.amazon/abc123")
    t = offers.parse("Tênis Olympikus Corre 3 por R$ 189 https://tenis.cc/x9Yz")
    assert (a.store, t.store) == ("Amazon", "Loja")


def test_encurtador_resolvido_define_a_loja_real_e_junta_duplicatas(clean, monkeypatch):
    monkeypatch.setattr(offers, "resolve", lambda url: "https://www.amazon.com.br/dp/B0ABCDEFGH?tag=x")
    offers.remember("A", "Echo Pop azul por R$ 249 https://link.amazon/aaa")
    offers.remember("B", "Echo Pop por R$ 249 https://amzn.to/bbb")          # outro link, mesmo produto
    with SessionLocal() as db:
        (o,) = db.query(Offer).all()
        assert o.store == "Amazon" and o.key == "amz:B0ABCDEFGH" and o.seen_count == 2
        assert o.url == "https://link.amazon/aaa"                        # o link repassado é o original


def test_resolve_segue_redirecionamentos_ate_o_destino(monkeypatch):
    import httpx

    hops = {"https://tenis.cc/x": "https://teniscerto.com/r/9", "https://teniscerto.com/r/9": "https://www.nike.com.br/tenis-1"}

    def handler(request):
        loc = hops.get(str(request.url))
        return httpx.Response(302, headers={"location": loc}) if loc else httpx.Response(200)

    real = httpx.Client
    monkeypatch.setattr(offers.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    offers._resolved.clear()
    assert REAL_RESOLVE("https://tenis.cc/x") == "https://www.nike.com.br/tenis-1"
    assert REAL_RESOLVE("https://tenis.cc/x") == "https://www.nike.com.br/tenis-1"      # segunda vez vem do cache


def test_destino_generico_nao_junta_ofertas_diferentes(clean, monkeypatch):
    monkeypatch.setattr(offers, "resolve", lambda url: "https://teniscerto.com/")
    offers.remember("A", "Tênis Nike Air Max 90 por R$ 499 https://tenis.cc/aaa")
    offers.remember("A", "Chinelo Rider Bay por R$ 59 https://tenis.cc/bbb")
    with SessionLocal() as db:
        assert db.query(Offer).count() == 2


TENIS = """🔥 O CLÁSSICO 3 LISTRAS
👟 Tênis Adidas Superstar Branco
Tamanhos 38 ao 44
💰 R$ 163
🎟️ Cupom: MODAAQUI
Frete grátis acima de R$ 199
Entre no nosso grupo: https://t.me/meucanal
https://tenis.cc/x"""


def test_titulo_prefere_a_linha_do_produto_e_o_resto_vira_detalhes():
    p = offers.parse(TENIS)
    assert p.title == "Tênis Adidas Superstar Branco"
    assert "O CLÁSSICO 3 LISTRAS" in p.details and "Tamanhos 38 ao 44" in p.details
    assert "t.me" not in p.details and "grupo" not in p.details and "MODAAQUI" not in p.details
    assert (p.price, p.coupon) == (16300, "MODAAQUI")


def test_detalhes_aparecem_no_cartao(clean):
    offers.remember("G", TENIS)
    with SessionLocal() as db:
        assert "Tamanhos 38 ao 44" in db.query(Offer).one().details


def test_postagem_e_edicao_simultaneas_geram_um_cartao(clean):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(6) as ex:
        list(ex.map(lambda _: offers.remember("G", MSG), range(6)))
    with SessionLocal() as db:
        (o,) = db.query(Offer).all()
        assert o.seen_count == 6


def test_titulos_quase_iguais_na_mesma_loja_viram_um_cartao(clean):
    offers.remember("A", "Tênis Adidas Superstar Branco por R$ 199 https://amzn.to/aaa")
    offers.remember("B", "Adidas Superstar tênis branco R$ 189 https://amzn.to/bbb")   # outro link e outra ordem
    offers.remember("C", "Tênis Nike Air Max 90 por R$ 499 https://amzn.to/ccc")        # outro produto
    with SessionLocal() as db:
        rows = db.query(Offer).order_by(Offer.id).all()
        assert [r.price_cents for r in rows] == [18900, 49900] and rows[0].old_price_cents == 19900


def test_merge_junta_repetidas_ja_gravadas_e_soma_cliques(clean):
    with SessionLocal() as db:
        for i, price in enumerate((20000, 18000)):
            db.add(Offer(key=f"u:x{i}", title="Cadeira Gamer Pichau Preta", search="cadeira gamer pichau preta",
                         price_cents=price, store="Pichau", url=f"https://pichau.com.br/{i}", clicks=i + 1))
        db.commit()
    assert offers.merge_duplicates() == 1
    with SessionLocal() as db:
        (o,) = db.query(Offer).all()
        assert (o.price_cents, o.old_price_cents, o.clicks) == (18000, 20000, 3)


def test_busca_vira_regra_de_aviso(clean):
    init_db()
    with SessionLocal() as db:
        if not db.query(User).filter_by(username="busc_of").first():
            db.add(User(username="busc_of", password_hash=hash_password("senha-busc1")))
        db.commit()
    main._fails.clear()
    c = TestClient(main.app)
    c.post("/login", data={"username": "busc_of", "password": "senha-busc1"})
    page = c.get("/ofertas?q=kindle 16gb").text
    assert "Nenhuma oferta agora" in page and "Criar aviso" in page
    assert "Criar aviso" not in c.get("/ofertas").text                   # sem busca, sem o cartão
    c.post("/ofertas/regra", data={"q": "kindle 16gb", "max_price": "R$ 450,00"})
    with SessionLocal() as db:
        r = db.query(Rule).join(User).filter(User.username == "busc_of", Rule.keyword == "kindle + 16gb").one()
        assert r.max_price_cents == 45000
    assert "já recebe avisos" in c.get("/ofertas?q=kindle 16gb").text
    c.post("/ofertas/regra", data={"q": "kindle 16gb"})                    # repetir não duplica
    with SessionLocal() as db:
        assert db.query(Rule).join(User).filter(User.username == "busc_of").count() == 1


def test_nome_do_canal_some_do_titulo_dos_detalhes_e_do_aviso(clean, monkeypatch):
    monkeypatch.setattr(offers, "SOURCES", set())
    offers.set_sources(["Tênis Certo Cupons & Promos", "Radar dos Tênis"])
    msg = ("🔥 Tênis Adidas Superstar Branco\nOferta exclusiva Tênis Certo Cupons & Promos\n"
           "Via Radar dos Tênis: tamanhos 38 ao 44\nR$ 163\nhttps://amzn.to/xyz")
    p = offers.parse(msg)
    assert "Certo" not in p.details and "Radar" not in p.details and "tamanhos 38 ao 44" in p.details
    assert offers.scrub("Veja no TÊNIS CERTO cupons & promos agora") == "Veja no agora"


def test_limpeza_das_ofertas_ja_gravadas(clean, monkeypatch):
    monkeypatch.setattr(offers, "SOURCES", set())
    offers.set_sources(["Canal Secreto"])
    with SessionLocal() as db:
        db.add(Offer(key="u:x", title="Tênis Nike Air Max Canal Secreto", search="x", store="Tênis Certo",
                     url="https://a.b/c", details="Frete grátis\nVia Canal Secreto"))  # a 2ª linha vira só "Via" e some
        db.commit()
    offers.clean_existing()
    with SessionLocal() as db:
        o = db.query(Offer).one()
        assert o.store == "Loja" and "Secreto" not in o.title and o.details == "Frete grátis"


def test_titulo_ignora_frase_de_efeito_e_detalhes_ignoram_aviso_e_cupom_reserva():
    p = offers.parse("""👟 Sapatênis casual super confortável com preço imperdível!
Tênis Unissex Sapatênis Casual Crshoes
💰 R$ 69
🎟️ Cupom: BOASOFERTAS
Nao funcionou Tente: PROMOPRAMODA
Os preços podem mudar a qualquer momento!
https://meli.la/xyz""")
    assert p.title == "Tênis Unissex Sapatênis Casual Crshoes"
    assert p.coupon == "BOASOFERTAS" and p.details == ""


def test_titulo_do_produto_e_detalhes_sem_chamada_nem_opcao_de_compra():
    p = offers.parse("""Biscoito Para Cachorros Pedigree Marrobone Carne Adultos 500g
BOLACHAS PRO SEU DOGUINHO
Selecione a opção de compra: Programe e Poupe (pode cancelar quando quiser)
R$ 13
https://amzn.to/pedigree""")
    assert p.title.startswith("Biscoito Para Cachorros Pedigree") and p.details == ""


def test_pagina_da_oferta_e_ofertas_parecidas(clean):
    init_db()
    with SessionLocal() as db:
        if not db.query(User).filter_by(username="pag_of").first():
            db.add(User(username="pag_of", password_hash=hash_password("senha-pag1"), onboarded_at=utcnow()))
        db.commit()
    offers.remember("Canal Secreto", MSG)
    offers.remember("G", "Capa para Kindle 16 GB Geração 2024 azul R$ 59 https://amzn.to/capa")
    with SessionLocal() as db:
        oid = db.query(Offer).filter(Offer.price_cents == 39900).one().id
    main._fails.clear()
    c = TestClient(main.app)
    c.post("/login", data={"username": "pag_of", "password": "senha-pag1"})
    feed = c.get("/ofertas").text
    assert f'href="/oferta/{oid}-kindle-16-gb' in feed                    # o cartão leva à página
    page = c.get(f"/oferta/{oid}-qualquer-coisa").text
    assert "Ir para Amazon" in page and "KINDLE50" in page and "R$ 399,00" in page
    assert "Ofertas parecidas" in page and "Capa para Kindle" in page
    assert "Canal Secreto" not in page and "meucanal" not in page          # convidado não vê a origem
    r = c.get("/oferta/999999", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ofertas"


def test_selo_da_loja():
    from price_watch.web import store_badge
    assert store_badge("Amazon") == {"letter": "A", "bg": "#232f3e", "fg": "#ff9900", "name": "Amazon"}
    assert store_badge("Loja Nova")["letter"] == "L"


@pytest.mark.parametrize("title, cat", [
    ("Controle DualSense PS5 Branco", "games"),
    ("Kindle 16 GB Geração 2024", "eletronicos"),
    ("Tênis Adidas Superstar Branco", "moda"),
    ("Air Fryer Mondial 4L", "casa"),
    ("Barra de Proteína Bold 12 unidades", "mercado"),
    ("Perfume Malbec 100ml", "beleza"),
    ("Kit de pesca profissional", "outros"),
])
def test_categoria_da_oferta(title, cat):
    assert offers.category_of(title) == cat


def test_abas_de_categoria_filtram_o_feed(clean):
    init_db()
    with SessionLocal() as db:
        if not db.query(User).filter_by(username="cat_of").first():
            db.add(User(username="cat_of", password_hash=hash_password("senha-cat1"), onboarded_at=utcnow()))
        db.commit()
    offers.remember("G", "Controle DualSense PS5 Branco R$ 399 https://amzn.to/ps")
    offers.remember("G", "Air Fryer Mondial 4L Preta R$ 279 https://amzn.to/af")
    main._fails.clear()
    c = TestClient(main.app)
    c.post("/login", data={"username": "cat_of", "password": "senha-cat1"})
    page = c.get("/ofertas").text
    assert ">Games</a>" in page and ">Casa</a>" in page and ">Moda</a>" not in page   # só categorias com ofertas
    games = c.get("/ofertas?cat=games").text
    assert "DualSense" in games and "Air Fryer" not in games
    assert 'href="/ofertas?loja=Amazon&amp;cat=games"' in games or 'href="/ofertas?loja=Amazon&cat=games"' in games


def test_tela_alertas_cria_rapido_e_sugere(clean):
    init_db()
    with SessionLocal() as db:
        if not db.query(User).filter_by(username="al_of").first():
            db.add(User(username="al_of", password_hash=hash_password("senha-al1"), onboarded_at=utcnow()))
        db.commit()
    offers.remember("G", "Kindle 16 GB Geração 2024 por R$ 399 https://amzn.to/k")
    main._fails.clear()
    c = TestClient(main.app)
    c.post("/login", data={"username": "al_of", "password": "senha-al1"})
    page = c.get("/rules").text
    assert "O que você quer comprar?" in page and "Comece por estes" in page and "kindle 16gb" in page
    r = c.post("/ofertas/regra", data={"q": "kindle 16gb", "next": "/rules"})
    assert r.url.path == "/rules" and "Seus alertas" in r.text
    assert "Comece por estes" not in r.text or ">kindle 16gb</strong>" not in r.text   # não sugere o que já tem
    nav = r.text.split('class="dock"')[1]
    assert ">Alertas<" in nav and ">Recebidos<" in nav and ">Regras<" not in nav


def _guest(name):
    init_db()
    with SessionLocal() as db:
        if not db.query(User).filter_by(username=name).first():
            db.add(User(username=name, password_hash=hash_password("senha-" + name), onboarded_at=utcnow()))
        db.commit()
    main._fails.clear()
    c = TestClient(main.app)
    c.post("/login", data={"username": name, "password": "senha-" + name})
    return c


def test_mesmo_produto_em_outra_loja_mais_barato(clean):
    offers.remember("G", "Fone Anker Soundcore P20i TWS Azul R$ 120 https://meli.la/a")
    offers.remember("G", "Fone Anker Soundcore P20i TWS Azul por R$ 79 https://amzn.to/b")
    offers.remember("G", "Fone Anker Soundcore P20i TWS Azul R$ 99 https://www.magazineluiza.com.br/p/c")
    offers.remember("G", "Capa para Fone Anker Soundcore R$ 19 https://amzn.to/capa")      # outro produto
    with SessionLocal() as db:
        ml = db.query(Offer).filter_by(price_cents=12000).one()
        assert [(o.store, o.price_cents) for o in offers.other_stores(db, ml)] == [("Amazon", 7900), ("Magalu", 9900)]
        oid = ml.id
        cheapest = db.query(Offer).filter_by(price_cents=7900).one().id
    c = _guest("cmp_of")
    page = c.get(f"/oferta/{oid}").text
    assert "Mais barato agora em Amazon" in page and "R$ 41,00 a menos" in page
    assert "Menor preço entre 3 lojas" in c.get(f"/oferta/{cheapest}").text


def test_caixa_e_unidade_nao_sao_comparadas(clean):
    offers.remember("G", "Barra de Proteína Bold Cookies 60g caixa com 12 unidades R$ 99 https://amzn.to/x")
    offers.remember("G", "Barra de Proteína Bold Cookies 60g R$ 9 https://meli.la/y")
    with SessionLocal() as db:
        caixa = db.query(Offer).filter_by(price_cents=9900).one()
        assert offers.other_stores(db, caixa) == []


def test_pagina_de_cupons(clean):
    offers.remember("G", MSG)                                                     # KINDLE50, Amazon
    offers.remember("G", "Echo Pop por R$ 249 cupom: KINDLE50 https://amzn.to/echo")  # mesmo cupom e loja: um só
    offers.remember("G", "Tênis Olympikus R$ 189 Cupom: CORRE10 https://meli.la/t")
    c = _guest("cup_of")
    assert "Cupons da semana <span>2</span>" in c.get("/ofertas").text
    page = c.get("/cupons").text
    assert page.count('class="card coupon-card"') == 2 and "CORRE10" in page and "Veio com:" in page
    assert "CORRE10" not in c.get("/cupons?loja=Amazon").text


def test_oferta_acabou_sai_do_feed_com_dois_avisos_e_volta_se_repostada(clean):
    offers.remember("G", MSG)
    with SessionLocal() as db:
        oid = db.query(Offer).one().id
    a, b = _guest("rep_a"), _guest("rep_b")
    a.post(f"/oferta/{oid}/acabou")
    assert "Você avisou que esta oferta acabou" in a.get(f"/oferta/{oid}").text
    assert "deal-title" in a.get("/ofertas").text                 # um aviso só: continua
    a.post(f"/oferta/{oid}/acabou")                               # repetir não conta duas vezes
    assert "deal-title" in a.get("/ofertas").text
    b.post(f"/oferta/{oid}/acabou")
    assert "deal-title" not in a.get("/ofertas").text             # dois avisos: sai
    assert "acabou" in a.get(f"/oferta/{oid}").text
    offers.remember("Outro", MSG)                                 # postada de novo
    assert "deal-title" in a.get("/ofertas").text
