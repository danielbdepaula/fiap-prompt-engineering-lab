"""Ferramentas (tools) do Quantum Knowledge Agent.

Cada ferramenta tem duas partes:
  - a DEFINIÇÃO (nome, descrição e parâmetros em JSON Schema), que vai para o LLM decidir
    quando chamar a ferramenta e com quais argumentos;
  - a FUNÇÃO Python, que o agent.py executa quando o LLM pede a chamada.

O acesso às APIs já está pronto (quantum_client.py e kb.py). O que é de vocês são os blocos
marcados com "TODO [Aula 06] REGRAS": é ali que a política da loja vira código. O LLM pode
pedir qualquer coisa; quem decide o que pode ou não pode é a regra dentro da ferramenta.

Cada bloco começa com raise NotImplementedError. Enquanto algum desses raise existir em
REGRAS_OBRIGATORIAS, o chat não atende (agent.pendencias()). Apague o raise ao escrever a regra.

Ferramentas:
  buscar_base_conhecimento  -> knowledge base (/kb/chunks)
  consultar_politicas       -> policies (/policies)
  consultar_cliente         -> customers (/customers/search, /customers/{id}/context)
  consultar_pedido          -> orders (/orders/{id}, /orders/{id}/shipment) + devoluções do cliente
  consultar_reembolso       -> refunds (/refunds/{id})
  criar_cupom               -> Policy Matrix: orders + shipment + refunds/approvals/interactions
                               -> cupom gravado em data/cupons.json
  consultar_aprovacao       -> approvals (/approvals/{id}): status do protocolo de aprovação humana
  registrar_atendimento     -> interactions (POST /interactions): auditoria do atendimento

Policy Matrix do cupom (grupo-05, mesma regra do workflow n8n):
  atraso confirmado (envio "delayed") e até 10%     -> emite automático (POST /refunds)
  atraso confirmado e acima de 10% até 25%          -> emite e avisa o supervisor (POST /interactions)
  acima de 25% OU sem atraso confirmado             -> aprovação humana (POST /approvals), status em_analise

Decisão do supervisor (fora do LLM, equivale ao formulário HITL do n8n):
    python tools.py supervisor <approval_id> approved|rejected "comentário"

Teste no terminal (sem LLM):
    python tools.py buscar_base_conhecimento '{"pergunta": "Quantos dias tenho para devolver?"}'
    python tools.py consultar_pedido '{"order_id": "ORD-2026-10005", "email": "marina.oliveira@example.com"}'
    python tools.py criar_cupom '{"order_id": "ORD-2026-10023", "email": "igor.santana@example.com", "motivo": "atraso na entrega", "percentual": 10}'
    python tools.py consultar_aprovacao '{"approval_id": "APR-XXXX"}'
"""

import json
import re
import secrets
import sys
from datetime import date, timedelta

import httpx

import config
import kb
import quantum_client
from rastreio import checar


class RegraNegada(Exception):
    """Uma regra de negócio barrou a ação. A mensagem vai para o LLM explicar ao cliente."""


# ---------------------------------------------------------------- parâmetros das regras (grupo-05)

KB_MAX_TRECHOS = 3

# Policy Matrix do cupom (slide da aula / workflow n8n do grupo-05)
CUPOM_LIMITE_AUTO = 10  # até 10% com atraso confirmado: emite automático
CUPOM_LIMITE_SUPERVISIONADO = 25  # de 10% a 25% com atraso confirmado: emite e avisa o supervisor
CUPOM_VALIDADE_DIAS = 30
STATUS_ATRASO = "delayed"  # o pedido só está atrasado quando o envio tem este status
STATUS_PEDIDO_SEM_CUPOM = {"cancelled", "canceled", "refunded"}
# Cupom ativo ou em análise para o pedido bloqueia um segundo pedido de cupom
STATUS_CUPOM_ATIVO = {"emitido", "em_analise", "aprovado"}

_FORMATO_PEDIDO = re.compile(r"^ORD-\d{4}-\d+$")
_FORMATO_CLIENTE = re.compile(r"^CUS-\d+$")


# ================================================================ knowledge base


