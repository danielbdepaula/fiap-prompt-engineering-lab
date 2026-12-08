"""Regras do grupo-05 em tools.py (Policy Matrix do cupom, pedido, cliente, base e HITL), sem rede."""

import pytest

import quantum_client
import tools
from conftest import CLIENTE, PEDIDO

ATRASADO = {**PEDIDO, "status": "delayed"}  # total 3315.77


@pytest.fixture
def api_escrita(monkeypatch):
    """Simula as rotas de escrita e guarda o que foi chamado."""
    chamadas = {"reembolsos": [], "aprovacoes": [], "interacoes": [], "decisoes": []}

    def criar_reembolso(order_id, valor, motivo, approval_id=None, chave_idempotencia=None):
        chamadas["reembolsos"].append({"order_id": order_id, "valor": valor, "approval_id": approval_id,
                                       "chave": chave_idempotencia})
        return {"refund_id": f"REF-{len(chamadas['reembolsos'])}", "status": "processed", "amount": valor}

    def criar_aprovacao(tipo, reference_id, motivo, valor=0, solicitante="ai-agent", chave_idempotencia=None):
        chamadas["aprovacoes"].append({"reference_id": reference_id, "valor": valor, "motivo": motivo})
        return {"approval_id": "APR-1", "status": "pending"}

    def registrar_interacao(customer_id, canal, mensagem, resposta, origem="ai-agent"):
        chamadas["interacoes"].append({"customer_id": customer_id, "canal": canal, "origem": origem})
        return {"interaction_id": "INT-1"}

    monkeypatch.setattr(quantum_client, "criar_reembolso", criar_reembolso)
    monkeypatch.setattr(quantum_client, "criar_aprovacao", criar_aprovacao)
    monkeypatch.setattr(quantum_client, "registrar_interacao", registrar_interacao)
    monkeypatch.setattr(quantum_client, "consultar_pedido", lambda order_id: ATRASADO)
    return chamadas


def _envio(monkeypatch, status):
    monkeypatch.setattr(quantum_client, "consultar_envio", lambda order_id: {"status": status})


def _cupom(percentual, motivo="atraso na entrega", email=CLIENTE["email"]):
    return tools.executar(
        "criar_cupom", {"order_id": PEDIDO["id"], "email": email, "motivo": motivo, "percentual": percentual}
    )


def test_atraso_ate_10_emite_automatico(monkeypatch, api_escrita):
    _envio(monkeypatch, "delayed")
    r = _cupom(10)
    assert r["status"] == "emitido"
    assert r["cupom"]["alcada"] == "automatica"
    assert r["cupom"]["valor"] == pytest.approx(331.58)
    assert len(api_escrita["reembolsos"]) == 1 and not api_escrita["aprovacoes"] and not api_escrita["interacoes"]
    assert api_escrita["reembolsos"][0]["chave"].endswith(f"cupom-{PEDIDO['id']}-10")


def test_atraso_entre_10_e_25_emite_e_avisa_supervisor(monkeypatch, api_escrita):
    _envio(monkeypatch, "delayed")
    r = _cupom(20)
    assert r["status"] == "emitido" and r["cupom"]["alcada"] == "supervisionada"
    assert api_escrita["interacoes"] == [{"customer_id": "CUS-1001", "canal": "supervisor", "origem": "policy-matrix"}]


def test_acima_de_25_vai_para_aprovacao_humana(monkeypatch, api_escrita):
    _envio(monkeypatch, "delayed")
    r = _cupom(30)
    assert r["status"] == "em_analise" and r["approval_id"] == "APR-1"
    assert not api_escrita["reembolsos"]
    assert tools.cupons_emitidos(PEDIDO["id"])[0]["status"] == "em_analise"


def test_sem_atraso_confirmado_vai_para_aprovacao_humana(monkeypatch, api_escrita):
    _envio(monkeypatch, "shipped")
    r = _cupom(5)
    assert r["status"] == "em_analise"
    assert "Atraso não confirmado" in r["motivo_alcada"]


