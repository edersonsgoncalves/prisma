"""Testes das rotas JSON do lançamento agrupado (/lancamentos/agrupado/*)."""
import pytest

from app.models import ContaBancaria, Operacao
from tests.conftest import login_client

DATA = "2025-11-10"


@pytest.fixture()
def contas(db_session):
    a = ContaBancaria(nome_conta="A (Corrente)", tipo_conta=1)
    b = ContaBancaria(nome_conta="B (Poupança)", tipo_conta=1)
    db_session.add_all([a, b])
    db_session.commit()
    return {"A": a.conta_id, "B": b.conta_id}


@pytest.fixture()
def logado(client, user_a):
    login_client(client, "usera")

    class _Cli:
        """Cliente com CSRF automático nos POSTs JSON."""

        def __init__(self, c):
            self._c = c

        def get(self, *a, **kw):
            return self._c.get(*a, **kw)

        def post(self, url, **kw):
            headers = dict(kw.pop("headers", {}) or {})
            headers.setdefault("x-csrftoken", self._c.cookies.get("csrftoken", ""))
            return self._c.post(url, headers=headers, **kw)

    return _Cli(client)


def _payload(contas, **kwargs):
    base = {
        "tipo": 3,
        "conta": contas["A"],
        "descricao": "Compra",
        "data": DATA,
        "valor": "600.00",
        "filhos": [
            {"tipo": 3, "conta": contas["A"], "valor": "400.00"},
            {"tipo": 4, "conta": contas["A"], "valor": "200.00",
             "conta_destino": contas["B"]},
        ],
    }
    base.update(kwargs)
    return base


def test_criar_e_detalhar(logado, contas):
    r = logado.post("/lancamentos/agrupado/criar", json=_payload(contas))
    assert r.status_code == 200, r.text
    pai_id = r.json()["id"]

    r = logado.get(f"/lancamentos/agrupado/{pai_id}")
    assert r.status_code == 200
    dados = r.json()
    assert dados["pai"]["valor"] == -600.0
    assert len(dados["filhos"]) == 2
    assert dados["soma"] == 600.0
    # perna na conta do pai não soma
    assert [f["sem_saldo"] for f in dados["filhos"]] == [1, 1]


def test_criar_erro_de_composicao(logado, contas):
    payload = _payload(contas, valor="999.00")
    r = logado.post("/lancamentos/agrupado/criar", json=payload)
    assert r.status_code == 400
    assert any("difere do valor principal" in e for e in r.json()["erros"])


def test_adicionar_e_remover_filho(logado, contas):
    pai_id = logado.post(
        "/lancamentos/agrupado/criar",
        json=_payload(contas, filhos=[{"tipo": 3, "conta": contas["A"],
                                       "valor": "600.00"}]),
    ).json()["id"]

    r = logado.post(
        f"/lancamentos/agrupado/{pai_id}/filho",
        json={"tipo": 3, "conta": contas["B"], "valor": "150.00"},
    )
    assert r.status_code == 200
    assert r.json()["pai"]["valor"] == -750.0

    filho_id = r.json()["filhos"][-1]["id"]
    r = logado.post(f"/lancamentos/agrupado/filho/{filho_id}/remover")
    assert r.status_code == 200
    assert r.json()["pai"]["valor"] == -600.0


def test_remover_ultimo_filho_erro(logado, contas):
    pai_id = logado.post(
        "/lancamentos/agrupado/criar",
        json=_payload(contas, filhos=[{"tipo": 3, "conta": contas["A"],
                                       "valor": "600.00"}]),
    ).json()["id"]
    filho_id = logado.get(f"/lancamentos/agrupado/{pai_id}").json()["filhos"][0]["id"]

    r = logado.post(f"/lancamentos/agrupado/filho/{filho_id}/remover")
    assert r.status_code == 400
    assert any("último detalhe" in e for e in r.json()["erros"])


def test_editar_pai_sem_valor(logado, contas):
    pai_id = logado.post(
        "/lancamentos/agrupado/criar", json=_payload(contas)
    ).json()["id"]

    r = logado.post(
        f"/lancamentos/agrupado/{pai_id}/editar",
        json={"descricao": "Nome novo", "efetivado": 1},
    )
    assert r.status_code == 200
    dados = r.json()
    assert dados["pai"]["descricao"] == "Nome novo"
    assert dados["pai"]["valor"] == -600.0  # valor não é editável
    assert all(f["efetivado"] == 1 for f in dados["filhos"])


def test_excluir_agrupado(logado, contas, db_session):
    pai_id = logado.post(
        "/lancamentos/agrupado/criar", json=_payload(contas)
    ).json()["id"]
    assert db_session.query(Operacao).count() == 4  # pai + detalhe + perna/par da transferência

    r = logado.post(f"/lancamentos/agrupado/{pai_id}/excluir")
    assert r.status_code == 200
    assert db_session.query(Operacao).count() == 0


def test_detalhar_inexistente(logado):
    r = logado.get("/lancamentos/agrupado/999999")
    assert r.status_code == 404


def test_sem_login_redireciona(client, contas):
    r = client.post(
        "/lancamentos/agrupado/criar", json=_payload(contas),
        follow_redirects=False,
    )
    assert r.status_code in (302, 303, 401, 403)