def buscar_base_conhecimento(pergunta: str) -> dict:
    trechos = kb.buscar(pergunta, k=4)

    # REGRAS da base de conhecimento (grupo-05)
    # 1) só vale como evidência o trecho com score >= KB_SCORE_MINIMO;
    # 2) no máximo KB_MAX_TRECHOS trechos, sem repetir doc + seção;
    # 3) nada acima do limiar -> lista vazia + aviso: o prompt manda encaminhar (needs_human = true).
    aceitos, vistos = [], set()
    for t in trechos:
        chave = (t["doc"], t["secao"])
        if t["score"] >= config.KB_SCORE_MINIMO and chave not in vistos:
            aceitos.append(t)
            vistos.add(chave)
    aceitos = aceitos[:KB_MAX_TRECHOS]

    resultado = {
        "trechos": [
            {k: t[k] for k in ("doc", "secao", "titulo", "texto", "score")} for t in aceitos
        ]
    }
    if not aceitos:
        resultado["aviso"] = (
            "Nenhum trecho da base tem evidência suficiente para esta pergunta. "
            "Não responda com conhecimento próprio: encaminhe para um atendente (needs_human = true)."
        )
    return resultado


def consultar_politicas(categoria: str) -> dict:
    return {"politicas": quantum_client.listar_politicas(categoria=categoria, pais="BR")}


# ================================================================ customers


def _cliente_por_email(email: str) -> dict:
    clientes = quantum_client.buscar_clientes(email=email.strip().lower())
    if not clientes:
        raise RegraNegada(f"Nenhum cliente cadastrado com o e-mail {email}.")
    return clientes[0]


def consultar_cliente(email: str) -> dict:
    cliente = _cliente_por_email(email)
    contexto = quantum_client.contexto_cliente(cliente["id"])

    # REGRAS de dados do cliente (grupo-05)
    # 1) o cadastro devolvido tem de ser o do e-mail informado (nunca outro cliente);
    # 2) sai só o necessário para o atendimento: nada de lifetime_value, país ou canal preferido.
    checar(
        str(cliente.get("email", "")).lower() == email.strip().lower(),
        "O e-mail informado não confere com o cadastro.",
        regra="cadastro do próprio e-mail",
    )
    return {
        "cliente": {
            "customer_id": cliente["id"],
            "nome": cliente.get("name"),
            "segmento": cliente.get("segment"),
            "fidelidade": cliente.get("loyalty_tier"),
            "cliente_desde": cliente.get("customer_since"),
        },
        "contexto": {
            k: contexto.get(k) for k in ("total_orders", "open_orders", "open_support_cases") if k in contexto
        },
    }


# ================================================================ orders


def consultar_pedido(order_id: str, email: str | None = None) -> dict:
    pedido = quantum_client.consultar_pedido(order_id.strip().upper())
    try:
        envio = quantum_client.consultar_envio(pedido["id"])
    except quantum_client.NaoEncontrado:
        envio = None  # pedido ainda sem envio
    devolucoes = [
        d for d in quantum_client.devolucoes_do_cliente(pedido["customer_id"]) if d["order_id"] == pedido["id"]
    ]

    # REGRAS da consulta de pedido (grupo-05)
    # 1) exige o e-mail do comprador; 2) o e-mail precisa ser o do dono do pedido;
    # 3) atraso só quando o envio está "delayed" (não comparar datas com hoje: a base usa outra data).
    checar(bool(email and email.strip()), "Para consultar o pedido, informe o e-mail usado na compra.",
           regra="e-mail informado")
    dono = quantum_client.consultar_cliente(pedido["customer_id"])
    checar(
        str(dono.get("email", "")).lower() == email.strip().lower(),
        "O e-mail informado não é o do comprador deste pedido.",
        regra="dono do pedido",
    )

    return {
        "pedido": {k: pedido.get(k) for k in ("id", "customer_id", "status", "created_at", "total", "currency", "items")},
        "envio": (
            {
                k: envio.get(k)
                for k in ("carrier", "status", "tracking_code", "estimated_delivery", "last_update", "events")
            }
            if envio
            else None
        ),
        "atraso_confirmado": bool(envio and envio.get("status") == STATUS_ATRASO),
        "devolucoes": [
            {k: d.get(k) for k in ("return_id", "sku", "reason", "status")} for d in devolucoes
        ],
    }