def test_um_cupom_por_pedido(monkeypatch, api_escrita):
    _envio(monkeypatch, "delayed")
    assert _cupom(10)["status"] == "emitido"
    assert "Já existe um cupom" in _cupom(10)["erro"]
    assert len(api_escrita["reembolsos"]) == 1


@pytest.mark.parametrize("percentual", [0, -5, 150, "muito"])
def test_percentual_invalido_e_recusado(monkeypatch, api_escrita, percentual):
    _envio(monkeypatch, "delayed")
    assert "percentual" in _cupom(percentual)["erro"]
    assert not api_escrita["reembolsos"] and not api_escrita["aprovacoes"]


def test_cupom_de_pedido_de_outro_cliente_e_recusado(monkeypatch, api_escrita):
    _envio(monkeypatch, "delayed")
    monkeypatch.setattr(quantum_client, "buscar_clientes", lambda **_: [{**CLIENTE, "id": "CUS-9999"}])
    assert "não pertence" in _cupom(10)["erro"]


def test_api_recusa_reembolso_vira_aprovacao(monkeypatch, api_escrita):
    import httpx

    _envio(monkeypatch, "delayed")

    def recusa(*_, **__):
        req = httpx.Request("POST", "http://x/refunds")
        raise httpx.HTTPStatusError("422", request=req, response=httpx.Response(422, request=req))

    monkeypatch.setattr(quantum_client, "criar_reembolso", recusa)
    assert _cupom(10)["status"] == "em_analise"


def test_pedido_exige_email_do_dono(monkeypatch):
    monkeypatch.setattr(quantum_client, "consultar_cliente", lambda customer_id: CLIENTE)
    sem_email = tools._executar_funcao(tools.consultar_pedido, PEDIDO["id"])
    assert "informe o e-mail" in sem_email["erro"]
    outro = tools._executar_funcao(tools.consultar_pedido, PEDIDO["id"], "outra@pessoa.com")
    assert "não é o do comprador" in outro["erro"]
    ok = tools._executar_funcao(tools.consultar_pedido, PEDIDO["id"], CLIENTE["email"])
    assert ok["pedido"]["id"] == PEDIDO["id"] and ok["atraso_confirmado"] is False


def test_cliente_nao_expoe_lifetime_value(monkeypatch):
    monkeypatch.setattr(quantum_client, "buscar_clientes", lambda **_: [{**CLIENTE, "lifetime_value": 99999}])
    r = tools._executar_funcao(tools.consultar_cliente, CLIENTE["email"])
    assert "lifetime_value" not in str(r)
    assert r["cliente"]["customer_id"] == "CUS-1001"


def test_base_descarta_trecho_abaixo_do_limiar():
    r = tools._executar_funcao(tools.buscar_base_conhecimento, "xyz abc qwerty")
    assert r["trechos"] == [] and "aviso" in r
    r = tools._executar_funcao(tools.buscar_base_conhecimento, "Quantos dias tenho para devolver o produto?")
    assert r["trechos"] and all(t["score"] >= tools.config.KB_SCORE_MINIMO for t in r["trechos"])


def test_supervisor_aprova_e_emite(monkeypatch, api_escrita):
    _envio(monkeypatch, "delayed")
    _cupom(30)
    estado = {"status": "pending", "decision": None}
    monkeypatch.setattr(quantum_client, "consultar_aprovacao", lambda approval_id: {
        "approval_id": approval_id, "reference_id": PEDIDO["id"], "amount": 994.73, "reason": "x", **estado})

    def decidir(approval_id, decisao, comentario=""):
        estado.update(status=decisao, decision=decisao)
        return {}

    monkeypatch.setattr(quantum_client, "decidir_aprovacao", decidir)
    r = tools._executar_funcao(tools.decisao_supervisor, "APR-1", "approved", "ok")
    assert r["cupom"]["status"] == "aprovado" and r["cupom"]["codigo"].startswith("QTM-")
    assert api_escrita["reembolsos"][-1]["approval_id"] == "APR-1"
    # decidir de novo não gera um segundo reembolso
    assert "já foi decidida" in tools._executar_funcao(tools.decisao_supervisor, "APR-1", "approved")["erro"]
    assert len(api_escrita["reembolsos"]) == 1
