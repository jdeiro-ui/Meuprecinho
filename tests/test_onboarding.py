import secrets

import pytest
from fastapi.testclient import TestClient

from price_watch import main, offers
from price_watch.db import SessionLocal, init_db
from price_watch.models import Invite, Offer, OfferPrice, PushSubscription, Rule, User
from price_watch.security import hash_password


@pytest.fixture
def novo():
    """Conta criada pelo convite, como um convidado de verdade."""
    init_db()
    code = "conv-" + secrets.token_hex(6)
    with SessionLocal() as db:
        if u := db.query(User).filter_by(username="novato").first():
            db.delete(u)
        db.add(Invite(code=code))
        db.query(Offer).delete()
        db.commit()
    main._fails.clear()
    c = TestClient(main.app)
    r = c.post(f"/convite/{code}", data={"username": "novato", "password": "senha-novato1", "password2": "senha-novato1"})
    return c, r


def test_cadastro_leva_as_boas_vindas_e_volta_la_ate_concluir(novo):
    c, r = novo
    assert r.url.path == "/bem-vindo" and "Bem-vindo(a) ao Gerto" in r.text
    assert "comunidades de ofertas" in r.text and "comissão" in r.text        # explica sem citar canais
    assert c.get("/", follow_redirects=False).headers["location"] == "/bem-vindo"
    done = c.post("/bem-vindo/fim")
    assert done.url.path == "/ofertas"
    assert c.get("/", follow_redirects=False).headers["location"] != "/bem-vindo"   # não volta mais


def test_passo_2_cria_alerta_e_sugere_produtos_recentes(novo):
    c, _ = novo
    offers.remember("G", "Kindle 16 GB Geração 2024 por R$ 399 https://amzn.to/k")
    page = c.get("/bem-vindo?passo=2").text
    assert "O que você está procurando?" in page and ">kindle 16gb<" in page
    page = c.post("/bem-vindo/alerta", data={"q": "kindle 16gb", "max_price": "R$ 450"}).text
    assert "Seus alertas" in page and "kindle 16gb" in page and "Continuar" in page
    with SessionLocal() as db:
        r = db.query(Rule).join(User).filter(User.username == "novato").one()
        assert (r.keyword, r.max_price_cents) == ("kindle + 16gb", 45000)


def test_passo_3_notificacoes_e_instalacao(novo):
    c, _ = novo
    page = c.get("/bem-vindo?passo=3").text
    assert "Ativar notificações" in page and "Instalar o app" in page and "Concluir" in page


def test_primeiros_passos_em_ofertas_e_marcados_conforme_feito(novo):
    c, _ = novo
    c.post("/bem-vindo/fim")
    page = c.get("/ofertas").text
    assert "Primeiros passos" in page and 'class="firsts-item " href="/bem-vindo?passo=2"' in page
    c.post("/bem-vindo/alerta", data={"q": "air fryer"})
    with SessionLocal() as db:
        uid = db.query(User).filter_by(username="novato").one().id
        db.add(PushSubscription(user_id=uid, endpoint="https://push.example/ob", p256dh="x", auth="y"))
        db.commit()
    page = c.get("/ofertas").text
    assert 'class="firsts-item done" href="/bem-vindo?passo=2"' in page
    assert 'class="firsts-item done" href="/bem-vindo?passo=3"' in page


def test_historico_de_precos_das_ofertas(novo):
    with SessionLocal() as db:
        db.query(OfferPrice).delete()
        db.commit()
    msg = "Echo Dot 5 por R$ 299 https://amzn.to/echo"
    offers.remember("A", msg)
    offers.remember("B", msg)                                   # mesmo preço logo depois: não repete
    offers.remember("C", msg.replace("299", "279"))             # preço novo: registra
    with SessionLocal() as db:
        assert [p.price_cents for p in db.query(OfferPrice).order_by(OfferPrice.id)] == [29900, 27900]