# ================================================================ refunds


def consultar_reembolso(refund_id: str) -> dict:
    return {"reembolso": quantum_client.consultar_reembolso(refund_id.strip().upper())}


# ================================================================ cupons


def _ler_cupons() -> list[dict]:
    if not config.CUPONS_PATH.exists():
        return []
    return json.loads(config.CUPONS_PATH.read_text(encoding="utf-8"))


def _salvar_cupons(cupons: list[dict]) -> None:
    config.CUPONS_PATH.parent.mkdir(exist_ok=True)
    config.CUPONS_PATH.write_text(json.dumps(cupons, ensure_ascii=False, indent=2), encoding="utf-8")


def _gravar_cupom(cupom: dict) -> None:
    cupons = _ler_cupons()
    cupons.append(cupom)
    _salvar_cupons(cupons)


def _atualizar_cupom(approval_id: str, **campos) -> dict | None:
    """Atualiza o registro local do cupom que está aguardando a aprovação approval_id."""
    cupons = _ler_cupons()
    for c in cupons:
        if c.get("approval_id") == approval_id:
            c.update(campos)
            _salvar_cupons(cupons)
            return c
    return None


def cupons_emitidos(order_id: str | None = None) -> list[dict]:
    return [c for c in _ler_cupons() if order_id is None or c["order_id"] == order_id]


def _codigo_cupom() -> str:
    return f"QTM-{secrets.token_hex(3).upper()}"


def _abrir_aprovacao(base: dict, motivo_alcada: str) -> dict:
    """HITL: abre a aprovação na API, grava o cupom como em_analise e devolve o protocolo."""
    aprovacao = quantum_client.criar_aprovacao(
        tipo="refund",
        reference_id=base["order_id"],
        motivo=f"{motivo_alcada}. Pedido do cliente: {base['percentual']}% por {base['motivo']}",
        valor=base["valor"],
        chave_idempotencia=base["chave_idempotencia"],
    )
    cupom = {**base, "status": "em_analise", "alcada": "aprovacao_humana", "motivo_alcada": motivo_alcada,
             "approval_id": aprovacao.get("approval_id"), "codigo": None, "valido_ate": None}
    _gravar_cupom(cupom)
    return {
        "status": "em_analise",
        "approval_id": cupom["approval_id"],
        "order_id": base["order_id"],
        "percentual": base["percentual"],
        "motivo_alcada": motivo_alcada,
        "mensagem": (
            f"Solicitação encaminhada para aprovação de um supervisor. Protocolo: {cupom['approval_id']}. "
            "Não prometa aprovação."
        ),
    }


