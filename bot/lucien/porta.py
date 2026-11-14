"""A porta de entrada deliberada da tabela de fatos.

O LUCIEN escreve lendo a conversa, atrás do turno, por acúmulo. Isso cobre bem o
que é dito de passagem — mas **não cobre o ato deliberado**: o operador diz *"minha
preferência é X"* e o agente precisa poder responder *"registrei na tabela de fatos,
vigente desde hoje, origem #N"* em vez de *"salvei num arquivo"*.

Até este módulo existir, o único caminho era o arquivo `.md` — que não tem
vigência, não tem origem e não tem revogação. Foi assim que uma preferência do
operador foi parar numa pasta de knowledge sem carimbo nenhum, e é essa a bagunça
que este módulo fecha.

O QUE ESTE MÓDULO **NÃO** RELAXA
---------------------------------
**A origem continua obrigatória.** `lucien_claims.source_message_id` é
`NOT NULL REFERENCES messages(id)` — e isso é a trava que sustenta a confiança do
registro inteiro. A porta não contorna: ela **resolve** a mensagem real do
operador no tópico corrente e amarra a afirmação nela. Uma afirmação registrada
por aqui aponta para uma fala que existe e pode ser aberta com
`kobe-remember --ver <n>`.

Consequência aceita de propósito: **não dá para registrar por aqui um fato que
nunca foi dito.** Fato que só existe dentro de um arquivo continua sem entrada —
e a saída para ele é dizê-lo, não afrouxar a chave estrangeira.

A DATA É A DO FATO, NÃO A DA GRAVAÇÃO
--------------------------------------
`valid_from` recebe o `created_at` da mensagem de origem, igual ao que o LUCIEN
faz. Se fosse `NOW()`, uma afirmação registrada hoje sobre algo dito ontem
nasceria mentindo sobre quando passou a valer.

QUEM DÁ O COMMIT É QUEM CHAMA — E ISSO NÃO É DETALHE
-----------------------------------------------------
`registrar` e `revogar` **não commitam**. Quem commita é o chamador (o
`kobe-fato`). Duas razões, e a segunda foi paga com erro:

1. Uma função de biblioteca que commita não compõe — não dá para gravar duas
   afirmações na mesma transação nem desfazer a segunda sem desfazer a primeira.
2. **Teste que roda dentro de transação revertida deixa de isolar** se a função
   commita por dentro. Aconteceu: a primeira versão deste módulo commitava, e a
   suíte gravou sete linhas de teste no banco de desenvolvimento — exatamente o
   tipo de poluição que a porta existe para evitar.


CONFIANÇA: ALTA, EXCETO QUANDO A ORIGEM É ÁUDIO
------------------------------------------------
Fala direta do operador é a evidência mais forte que existe — nasce `alta`. Mas
se a mensagem de origem veio de transcrição, cai para `media`, pela mesma razão
que o LUCIEN aplica: transcrição erra, e erro de transcrição virando fato
permanente já aconteceu neste acervo.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

from bot.lucien import store

logger = logging.getLogger("kobe.lucien.porta")

# Os quatro tipos são os do schema. O vocabulário de fora é em português porque
# quem chama é o agente, em conversa — traduzir aqui evita que o jargão do banco
# vaze para o único lugar onde ele não ajuda.
TIPOS = {
    "decisao": "decision",
    "aberto": "open",
    "preferencia": "preference",
    "fato": "fact",
}

STATEMENT_MIN = 20
STATEMENT_MAX = 400

# Quanto o comando espera pelo vetor antes de desistir e deixar para o curador.
TETO_VETOR_S = 10.0


class PortaRecusou(Exception):
    """A porta recusou a gravação, e a mensagem diz por quê.

    Recusa é resposta legítima: registro ruim é pior que registro ausente,
    porque ele entra no boletim com cara de verdade apurada.
    """


def _mensagem_de_origem(cx, topic_id: str, *, seq: Optional[int]) -> dict:
    """A fala do operador que origina a afirmação.

    Sem `seq`, pega a **última mensagem do operador** naquele tópico — que, no
    caminho normal (o agente chamando durante o turno), é exatamente a mensagem
    que acabou de chegar e que contém o que ele disse.
    """
    cur = cx.cursor()
    if seq is not None:
        cur.execute(
            "SELECT id, seq, created_at, audio_transcribed, content, topic_id"
            "  FROM messages WHERE topic_id = %s AND seq = %s",
            (topic_id, int(seq)),
        )
    else:
        cur.execute(
            "SELECT id, seq, created_at, audio_transcribed, content, topic_id"
            "  FROM messages WHERE topic_id = %s AND role = 'user'"
            " ORDER BY seq DESC LIMIT 1",
            (topic_id,),
        )
    linha = cur.fetchone()
    if linha is None:
        raise PortaRecusou(
            "não achei mensagem de origem neste tópico. A porta não grava "
            "afirmação sem origem real — é a trava que sustenta o registro."
        )
    if linha["seq"] is None:
        raise PortaRecusou(
            f"a mensagem de origem não tem `seq` (mensagem antiga, anterior à "
            f"migration 007). Passe --origem com um seq válido."
        )
    return linha


def _conferir(assunto: str, afirmacao: str, tipo: str) -> None:
    if tipo not in TIPOS:
        raise PortaRecusou(
            f"tipo {tipo!r} não existe. Os quatro são: {', '.join(sorted(TIPOS))}."
        )
    if not assunto.strip():
        raise PortaRecusou("o assunto não pode ser vazio — é ele que agrupa e deduplica.")
    n = len(afirmacao.strip())
    if n < STATEMENT_MIN:
        raise PortaRecusou(
            f"a afirmação tem {n} caracteres e o mínimo é {STATEMENT_MIN}. "
            "Afirmação curta demais não se sustenta sozinha daqui a três meses."
        )
    if n > STATEMENT_MAX:
        raise PortaRecusou(
            f"a afirmação tem {n} caracteres e o teto é {STATEMENT_MAX}. "
            "O teto não é burocracia: é o que mantém o boletim plural. "
            "Se não cabe numa frase, provavelmente são duas afirmações — ou é "
            "documento, e documento vai para arquivo."
        )


def registrar(
    cx,
    *,
    topic_id: str,
    assunto: str,
    afirmacao: str,
    tipo: str,
    origem_seq: Optional[int] = None,
) -> dict[str, Any]:
    """Grava uma afirmação como **do operador**, com origem, data e vigência.

    Devolve o que o agente precisa para relatar de volta: o id, o `seq` da origem
    e a data de vigência — para a frase ser *"registrei na tabela de fatos, vigente desde
    <data>, origem #<seq>"* e não *"salvei"*.
    """
    _conferir(assunto, afirmacao, tipo)
    origem = _mensagem_de_origem(cx, topic_id, seq=origem_seq)

    assunto, afirmacao = assunto.strip(), afirmacao.strip()
    chave = store.slug(assunto)

    cur = cx.cursor()
    # Dedupe barato: mesma afirmação, mesmo assunto, ainda vigente. Sem isto, o
    # agente que repete a chamada num retry duplica a linha no boletim.
    cur.execute(
        "SELECT id FROM lucien_claims"
        " WHERE topic_id = %s AND subject_slug = %s AND status = 'vigente'"
        "   AND lower(statement) = lower(%s) LIMIT 1",
        (topic_id, chave, afirmacao),
    )
    ja = cur.fetchone()
    if ja:
        return {"id": str(ja["id"]), "duplicata": True, "seq": int(origem["seq"])}

    confianca = "media" if origem["audio_transcribed"] else "alta"
    cur.execute(
        "INSERT INTO lucien_claims (topic_id, subject, subject_slug, statement,"
        " kind, status, confidence, valid_from, source_message_id, source_seq,"
        " created_by)"
        " VALUES (%s,%s,%s,%s,%s,'vigente',%s,%s,%s,%s,'operador') RETURNING id",
        (topic_id, assunto, chave, afirmacao, TIPOS[tipo], confianca,
         origem["created_at"], origem["id"], origem["seq"]),
    )
    novo = str(cur.fetchone()["id"])
    store._evento(
        cx, novo, "created", None,
        {"source_seq": int(origem["seq"]), "audio": bool(origem["audio_transcribed"]),
         "confianca": confianca, "porta": "deliberada"},
        None, actor="operador",
    )
    return {
        "id": novo,
        "duplicata": False,
        "seq": int(origem["seq"]),
        "valid_from": origem["created_at"],
        "confianca": confianca,
    }


def gerar_vetor(cx, claim_id: str, *, cliente=None) -> dict[str, Any]:
    """Gera o vetor de busca da afirmação recém-gravada. **Nunca levanta.**

    Chamar SÓ depois do commit do `registrar` — é a lei do
    `consulta.embeddar_pendentes`: a afirmação não pode deixar de ser gravada
    porque o serviço de embedding estava fora. O trabalho roda num bloco de
    transação próprio (`cx.transaction()`): dentro de uma transação aberta vira
    savepoint e quem commita é o chamador — é o que mantém os testes isolados;
    fora dela, o bloco abre e fecha a sua. Se falhar, desfaz só o vetor, e a
    afirmação fica como sempre ficou (sem vetor, achável por palavra e
    identificador, completada pelo curador).

    Por que existe: sem isto a perna de sentido só alcançava o fato na próxima
    passada do curador — medido, 2 de 8 fatos recém-gravados achados contra 6 de
    8 com o vetor na hora. E a falha **não pode ser muda**: o retorno traz o
    motivo, para o comando dizer em uma linha.

    Teto de espera de `TETO_VETOR_S`, sem nova tentativa: a porta é caminho
    interativo — o operador está esperando a resposta. O curador segue com o
    teto dele.
    """
    from bot.lucien import consulta

    inicio = time.monotonic()
    try:
        cli = cliente
        if cli is None:
            from bot.search import embedder
            cli = embedder._client().with_options(
                timeout=TETO_VETOR_S, max_retries=0)
        with cx.transaction():  # savepoint: a falha desfaz só o vetor
            n = consulta.embeddar_pendentes(cx, limite=1, ids=[claim_id],
                                            cliente=cli)
        return {"ok": True, "gerados": n, "motivo": None,
                "segundos": time.monotonic() - inicio}
    except Exception as exc:  # noqa: BLE001 — qualquer falha aqui é a mesma: sem vetor por ora
        logger.warning("porta: vetor de %s não saiu: %s", claim_id, exc)
        return {"ok": False, "gerados": 0, "motivo": f"{type(exc).__name__}: {exc}",
                "segundos": time.monotonic() - inicio}


def revogar(cx, claim_id: str, *, motivo: str) -> dict[str, Any]:
    """Tira uma afirmação de vigência. **Não apaga** — data o fim.

    Só o operador revoga o que é do operador (ver a trava no `store`), e revogar
    tem que ser tão barato quanto registrar: se sair for difícil, ninguém entra.
    """
    if not motivo.strip():
        raise PortaRecusou("revogação sem motivo não entra — o motivo é o que se lê depois.")
    antes = store._imagem(cx, claim_id)
    if antes is None:
        raise PortaRecusou(f"afirmação {claim_id} não existe.")
    if antes["status"] != "vigente":
        raise PortaRecusou(
            f"afirmação {claim_id} já está com status {antes['status']!r} — "
            "nada a revogar."
        )
    cur = cx.cursor()
    cur.execute(
        "UPDATE lucien_claims SET status = 'abandonada', valid_to = %s,"
        " updated_at = NOW() WHERE id = %s",
        (datetime.now(timezone.utc), claim_id),
    )
    store._evento(cx, claim_id, "abandoned", antes,
                  {"motivo": motivo.strip()[:300], "porta": "deliberada"},
                  None, actor="operador")
    return {"id": claim_id, "statement": antes["statement"]}


def listar(cx, topic_id: str, *, limite: int = 30) -> list[dict]:
    """O que o operador registrou por esta porta, mais recente primeiro."""
    cur = cx.cursor()
    cur.execute(
        "SELECT id, subject, statement, kind, status, valid_from, source_seq"
        "  FROM lucien_claims WHERE topic_id = %s AND created_by = 'operador'"
        " ORDER BY valid_from DESC LIMIT %s",
        (topic_id, limite),
    )
    return list(cur.fetchall())


# ── A revisão da memória (F5): as correções que o operador pede ──────────────
#
# O operador recebe a revisão no PRIVADO e responde lá: "o 3 tá errado", "a 12 já
# entreguei". O fato corrigido vive no tópico dele (Dev Kobe, Olimpo…); a fala que
# pede a correção vive no privado. Então a origem destas operações é
# **explicitamente de outro tópico** — e isso NÃO afrouxa a trava:
#
#   * a origem continua sendo uma mensagem REAL do operador, resolvida no banco,
#     com `seq` (que é único no sistema inteiro — `kobe-remember --ver <seq>` abre
#     de qualquer tópico);
#   * na correção que cria afirmação nova, `source_message_id` continua
#     `NOT NULL REFERENCES messages(id)` e aponta para essa fala;
#   * o histórico grava `origem_seq` e `origem_topico` por escrito, junto com a
#     frase dele — daqui a seis meses dá para saber quem pediu, quando, onde e
#     com que palavras.
#
# Nenhuma destas funções commita (regra do módulo) e nenhuma apaga nada.

ACOES_ENCERRAR = {"closed": "fechada", "abandoned": "abandonada"}
FRASE_MAX = 500


def origem_da_fala(cx, topic_id: str, *, seq: Optional[int] = None) -> dict:
    """A fala do operador que origina uma correção — por padrão, a última dele
    no tópico de onde o comando foi chamado (o privado, na revisão)."""
    return _mensagem_de_origem(cx, topic_id, seq=seq)


def _detalhe(origem: dict, frase: str, extra: Optional[dict]) -> dict:
    frase = (frase or "").strip()
    if not frase:
        raise PortaRecusou(
            "correção sem a frase do operador não entra — é a frase que explica, "
            "daqui a seis meses, por que o registro mudou."
        )
    d = {
        "porta": "revisao",
        "frase": frase[:FRASE_MAX],
        "origem_seq": int(origem["seq"]),
        "origem_topico": str(origem["topic_id"]),
    }
    if extra:
        d.update(extra)
    return d


def _vigente(cx, claim_id: str) -> dict:
    antes = store._imagem(cx, claim_id)
    if antes is None:
        raise PortaRecusou(f"afirmação {claim_id} não existe.")
    if antes["status"] != "vigente":
        raise PortaRecusou(
            f"afirmação {claim_id} já está com status {antes['status']!r} — "
            "só se corrige o que está valendo."
        )
    return antes


def _sair_de_vigencia(cx, claim_id: str, status: str, action: str, *,
                      origem: dict, frase: str, extra: Optional[dict]) -> dict:
    detalhe = _detalhe(origem, frase, extra)
    antes = _vigente(cx, claim_id)
    cx.cursor().execute(
        "UPDATE lucien_claims SET status = %s, valid_to = %s, updated_at = NOW()"
        " WHERE id = %s",
        (status, datetime.now(timezone.utc), claim_id),
    )
    ev = store._evento(cx, claim_id, action, antes, detalhe, None, actor="operador")
    return {"id": claim_id, "evento": ev, "status": status,
            "statement": antes["statement"]}


def contestar(cx, claim_id: str, *, origem: dict, frase: str,
              extra: Optional[dict] = None) -> dict:
    """"Isto está errado": a afirmação sai de vigência como **contestada** — ela
    nunca foi verdade. Diferente de abandonar, que é desistir do que valia."""
    return _sair_de_vigencia(cx, claim_id, "contestada", "contested",
                             origem=origem, frase=frase, extra=extra)


def encerrar(cx, claim_id: str, *, acao: str, origem: dict, frase: str,
             extra: Optional[dict] = None) -> dict:
    """"Já entreguei" (`closed` → fechada) ou "não vou fazer" (`abandoned` →
    abandonada)."""
    if acao not in ACOES_ENCERRAR:
        raise PortaRecusou(f"encerramento {acao!r} não existe ({', '.join(ACOES_ENCERRAR)}).")
    return _sair_de_vigencia(cx, claim_id, ACOES_ENCERRAR[acao], acao,
                             origem=origem, frase=frase, extra=extra)


def reconfirmar(cx, claim_id: str, *, origem: dict, frase: str,
                extra: Optional[dict] = None) -> dict:
    """"Ainda vale": a linha não muda; o histórico ganha a reconfirmação."""
    detalhe = _detalhe(origem, frase, extra)
    antes = _vigente(cx, claim_id)
    ev = store._evento(cx, claim_id, "reconfirmed", None, detalhe, None,
                       actor="operador")
    return {"id": claim_id, "evento": ev, "status": "vigente",
            "statement": antes["statement"]}


def corrigir(cx, claim_id: str, *, novo_texto: str, origem: dict, frase: str,
             extra: Optional[dict] = None) -> dict:
    """"Não é X, é Y" / "isso é só pra dev": a afirmação é **substituída** por uma
    versão nova, registrada como do operador, no MESMO tópico e assunto da
    antiga. A antiga fica no histórico, apontando para a nova."""
    detalhe = _detalhe(origem, frase, extra)
    antes = _vigente(cx, claim_id)
    texto = (novo_texto or "").strip()
    _conferir(antes["subject"], texto, "fato")  # só o tamanho; o tipo é o da antiga
    if texto.lower() == (antes["statement"] or "").strip().lower():
        raise PortaRecusou("a correção é igual ao texto atual — nada a corrigir.")

    cur = cx.cursor()
    cur.execute(
        "SELECT topic_id, subject_slug FROM lucien_claims WHERE id = %s", (claim_id,),
    )
    base = cur.fetchone()
    confianca = "media" if origem["audio_transcribed"] else "alta"
    cur.execute(
        "INSERT INTO lucien_claims (topic_id, subject, subject_slug, statement,"
        " kind, status, confidence, valid_from, source_message_id, source_seq,"
        " created_by)"
        " VALUES (%s,%s,%s,%s,%s,'vigente',%s,%s,%s,%s,'operador') RETURNING id",
        (base["topic_id"], antes["subject"], base["subject_slug"], texto,
         antes["kind"], confianca, origem["created_at"], origem["id"],
         origem["seq"]),
    )
    novo = str(cur.fetchone()["id"])
    ev_criado = store._evento(
        cx, novo, "created", None,
        {**detalhe, "corrige": claim_id, "confianca": confianca}, None,
        actor="operador",
    )
    cur.execute(
        "UPDATE lucien_claims SET status = 'superada', valid_to = %s,"
        " superseded_by = %s, updated_at = NOW() WHERE id = %s",
        (datetime.now(timezone.utc), novo, claim_id),
    )
    ev = store._evento(cx, claim_id, "superseded", antes,
                       {**detalhe, "por": novo}, None, actor="operador")
    return {"id": claim_id, "novo": novo, "evento": ev, "evento_criado": ev_criado,
            "status": "superada", "statement": texto}


# ── F7.3: o documento como REFERENTE (#4134/#4136) ────────────────────────


def resolver_documento(cx, ref: str) -> dict:
    """Um documento do catálogo pelo número, por `raiz:caminho` ou pelo fim do
    caminho — desde que seja UM só. Recusa o resto (nunca adivinha)."""
    ref = (ref or "").strip()
    cur = cx.cursor()
    if ref.isdigit():
        cur.execute("SELECT id, root, rel_path, sha256 FROM doc_sources WHERE id = %s", (int(ref),))
    elif ":" in ref:
        root, rel = ref.split(":", 1)
        cur.execute("SELECT id, root, rel_path, sha256 FROM doc_sources"
                    " WHERE root = %s AND rel_path = %s", (root, rel))
    else:
        cur.execute("SELECT id, root, rel_path, sha256 FROM doc_sources WHERE rel_path LIKE %s"
                    " LIMIT 5", ("%" + ref,))
    rs = cur.fetchall()
    if len(rs) != 1:
        raise PortaRecusou(
            f"'{ref}' casa com {len(rs)} documento(s) — use o número (`kobe-docs listar`)"
            + ("" if not rs else ": " + ", ".join(f"{r['id']} {r['root']}:{r['rel_path']}"
                                                  for r in rs)))
    return rs[0]


def ligar_referente(cx, claim_id: str, doc_ref: str, *, trecho: Optional[str] = None,
                    created_by: str = "operador", run_id: Optional[str] = None) -> dict[str, Any]:
    """Registra que a afirmação é SOBRE o documento (o que estava na mesa quando o
    operador falou). A ORIGEM continua sendo a fala dele — isto não a substitui,
    e `lucien_claims` não muda. Não commita. Repetir não duplica."""
    cur = cx.cursor()
    cur.execute("SELECT to_regclass('lucien_claim_referents') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        raise PortaRecusou("a migration 017 não está aplicada neste banco")
    cur.execute("SELECT id FROM lucien_claims WHERE id = %s", (claim_id,))
    if not cur.fetchone():
        raise PortaRecusou(f"afirmação {claim_id} não existe")
    doc = resolver_documento(cx, doc_ref)
    cur.execute(
        "INSERT INTO lucien_claim_referents (claim_id, doc_id, doc_sha256, trecho, created_by,"
        " run_id) VALUES (%s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (claim_id, doc_id) DO NOTHING RETURNING id",
        (claim_id, doc["id"], doc["sha256"], (trecho or "").strip()[:1000] or None, created_by,
         run_id))
    novo = cur.fetchone()
    return {"doc_id": int(doc["id"]), "documento": f"{doc['root']}:{doc['rel_path']}",
            "novo": bool(novo)}