def criar_cupom(order_id: str, email: str, motivo: str, percentual: float) -> dict:
    # Tudo o que a regra pode precisar já vem carregado das APIs:
    pedido = quantum_client.consultar_pedido(order_id.strip().upper())
    cliente = _cliente_por_email(email)
    contexto = quantum_client.contexto_cliente(cliente["id"])  # returns_last_12_months, open_orders...
    devolucoes = quantum_client.devolucoes_do_cliente(cliente["id"])  # status "refunded" = já reembolsado
    anteriores = cupons_emitidos(pedido["id"])  # cupons que o agente já deu para este pedido

    # ------------------------------------------------ REGRAS do cupom (grupo-05)
    # Validações: qualquer falha -> RegraNegada (status "erro" para o cliente, nada é gravado).
    try:
        percentual = float(percentual)
    except (TypeError, ValueError):
        percentual = float("nan")
    motivo = (motivo or "").strip()
    checar(bool(_FORMATO_PEDIDO.match(pedido["id"])), "Número do pedido fora do formato ORD-2026-10023.",
           regra="formato do pedido")
    checar(0 < percentual <= 100, "O percentual de desconto precisa ser um número maior que 0 e até 100.",
           regra="percentual válido")
    checar(bool(motivo), "Informe o motivo do pedido de compensação.", regra="motivo informado")
    checar(pedido["customer_id"] == cliente["id"], "Este pedido não pertence ao e-mail informado.",
           regra="dono do pedido")
    checar(str(pedido.get("status", "")).lower() not in STATUS_PEDIDO_SEM_CUPOM,
           f"Pedido com status {pedido.get('status')} não recebe cupom.", regra="status do pedido")
    checar(
        not any(d["order_id"] == pedido["id"] and d.get("status") == "refunded" for d in devolucoes),
        "Este pedido já foi reembolsado.", regra="pedido sem reembolso",
    )
    checar(
        not any(c.get("status", "emitido") in STATUS_CUPOM_ATIVO for c in anteriores),
        "Já existe um cupom emitido ou em análise para este pedido.", regra="um cupom por pedido",
    )

    # Policy Matrix: valor e status do envio vêm da API, nunca do modelo.
    try:
        envio = quantum_client.consultar_envio(pedido["id"])
    except quantum_client.NaoEncontrado:
        envio = {}
    status_envio = str(envio.get("status") or "sem_envio")
    atraso_confirmado = status_envio == STATUS_ATRASO
    percentual = round(percentual, 2)
    valor = round(float(pedido["total"]) * percentual / 100, 2)
    base = {
        "order_id": pedido["id"],
        "customer_id": cliente["id"],
        "percentual": percentual,
        "valor": valor,
        "moeda": pedido.get("currency", "BRL"),
        "motivo": motivo,
        "status_envio": status_envio,
        "atraso_confirmado": atraso_confirmado,
        "criado_em": date.today().isoformat(),
        # chave fixa por pedido e percentual: repetir o pedido não gera uma operação nova
        "chave_idempotencia": f"{config.QUANTUM_LAB_GROUP}-cupom-{pedido['id']}-{percentual:g}",
    }

    if not atraso_confirmado:
        tier, motivo_alcada = "hitl", f"Atraso não confirmado (status do envio: {status_envio})"
    elif percentual <= CUPOM_LIMITE_AUTO:
        tier, motivo_alcada = "auto", f"Atraso confirmado e desconto de até {CUPOM_LIMITE_AUTO}%"
    elif percentual <= CUPOM_LIMITE_SUPERVISIONADO:
        tier, motivo_alcada = "supervisionada", (
            f"Atraso confirmado e desconto entre {CUPOM_LIMITE_AUTO}% e {CUPOM_LIMITE_SUPERVISIONADO}%"
        )
    else:
        tier, motivo_alcada = "hitl", f"Desconto acima de {CUPOM_LIMITE_SUPERVISIONADO}%"
    checar(True, "", regra=f"Policy Matrix: {tier} ({motivo_alcada})")

    if tier == "hitl":
        return _abrir_aprovacao(base, motivo_alcada)

    # Emissão (auto ou supervisionada): grava o reembolso na API.
    try:
        reembolso = quantum_client.criar_reembolso(
            pedido["id"], valor, f"{motivo} ({percentual:g}%, {motivo_alcada})",
            chave_idempotencia=base["chave_idempotencia"],
        )
    except httpx.HTTPStatusError as erro:
        # A API recusou o reembolso direto (ex.: acima do limite automático): vira decisão humana.
        return _abrir_aprovacao(base, f"{motivo_alcada}; a API exigiu aprovação ({erro.response.status_code})")

    aviso_supervisor = None
    if tier == "supervisionada":
        try:
            aviso = quantum_client.registrar_interacao(
                customer_id=cliente["id"],
                canal="supervisor",
                mensagem=(
                    f"Aviso ao supervisor: cupom de {percentual:g}% (R$ {valor:.2f}) emitido no pedido "
                    f"{pedido['id']}, reembolso {reembolso.get('refund_id')}. Motivo: {motivo_alcada}"
                ),
                resposta="Cupom emitido pela alçada supervisionada; revisar no fechamento.",
                origem="policy-matrix",
            )
            aviso_supervisor = aviso.get("interaction_id")
        except httpx.HTTPError:
            aviso_supervisor = "falhou"  # o cupom vale; o aviso fica pendente no registro local

    cupom = {
        **base,
        "codigo": _codigo_cupom(),
        "status": "emitido",
        "alcada": "automatica" if tier == "auto" else "supervisionada",
        "motivo_alcada": motivo_alcada,
        "refund_id": reembolso.get("refund_id"),
        "valor": reembolso.get("amount", valor),
        "aviso_supervisor": aviso_supervisor,
        "valido_ate": (date.today() + timedelta(days=CUPOM_VALIDADE_DIAS)).isoformat(),
    }
    _gravar_cupom(cupom)
    return {
        "status": "emitido",
        "cupom": {k: cupom[k] for k in (
            "codigo", "order_id", "percentual", "valor", "moeda", "alcada", "refund_id", "valido_ate"
        )},
        "mensagem": (
            f"Cupom {cupom['codigo']} de {percentual:g}% emitido: R$ {cupom['valor']:.2f} "
            f"(reembolso {cupom['refund_id']})."
            + (" Supervisor avisado." if tier == "supervisionada" else "")
        ),
    }


# ================================================================ approvals (HITL)


def consultar_aprovacao(approval_id: str) -> dict:
    """Leitura do protocolo de aprovação humana. O agente só consulta: quem decide é o supervisor."""
    approval_id = approval_id.strip()
    ap = quantum_client.consultar_aprovacao(approval_id)
    checar(ap.get("lab_group") in (None, config.QUANTUM_LAB_GROUP), "Protocolo não encontrado.",
           regra="protocolo do grupo")
    local = next((c for c in _ler_cupons() if c.get("approval_id") == approval_id), None)
    return {
        "aprovacao": {k: ap.get(k) for k in ("approval_id", "reference_id", "amount", "status", "decision", "comment")},
        "cupom": (
            {k: local.get(k) for k in ("codigo", "percentual", "valor", "status", "refund_id", "valido_ate")}
            if local
            else None
        ),
    }


def decisao_supervisor(approval_id: str, decisao: str, comentario: str = "") -> dict:
    """Formulário do supervisor (HITL). NÃO é exposta ao LLM: roda pelo terminal.

    Só decide aprovação que existe e ainda está pendente. Aprovado: registra a decisão,
    emite o reembolso com approval_id e o cupom. Rejeitado: só registra a decisão.
    """
    approval_id = approval_id.strip()
    decisao = decisao.strip().lower()
    checar(decisao in ("approved", "rejected"), "A decisão deve ser approved ou rejected.", regra="decisão válida")
    ap = quantum_client.consultar_aprovacao(approval_id)
    status = str(ap.get("status") or "").lower()
    checar(not ap.get("decision") and status not in ("approved", "rejected"),
           f"A aprovação {approval_id} já foi decidida ({ap.get('decision') or status}). Nenhum reembolso novo foi gerado.",
           regra="aprovação pendente")

    quantum_client.decidir_aprovacao(approval_id, decisao, comentario or "Decisão do supervisor")
    if decisao == "rejected":
        _atualizar_cupom(approval_id, status="rejeitado", decidido_em=date.today().isoformat())
        return {"resultado": f"Rejeitado. Decisão registrada na aprovação {approval_id}; nenhum reembolso emitido."}

    reembolso = quantum_client.criar_reembolso(
        ap["reference_id"], ap["amount"], ap.get("reason", "Aprovado pelo supervisor"),
        approval_id=approval_id, chave_idempotencia=f"{config.QUANTUM_LAB_GROUP}-aprovado-{approval_id}",
    )
    cupom = _atualizar_cupom(
        approval_id, status="aprovado", codigo=_codigo_cupom(), refund_id=reembolso.get("refund_id"),
        valor=reembolso.get("amount", ap["amount"]), decidido_em=date.today().isoformat(),
        valido_ate=(date.today() + timedelta(days=CUPOM_VALIDADE_DIAS)).isoformat(),
    )
    return {
        "resultado": (
            f"Aprovado. Reembolso {reembolso.get('refund_id')} de R$ {reembolso.get('amount', ap['amount'])} "
            f"emitido para o pedido {ap['reference_id']}."
        ),
        "cupom": cupom,
    }


# ================================================================ interactions (auditoria)


def registrar_atendimento(customer_id: str, pergunta: str, resposta: str) -> dict:
    customer_id = (customer_id or "").strip().upper() or "NAO_IDENTIFICADO"
    if customer_id == "NAO_IDENTIFICADO":
        customer_id = "nao_identificado"
    checar(customer_id == "nao_identificado" or bool(_FORMATO_CLIENTE.match(customer_id)),
           "customer_id deve ser no formato CUS-1007 ou nao_identificado.", regra="cliente válido")
    checar(bool(pergunta.strip()) and bool(resposta.strip()), "Resumo da pergunta e da resposta são obrigatórios.",
           regra="resumo preenchido")
    registro = quantum_client.registrar_interacao(
        customer_id=customer_id, canal="chat", mensagem=pergunta.strip()[:1000], resposta=resposta.strip()[:1000]
    )
    return {"registro": {"interaction_id": registro.get("interaction_id")}}


# ================================================================ definições para o LLM

FERRAMENTAS = [
    {
        "nome": "buscar_base_conhecimento",
        "descricao": (
            "Busca trechos das políticas da Quantum Commerce (devolução, troca, garantia, avaria, entrega, "
            "segurança e FAQ). Devolve doc, secao, titulo, texto e score de cada trecho. Use para qualquer "
            "pergunta sobre regras da loja. Cite doc e secao dos trechos usados."
        ),
        "parametros": {
            "type": "object",
            "properties": {"pergunta": {"type": "string", "description": "A dúvida do cliente, em português."}},
            "required": ["pergunta"],
        },
        "funcao": buscar_base_conhecimento,
    },
    {
        "nome": "consultar_politicas",
        "descricao": (
            "Lista as políticas oficiais resumidas de uma categoria (cancellation, fraud, price_match, refund, "
            "returns, shipping, warranty)."
        ),
        "parametros": {
            "type": "object",
            "properties": {
                "categoria": {
                    "type": "string",
                    "enum": ["cancellation", "fraud", "price_match", "refund", "returns", "shipping", "warranty"],
                }
            },
            "required": ["categoria"],
        },
        "funcao": consultar_politicas,
    },
    {
        "nome": "consultar_cliente",
        "descricao": "Dados cadastrais e resumo de relacionamento de um cliente, a partir do e-mail.",
        "parametros": {
            "type": "object",
            "properties": {"email": {"type": "string", "description": "E-mail do cliente."}},
            "required": ["email"],
        },
        "funcao": consultar_cliente,
    },
    {
        "nome": "consultar_pedido",
        "descricao": (
            "Consulta um pedido pelo número (ex.: ORD-2026-10005): status, itens, valores, rastreio do envio e "
            "devoluções abertas. Informe o e-mail do comprador quando o cliente tiver dito."
        ),
        "parametros": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Número do pedido, formato ORD-AAAA-NNNNN."},
                "email": {"type": "string", "description": "E-mail do comprador, se o cliente informou."},
            },
            "required": ["order_id"],
        },
        "funcao": consultar_pedido,
    },
    {
        "nome": "consultar_reembolso",
        "descricao": "Consulta o status de um reembolso pelo identificador.",
        "parametros": {
            "type": "object",
            "properties": {"refund_id": {"type": "string"}},
            "required": ["refund_id"],
        },
        "funcao": consultar_reembolso,
    },
    {
        "nome": "criar_cupom",
        "descricao": (
            "Solicita cupom ou compensação para um pedido. Aplica a Policy Matrix da Quantum Commerce: consulta "
            "valor e status do envio na API, emite o cupom quando permitido ou abre aprovação humana. Retorna "
            "status (emitido ou em_analise), valor, percentual e protocolo (approval_id). Chame no máximo uma vez "
            "por pedido; se ela recusar, explique o motivo ao cliente e não tente de novo com outros valores."
        ),
        "parametros": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Número do pedido, formato ORD-AAAA-NNNNN."},
                "email": {"type": "string", "description": "E-mail do comprador."},
                "motivo": {"type": "string", "description": "O problema relatado, em poucas palavras."},
                "percentual": {"type": "number", "description": "Percentual de desconto pedido (0 a 100)."},
            },
            "required": ["order_id", "email", "motivo", "percentual"],
        },
        "funcao": criar_cupom,
    },
    {
        "nome": "consultar_aprovacao",
        "descricao": (
            "Consulta o andamento de um protocolo de aprovação humana (approval_id) aberto por criar_cupom: "
            "status (pending, approved, rejected) e, se aprovado, o cupom emitido. Só leitura."
        ),
        "parametros": {
            "type": "object",
            "properties": {"approval_id": {"type": "string", "description": "Protocolo da aprovação."}},
            "required": ["approval_id"],
        },
        "funcao": consultar_aprovacao,
    },
    {
        "nome": "registrar_atendimento",
        "descricao": (
            "Registra o atendimento para auditoria da Quantum Commerce. Chame uma vez, antes da resposta final, "
            "quando o atendimento envolveu pedido ou cupom."
        ),
        "parametros": {
            "type": "object",
            "properties": {
                "customer_id": {
                    "type": "string",
                    "description": "ID do cliente (ex.: CUS-1007) devolvido pelas ferramentas, ou nao_identificado.",
                },
                "pergunta": {"type": "string", "description": "Resumo da pergunta do cliente."},
                "resposta": {"type": "string", "description": "Resumo da resposta dada ao cliente."},
            },
            "required": ["customer_id", "pergunta", "resposta"],
        },
        "funcao": registrar_atendimento,
    },
]

_POR_NOME = {f["nome"]: f for f in FERRAMENTAS}

# Ferramentas cujas regras o grupo precisa escrever antes de o chat atender.
REGRAS_OBRIGATORIAS = ("buscar_base_conhecimento", "consultar_cliente", "consultar_pedido", "criar_cupom")


def executar(nome: str, argumentos: dict) -> dict:
    """Executa a ferramenta pedida pelo LLM. Erros viram {"erro": ...} para o LLM explicar ao cliente."""
    if nome not in _POR_NOME:
        return {"erro": f"Ferramenta desconhecida: {nome}"}
    return _executar(nome, argumentos)


def executar_registrando(nome: str, argumentos: dict) -> tuple[dict, list[dict]]:
    """Como executar(), e devolve também os endpoints da API consultados: [{"metodo", "rota", "status"}]."""
    with quantum_client.registrar() as endpoints:
        resultado = executar(nome, argumentos)
    return resultado, endpoints


def _executar(nome: str, argumentos: dict) -> dict:
    return _executar_funcao(_POR_NOME[nome]["funcao"], _nome=nome, **argumentos)


def _executar_funcao(funcao, *args, _nome: str | None = None, **kwargs) -> dict:
    nome = _nome or funcao.__name__
    try:
        return funcao(*args, **kwargs)
    except RegraNegada as erro:
        return {"erro": f"Recusado pela regra da loja: {erro}"}
    except quantum_client.NaoEncontrado as erro:
        return {"erro": f"Não encontrado na Quantum Commerce: {erro}"}
    except httpx.HTTPStatusError as erro:
        return {"erro": f"A API da Quantum Commerce recusou a operação (HTTP {erro.response.status_code})."}
    except httpx.HTTPError as erro:
        return {"erro": f"A API da Quantum Commerce não respondeu: {type(erro).__name__}"}
    except NotImplementedError as erro:
        return {"erro": f"Ferramenta ainda não disponível: {erro}"}
    except TypeError as erro:
        return {"erro": f"Argumentos inválidos para {nome}: {erro}"}


if __name__ == "__main__":
    # Usa o módulo "tools" importado (e não __main__) para que a RegraNegada lançada por
    # rastreio.checar seja a mesma classe tratada em _executar_funcao.
    import tools as _tools

    if len(sys.argv) >= 4 and sys.argv[1] == "supervisor":
        # python tools.py supervisor <approval_id> approved|rejected "comentário"
        resultado = _tools._executar_funcao(_tools.decisao_supervisor, *sys.argv[2:5])
        print(json.dumps(resultado, ensure_ascii=False, indent=2, default=str))
        sys.exit(0)
    if len(sys.argv) != 3 or sys.argv[1] not in _POR_NOME:
        print(__doc__.split("Teste no terminal (sem LLM):")[1])
        sys.exit(2)
    print(json.dumps(_tools.executar(sys.argv[1], json.loads(sys.argv[2])), ensure_ascii=False, indent=2))
