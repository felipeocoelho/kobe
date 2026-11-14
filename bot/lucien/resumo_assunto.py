"""O resumo por assunto (Highlander v3, F7.3) — escrito pelo LUCIEN, conferido pelo código.

POR QUE EXISTE
--------------
Os arquivos antigos de `knowledge/kobe/` tinham um valor que o desenho da F7 não
cobria: a fotografia consolidada de uma conversa. E um defeito: ninguém dizia
quando ela envelhecia (`#4259`). O resumo daqui é essa fotografia, com duas
garantias que o arquivo nunca teve:

1. **cada frase cita o `#número`** da mensagem e traz um TRECHO LITERAL dela —
   e o código confere que o trecho está mesmo na mensagem citada. Frase que não
   confere SAI (e é contada). Se sai mais da metade, o resumo inteiro é recusado;
2. **ele sabe quando atrasou.** O carimbo "apurado até #N" é comparado, na hora
   da leitura, com as mensagens e as afirmações do assunto. Entrou mensagem
   depois de N, ou mudou uma afirmação, e ele aparece ATRASADO — e o LUCIEN
   refaz só aquele, quando a conversa assenta.

DOIS NÍVEIS (D1, aprovado em 03/11)
-----------------------------------
- **conversa** (subassunto): o modelo lê as mensagens marcadas, inteiras (as
  partes de outro assunto recolhidas), e as afirmações nascidas nelas;
- **tema**: o modelo lê os resumos JÁ CONFERIDOS das conversas dele e as
  afirmações do tema — nunca a conversa crua de novo. É barato e herda a
  conferência de baixo.
Tema sem conversa não ganha resumo: o dossiê dele já é a lista de afirmações.

SEM TETO DE TAMANHO (decisão do operador, 03/11)
------------------------------------------------
O código não limita o tamanho do resumo. O teto de 12 mil do "retoma o assunto"
é de EXIBIÇÃO (`dossie_assunto`), não de geração.

ONDE MORA (D2)
--------------
Na tabela `subject_summaries` (a fonte). A cópia buscável no catálogo de
documentos e o arquivo de leitura saem dela, numa direção só
(`resumo_copias.py`).

QUEM DECIDE O QUÊ
-----------------
O CÓDIGO escolhe quem resumir (a fila), monta o que o modelo vê, valida cada
frase e grava. O MODELO (o padrão do Kobe, pela assinatura — nunca um modelo
fixo) só escreve as frases. NENHUMA FUNÇÃO DAQUI DÁ COMMIT, exceto `rodar`, que
commita chamada a chamada.
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger("kobe.lucien.resumo_assunto")

# ── Chaves e números ─────────────────────────────────────────────────────

LOTE_CHARS = 80_000         # texto de conversa por chamada
LOTE_MAX = 8                # conversas por chamada
CONVERSA_MAX_CHARS = 350_000  # acima disso a conversa não cabe numa chamada: fica no relatório
TEMA_LOTE_CHARS = 60_000
TEMA_LOTE_MAX = 10
QUIETO_S = 6 * 3600         # conversa parada há isto = fim do episódio
MIN_NOVAS = 25              # ou isto de mensagens novas, mesmo sem parar
MAX_RECUSAS = 2             # recusas seguidas no mesmo ponto = sai da fila
TRECHO_MIN = 12             # caracteres (normalizados) do trecho literal

SECOES = (("essencia", "Em uma linha"), ("caminho", "Como chegou aqui"),
          ("ficou", "O que ficou"), ("aberto", "Em aberto"))
_SECAO_OK = {k for k, _ in SECOES}


def _env(nome: str) -> str:
    return (os.getenv(nome) or "").strip()


def _sim(nome: str) -> bool:
    return _env(nome).lower() in ("1", "true", "yes", "on", "sim")


def habilitado() -> bool:
    """`SUBJECT_SUMMARY_ENABLED` — desligada quando ausente."""
    return _sim("SUBJECT_SUMMARY_ENABLED")


def na_busca() -> bool:
    """`SUBJECT_SUMMARY_IN_SEARCH` — o resumo no `kobe-remember`. Desligada quando
    ausente; é a válvula da meta M4."""
    return _sim("SUBJECT_SUMMARY_IN_SEARCH")


def maximo_rodadas_hora() -> int:
    try:
        return max(1, int(_env("SUBJECT_SUMMARY_MAX_RUNS_HORA") or 4))
    except ValueError:
        return 4


_DISPONIVEL: dict[str, bool] = {}


def tem_tabela(cx) -> bool:
    chave = str(getattr(cx, "info", None) and cx.info.dsn)
    if chave not in _DISPONIVEL:
        cur = cx.cursor()
        cur.execute("SELECT to_regclass('subject_summaries') IS NOT NULL AS ok")
        _DISPONIVEL[chave] = bool(cur.fetchone()["ok"])
    return _DISPONIVEL[chave]


def ativo(cx) -> bool:
    if not habilitado():
        return False
    try:
        return tem_tabela(cx)
    except Exception:  # noqa: BLE001
        return False


# ── A situação de um assunto (o "atrasado" é conta, não coluna) ──────────

# A família de cada assunto ATIVO: ele e quem foi fundido nele (qualquer número
# de saltos). Para o tema, as conversas de dentro entram à parte.
_RAIZ = (
    "WITH RECURSIVE raiz(id, alvo) AS ("
    "  SELECT id, id FROM lucien_subjects WHERE status = 'ativo'"
    "  UNION SELECT s.id, r.alvo FROM lucien_subjects s JOIN raiz r ON s.merged_into = r.id)"
)

# Movimento de uma afirmação: nasceu, mudou de estado, foi editada.
_MOV = "GREATEST(c.created_at, c.updated_at, COALESCE(c.valid_to, c.created_at))"


def _situacao_conversas(cx, ids: Optional[list[str]] = None) -> list[dict]:
    """Por conversa ativa com mensagem: última mensagem, quando, o resumo vigente
    (se houver), quantas mensagens depois dele, e o último movimento de
    afirmação (as nascidas nas mensagens dela e as que apontam para ela)."""
    filtro = " AND s.id = ANY(%(ids)s::uuid[])" if ids else ""
    cur = cx.cursor()
    cur.execute(
        _RAIZ +
        ", msgs AS ("
        "  SELECT r.alvo, m.id AS mid, m.seq, m.created_at FROM raiz r"
        "    JOIN message_subjects ms ON ms.subject_id = r.id"
        "    JOIN messages m ON m.id = ms.message_id)"
        ", ult AS (SELECT alvo, MAX(seq) AS ult_seq, MAX(created_at) AS ult_at, COUNT(DISTINCT mid) AS n"
        "            FROM msgs GROUP BY alvo)"
        ", mov AS ("
        "  SELECT x.alvo, MAX(x.mov) AS mov FROM ("
        f"   SELECT g.alvo, {_MOV} AS mov FROM msgs g JOIN lucien_claims c ON c.source_message_id = g.mid"
        f"   UNION ALL SELECT r.alvo, {_MOV} FROM raiz r JOIN lucien_claims c ON c.subject_id = r.id"
        "  ) x GROUP BY x.alvo)"
        " SELECT s.id, s.title, s.slug, s.kind, s.parent_id, u.ult_seq, u.ult_at, u.n,"
        "        mv.mov AS claims_mov, v.id AS resumo_id, v.apurado_ate_seq, v.claims_ate,"
        "        v.created_at AS resumo_em,"
        "        (SELECT COUNT(DISTINCT g.mid) FROM msgs g WHERE g.alvo = s.id"
        "           AND g.seq > COALESCE(v.apurado_ate_seq, -1)) AS novas,"
        "        (SELECT COUNT(*) FROM subject_summaries rr WHERE rr.subject_id = s.id"
        "           AND rr.status = 'recusado' AND rr.apurado_ate_seq >= u.ult_seq"
        "           AND rr.created_at > COALESCE(v.created_at, '-infinity')) AS recusas"
        "   FROM lucien_subjects s JOIN ult u ON u.alvo = s.id"
        "   LEFT JOIN mov mv ON mv.alvo = s.id"
        "   LEFT JOIN subject_summaries v ON v.subject_id = s.id AND v.status = 'vigente'"
        "  WHERE s.status = 'ativo' AND s.kind = 'conversa'" + filtro +
        "  ORDER BY s.last_touched_at, s.id", {"ids": ids})
    return cur.fetchall()


def _conversa_devida(r: dict, *, agora, quieto_s: int, min_novas: int) -> bool:
    if (r["recusas"] or 0) >= MAX_RECUSAS:
        return False
    if r["resumo_id"] is None:
        return True
    novas = int(r["novas"] or 0)
    mudou = r["claims_mov"] is not None and (r["claims_ate"] is None
                                             or r["claims_mov"] > r["claims_ate"])
    if not novas and not mudou:
        return False
    if novas >= min_novas:
        return True
    quieto = r["ult_at"] is None or (agora - r["ult_at"]).total_seconds() >= quieto_s
    return quieto


def _situacao_temas(cx, ids: Optional[list[str]] = None) -> list[dict]:
    """Por tema ativo com ao menos uma conversa resumida: o resumo vigente do
    tema, o mais novo das conversas, o último movimento de afirmação da família
    e as recusas no ponto atual."""
    filtro = " AND t.id = ANY(%(ids)s::uuid[])" if ids else ""
    cur = cx.cursor()
    cur.execute(
        _RAIZ +
        ", fam AS ("
        "  SELECT t.id AS tema, r.id FROM lucien_subjects t JOIN raiz r ON r.alvo = t.id"
        "   WHERE t.kind = 'tema'"
        "  UNION SELECT t.id, r.id FROM lucien_subjects t"
        "    JOIN lucien_subjects c ON c.parent_id = t.id AND c.status = 'ativo'"
        "    JOIN raiz r ON r.alvo = c.id WHERE t.kind = 'tema')"
        ", filhos AS ("
        "  SELECT c.parent_id AS tema, MAX(v.created_at) AS filho_em, COUNT(*) AS n_res,"
        "         MAX(v.apurado_ate_seq) AS filho_seq"
        "    FROM lucien_subjects c JOIN subject_summaries v"
        "      ON v.subject_id = c.id AND v.status = 'vigente'"
        "   WHERE c.status = 'ativo' AND c.parent_id IS NOT NULL GROUP BY c.parent_id)"
        ", mov AS ("
        f"  SELECT f.tema, MAX({_MOV}) AS mov FROM fam f JOIN lucien_claims c ON c.subject_id = f.id"
        "   GROUP BY f.tema)"
        " SELECT t.id, t.title, t.slug, t.kind, fl.filho_em, fl.n_res, fl.filho_seq,"
        "        mv.mov AS claims_mov, v.id AS resumo_id, v.apurado_ate_seq, v.claims_ate,"
        "        v.created_at AS resumo_em,"
        "        (SELECT COUNT(*) FROM subject_summaries rr WHERE rr.subject_id = t.id"
        "           AND rr.status = 'recusado' AND rr.created_at > GREATEST("
        "               COALESCE(v.created_at, '-infinity'), fl.filho_em)) AS recusas"
        "   FROM lucien_subjects t JOIN filhos fl ON fl.tema = t.id"
        "   LEFT JOIN mov mv ON mv.tema = t.id"
        "   LEFT JOIN subject_summaries v ON v.subject_id = t.id AND v.status = 'vigente'"
        "  WHERE t.status = 'ativo' AND t.kind = 'tema'" + filtro +
        "  ORDER BY t.last_touched_at, t.id", {"ids": ids})
    return cur.fetchall()


def _tema_devido(r: dict) -> bool:
    if (r["recusas"] or 0) >= MAX_RECUSAS:
        return False
    if r["resumo_id"] is None:
        return True
    if r["filho_em"] and r["filho_em"] > r["resumo_em"]:
        return True
    return r["claims_mov"] is not None and (r["claims_ate"] is None
                                            or r["claims_mov"] > r["claims_ate"])


def pendentes(cx, *, quieto_s: int = QUIETO_S, min_novas: int = MIN_NOVAS) -> dict[str, list[dict]]:
    """`{"conversas": [...], "temas": [...]}` — quem está devido. Tema só entra
    quando nenhuma conversa dele está na fila: ele é feito dos resumos delas."""
    from datetime import datetime, timezone

    agora = datetime.now(timezone.utc)
    conv = [r for r in _situacao_conversas(cx)
            if _conversa_devida(r, agora=agora, quieto_s=quieto_s, min_novas=min_novas)]
    pais_na_fila = {str(r["parent_id"]) for r in conv if r["parent_id"]}
    temas = [r for r in _situacao_temas(cx)
             if str(r["id"]) not in pais_na_fila and _tema_devido(r)]
    return {"conversas": conv, "temas": temas}


def cota_disponivel(cx) -> bool:
    cur = cx.cursor()
    cur.execute("SELECT COUNT(*) AS n FROM lucien_runs WHERE mode = 'resumos'"
                "   AND started_at > NOW() - INTERVAL '1 hour'")
    return int(cur.fetchone()["n"]) < maximo_rodadas_hora()


def devido(cx) -> bool:
    if not (ativo(cx) and cota_disponivel(cx)):
        return False
    p = pendentes(cx)
    return bool(p["conversas"] or p["temas"])


def situacao(cx, sid: str) -> Optional[dict]:
    """Para o dossiê e o rótulo: o resumo vigente do assunto e se está atrasado.
    `None` quando não há resumo vigente."""
    if not tem_tabela(cx):
        return None
    cur = cx.cursor()
    cur.execute("SELECT s.kind FROM lucien_subjects s WHERE s.id = %s", (sid,))
    k = cur.fetchone()
    if not k:
        return None
    linhas = (_situacao_conversas(cx, [sid]) if k["kind"] == "conversa"
              else _situacao_temas(cx, [sid]))
    cur.execute("SELECT * FROM subject_summaries WHERE subject_id = %s AND status = 'vigente'",
                (sid,))
    v = cur.fetchone()
    if not v:
        return None
    out = dict(v)
    r = linhas[0] if linhas else {}
    if k["kind"] == "conversa":
        out["novas"] = int(r.get("novas") or 0)
    else:
        # Num tema, "mensagens depois" é das conversas de dentro: conta direto.
        cur.execute(
            "SELECT COUNT(DISTINCT m.id) AS n FROM lucien_subjects c"
            "  JOIN message_subjects ms ON ms.subject_id = c.id"
            "  JOIN messages m ON m.id = ms.message_id"
            " WHERE c.parent_id = %s AND m.seq > %s", (sid, v["apurado_ate_seq"]))
        out["novas"] = int(cur.fetchone()["n"])
    mov = r.get("claims_mov")
    out["afirmacoes_mudaram"] = bool(mov and (v["claims_ate"] is None or mov > v["claims_ate"]))
    out["atrasado"] = bool(out["novas"] or out["afirmacoes_mudaram"])
    out["kind"] = k["kind"]
    return out


# ── O que o modelo vê ─────────────────────────────────────────────────────

_ESTADO = {"vigente": "VALE HOJE", "superada": "SUPERADA", "fechada": "FECHADA",
           "abandonada": "ABANDONADA", "contestada": "CONTESTADA"}
_TIPO = {"decision": "decisão", "preference": "preferência", "open": "em aberto",
         "fact": "fato"}


def _data(d) -> str:
    from bot.lucien.dossie_assunto import _data as fmt

    return fmt(d, "%d/%m/%Y")


def _linha_afirmacao(c: dict, *, com_sustentacao: bool) -> str:
    est = _ESTADO.get(c["status"], str(c["status"]).upper())
    if c["status"] != "vigente" and c.get("valid_to"):
        est += f" em {_data(c['valid_to'])}"
    linha = f"- [{est}] {_TIPO.get(c['kind'], c['kind'])}: {c['statement']}  ←#{c['source_seq']}"
    if c.get("substituta"):
        linha += f"\n    → substituída por: {c['substituta']}"
    if com_sustentacao and c.get("support_quote"):
        linha += f"\n    trecho de #{c['source_seq']}: \"{c['support_quote']}\""
    return linha


def _afirmacoes(cx, *, mensagens: Optional[list[str]] = None,
                assuntos_: Optional[list[str]] = None) -> list[dict]:
    """Afirmações nascidas nas mensagens dadas e/ou apontadas para os assuntos
    dados, com o estado de hoje e o que entrou no lugar."""
    cur = cx.cursor()
    cur.execute(
        "SELECT DISTINCT ON (c.id) c.id, c.kind, c.status, c.statement, c.source_seq, c.valid_from,"
        "       c.valid_to, c.support_quote, n.statement AS substituta, " + _MOV + " AS mov"
        "  FROM lucien_claims c LEFT JOIN lucien_claims n ON n.id = c.superseded_by"
        " WHERE c.source_message_id = ANY(%s::uuid[]) OR c.subject_id = ANY(%s::uuid[])"
        " ORDER BY c.id",
        (mensagens or [], assuntos_ or []))
    return sorted(cur.fetchall(), key=lambda c: (c["source_seq"] or 0, str(c["id"])))


@dataclass
class Pedido:
    """Um assunto dentro de uma chamada: o apelido, o que foi mostrado e o que é
    permitido citar."""
    apelido: str
    sid: str
    kind: str
    titulo: str
    bloco: str
    permitidos: set[int]
    apurado_ate_seq: int
    claims_ate: object
    entrada_chars: int = 0


def pedido_conversa(cx, r: dict, apelido: str) -> Optional[Pedido]:
    from bot.lucien import conversa_assunto as ca

    sid = str(r["id"])
    msgs = ca.mensagens(cx, sid)
    if not msgs:
        return None
    nomes = ca.titulos(cx, {s for m in msgs for s in m.partes} | {sid})
    pai = ""
    if r.get("parent_id"):
        pai = f' (dentro do tema "{ca.titulos(cx, [str(r["parent_id"])]).get(str(r["parent_id"]), "?")}")'
    corpo = "\n\n".join("\n".join(ca.renderizar(m, sid, nomes, recolher=True)) for m in msgs)
    cur = cx.cursor()
    cur.execute("SELECT DISTINCT m.id FROM messages m WHERE m.seq = ANY(%s)",
                ([m.seq for m in msgs],))
    mids = [str(x["id"]) for x in cur.fetchall()]
    afs = _afirmacoes(cx, mensagens=mids, assuntos_=[sid])
    linhas_af = [_linha_afirmacao(c, com_sustentacao=False) for c in afs]
    bloco = "\n".join([
        f"=== [{apelido}] Conversa \"{r['title']}\"{pai} — {len(msgs)} mensagem(ns),"
        f" de #{msgs[0].seq} a #{msgs[-1].seq}", "",
        corpo, "",
        f"--- Afirmações registradas a partir destas mensagens (estado de hoje) ---",
        *(linhas_af or ["(nenhuma)"]),
    ])
    movs = [c["mov"] for c in afs if c["mov"] is not None]
    return Pedido(apelido=apelido, sid=sid, kind="conversa", titulo=r["title"], bloco=bloco,
                  permitidos={m.seq for m in msgs} | {int(c["source_seq"]) for c in afs
                                                       if c["source_seq"] is not None},
                  apurado_ate_seq=msgs[-1].seq,
                  claims_ate=max(movs) if movs else None, entrada_chars=len(bloco))


def pedido_tema(cx, r: dict, apelido: str) -> Optional[Pedido]:
    from bot.lucien import conversa_assunto as ca

    sid = str(r["id"])
    cur = cx.cursor()
    cur.execute(
        "SELECT c.id, c.title, v.body, v.apurado_ate_seq FROM lucien_subjects c"
        "  JOIN subject_summaries v ON v.subject_id = c.id AND v.status = 'vigente'"
        " WHERE c.parent_id = %s AND c.status = 'ativo' ORDER BY c.opened_at, c.id", (sid,))
    filhos = cur.fetchall()
    if not filhos:
        return None
    permitidos: set[int] = set()
    partes = [f"=== [{apelido}] Tema \"{r['title']}\" — {len(filhos)} conversa(s) resumida(s)", ""]
    for f in filhos:
        partes.append(f"--- Resumo da conversa \"{f['title']}\" (apurado até #{f['apurado_ate_seq']}) ---")
        for fr in (f["body"] or {}).get("frases", []):
            permitidos |= set(int(x) for x in fr.get("origens", []))
            orig = ", ".join(f"#{x}" for x in fr.get("origens", []))
            partes.append(f"- {fr['texto']}  ←{orig}\n    trecho: \"{fr.get('trecho', '')}\"")
        partes.append("")
    afs = _afirmacoes(cx, assuntos_=ca.familia(cx, sid))
    permitidos |= {int(c["source_seq"]) for c in afs if c["source_seq"] is not None}
    permitidos |= {m.seq for m in ca.mensagens(cx, sid)}
    partes += ["--- Afirmações do tema e das conversas dele (estado de hoje) ---",
               *([_linha_afirmacao(c, com_sustentacao=True) for c in afs] or ["(nenhuma)"])]
    bloco = "\n".join(partes)
    movs = [c["mov"] for c in afs if c["mov"] is not None]
    return Pedido(apelido=apelido, sid=sid, kind="tema", titulo=r["title"], bloco=bloco,
                  permitidos=permitidos,
                  apurado_ate_seq=max(int(f["apurado_ate_seq"]) for f in filhos),
                  claims_ate=max(movs) if movs else None, entrada_chars=len(bloco))


SYSTEM = (
    "Você é LUCIEN, o arquivista da memória do Kobe. Você escreve resumos de "
    "assuntos a partir das conversas de um operador com o agente dele. Você NÃO "
    "conversa, NÃO usa ferramentas e NÃO escreve nada além do JSON pedido. Cada "
    "frase sua cita a mensagem de onde veio e copia, letra por letra, um trecho "
    "dela — frase sem isso é descartada por um verificador automático."
)

INSTRUCAO = """\
Escreva um RESUMO para cada assunto abaixo — a fotografia consolidada do que foi
conversado, para quem vai retomar o assunto daqui a semanas.

TOM E DENSIDADE (o modelo que o operador aprovou): direto, factual, em português
do Brasil, sem floreio. Diga o problema, o que foi decidido, por quê, o que ficou
de fora e o que está pendente. Nomes de arquivo, comandos, números e datas
importam — preserve. Escreva quantas frases o assunto pedir: não há limite de
tamanho, mas não repita nem encha.

QUATRO SEÇÕES (use as chaves exatas):
- "essencia": 1 a 3 frases — do que se trata e em que pé está;
- "caminho": como a conversa chegou onde está (as viradas, as alternativas
  descartadas, as decisões no tempo);
- "ficou": o que vale hoje — decisões, preferências, combinados;
- "aberto": o que está pendente ou sem resposta. Pode ficar vazio.

REGRAS DURAS — o verificador descarta a frase que quebrar qualquer uma:
1. Cada frase traz "origens": os números das mensagens (#) que a sustentam,
   só números que aparecem no bloco DAQUELE assunto.
2. Cada frase traz "trecho": um pedaço COPIADO LETRA POR LETRA de uma das
   mensagens citadas (ou do trecho mostrado dela), com pelo menos 4 palavras.
   Não corrija, não resuma, não traduza o trecho.
3. "tu" nas mensagens é o OPERADOR; "agente" é o assistente. Distinga o que o
   operador decidiu do que o agente apenas propôs: proposta que o operador não
   aceitou com palavras NÃO é decisão.
4. ATUALIDADE: uma afirmação marcada SUPERADA, FECHADA, ABANDONADA ou
   CONTESTADA não vale mais. Nunca a escreva como valendo hoje — diga que mudou
   e, se houver, o que entrou no lugar.
5. Não invente nada que não esteja no bloco do assunto.
6. TODO DETALHE da frase — nome, número, rótulo, data, qualificador ("segunda
   versão", "em loop", "o resumo") — tem que estar nas mensagens que ela cita em
   "origens". Se o detalhe veio de outra mensagem, cite-a também; se você não
   sabe de qual veio, tire o detalhe. Não complete com inferência.
7. AUSÊNCIA ("não respondeu", "não houve decisão", "ficou sem X") só com
   alcance: "até #N, sem resposta do operador" — N é a última mensagem deste
   bloco que tratou daquilo, e ela vai em "origens". Sem alcance, não escreva.

Responda só JSON:
{{"resumos": {{"<apelido>": {{"frases": [
   {{"secao": "essencia|caminho|ficou|aberto", "texto": "...",
     "origens": [1234], "trecho": "..."}}, ...]}}, ...}}}}
Apelidos deste pedido: {apelidos}.
"""


def montar_prompt(pedidos: list[Pedido]) -> str:
    return "\n".join([
        INSTRUCAO.format(apelidos=", ".join(p.apelido for p in pedidos)), "",
        "─" * 60, "ASSUNTOS", "─" * 60, "",
        "\n\n".join(p.bloco for p in pedidos),
    ])


def _e_resposta(d: dict) -> bool:
    return "resumos" in d


# ── A validação (o código, não o modelo) ──────────────────────────────────

_ASPAS = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "«": '"', "»": '"',
                        "–": "-", "—": "-", " ": " "})


def normalizar(t: str) -> str:
    """Para comparar trecho com mensagem: sem acento de diferença de forma
    (NFC), aspas e travessões unificados, sem marcação de markdown, caixa baixa,
    espaços colapsados. Não tira acento: o trecho tem que ser o mesmo texto."""
    t = unicodedata.normalize("NFC", t or "").translate(_ASPAS)
    t = re.sub(r"[*_`#>|]", "", t)
    return " ".join(t.casefold().split())


_RE_RETICENCIA = re.compile(r"\s*(?:\.\.\.|…|\[\.\.\.\]|\(\.\.\.\))\s*")


def trecho_confere(trecho: str, conteudo: str) -> bool:
    """O trecho está na mensagem? Reticências separam pedaços, e todos têm que
    estar lá, na mesma mensagem."""
    pedacos = [normalizar(p) for p in _RE_RETICENCIA.split(trecho or "")]
    pedacos = [p.strip(" \"'.,;:") for p in pedacos if p.strip(" \"'.,;:")]
    if not pedacos or sum(len(p) for p in pedacos) < TRECHO_MIN:
        return False
    if any(len(p) < 4 for p in pedacos):
        return False
    alvo = normalizar(conteudo)
    return all(p in alvo for p in pedacos)


@dataclass
class Validado:
    aceitas: list[dict] = field(default_factory=list)
    recusadas: list[dict] = field(default_factory=list)

    @property
    def recusar_tudo(self) -> bool:
        return not self.aceitas or len(self.recusadas) > len(self.aceitas)


def _conteudos(cx, seqs: set[int]) -> dict[int, str]:
    if not seqs:
        return {}
    cur = cx.cursor()
    cur.execute("SELECT seq, content FROM messages WHERE seq = ANY(%s)", (sorted(seqs),))
    return {int(r["seq"]): r["content"] or "" for r in cur.fetchall()}


def validar(cx, frases: object, permitidos: set[int]) -> Validado:
    """Cada frase: seção conhecida, texto, origens só entre as permitidas, e o
    trecho literal achado numa das mensagens citadas. O resto sai com o motivo."""
    v = Validado()
    if not isinstance(frases, list):
        return v
    citadas: set[int] = set()
    for f in frases:
        if isinstance(f, dict):
            for o in f.get("origens") or []:
                try:
                    citadas.add(int(str(o).lstrip("#")))
                except ValueError:
                    pass
    conteudo = _conteudos(cx, citadas & permitidos)
    for f in frases:
        if not isinstance(f, dict):
            v.recusadas.append({"frase": f, "motivo": "formato"})
            continue
        texto = " ".join(str(f.get("texto") or "").split())
        secao = str(f.get("secao") or "").strip().lower()
        try:
            origens = sorted({int(str(o).lstrip("#")) for o in (f.get("origens") or [])})
        except ValueError:
            origens = []
        trecho = str(f.get("trecho") or "").strip()
        motivo = None
        if not texto:
            motivo = "sem texto"
        elif secao not in _SECAO_OK:
            motivo = f"seção desconhecida: {secao!r}"
        elif not origens:
            motivo = "sem #número"
        elif any(o not in permitidos for o in origens):
            motivo = "cita mensagem fora do assunto: " + ", ".join(
                f"#{o}" for o in origens if o not in permitidos)
        elif not any(trecho_confere(trecho, conteudo.get(o, "")) for o in origens):
            motivo = "trecho não está na mensagem citada"
        item = {"secao": secao, "texto": texto, "origens": origens, "trecho": trecho}
        if motivo:
            item["motivo"] = motivo
            v.recusadas.append(item)
        else:
            v.aceitas.append(item)
    return v


# ── O texto (renderizado das frases aceitas) ──────────────────────────────


def renderizar(titulo: str, kind: str, frases: list[dict], *, apurado_ate_seq: int,
               pai: Optional[str] = None) -> str:
    onde = f'conversa dentro do tema "{pai}"' if pai else ("tema" if kind == "tema" else "conversa")
    linhas = [f"# Resumo — {titulo}", "",
              f"_{onde} · apurado até #{apurado_ate_seq} · escrito pelo LUCIEN; cada frase "
              "cita a mensagem de origem — confira com `kobe-remember --ver <número>`._"]
    for chave, nome in SECOES:
        fs = [f for f in frases if f["secao"] == chave]
        if not fs:
            continue
        linhas += ["", f"## {nome}", ""]
        for f in fs:
            orig = ", ".join(f"#{o}" for o in f["origens"])
            linhas.append(f"- {f['texto']} ← {orig}")
    return "\n".join(linhas)


# ── A gravação ────────────────────────────────────────────────────────────


def _titulo_e_pai(cx, sid: str) -> tuple[str, Optional[str], str]:
    cur = cx.cursor()
    cur.execute("SELECT s.title, s.kind, p.title AS pai FROM lucien_subjects s"
                " LEFT JOIN lucien_subjects p ON p.id = s.parent_id WHERE s.id = %s", (sid,))
    r = cur.fetchone()
    return r["title"], r["pai"], r["kind"]


def gravar(cx, sid: str, v: Validado, *, apurado_ate_seq: int, claims_ate, run_id: str,
           model: Optional[str], entrada_chars: Optional[int] = None) -> Optional[str]:
    """Grava a versão nova — vigente, se passou; recusada, se não. A vigente
    anterior vira `substituido`. A cópia no catálogo vai na MESMA transação.
    Devolve o id da linha vigente, ou None quando recusou."""
    from bot.lucien import resumo_copias

    titulo, pai, kind = _titulo_e_pai(cx, sid)
    cur = cx.cursor()
    cur.execute("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM subject_summaries"
                " WHERE subject_id = %s", (sid,))
    versao = int(cur.fetchone()["v"])
    recusas = json.dumps(v.recusadas, ensure_ascii=False) if v.recusadas else None
    if v.recusar_tudo:
        cur.execute(
            "INSERT INTO subject_summaries (subject_id, version, status, apurado_ate_seq,"
            " claims_ate, body, texto, frases_aceitas, frases_recusadas, recusas,"
            " entrada_chars, model, run_id)"
            " VALUES (%s,%s,'recusado',%s,%s,%s,'',%s,%s,%s,%s,%s,%s)",
            (sid, versao, apurado_ate_seq, claims_ate,
             json.dumps({"frases": v.aceitas}, ensure_ascii=False), len(v.aceitas),
             len(v.recusadas), recusas, entrada_chars, model, run_id))
        return None
    texto = renderizar(titulo, kind, v.aceitas, apurado_ate_seq=apurado_ate_seq, pai=pai)
    cur.execute("UPDATE subject_summaries SET status = 'substituido', replaced_at = NOW(),"
                " replaced_run_id = %s WHERE subject_id = %s AND status = 'vigente'",
                (run_id, sid))
    cur.execute(
        "INSERT INTO subject_summaries (subject_id, version, status, apurado_ate_seq,"
        " claims_ate, body, texto, frases_aceitas, frases_recusadas, recusas,"
        " entrada_chars, model, run_id)"
        " VALUES (%s,%s,'vigente',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (sid, versao, apurado_ate_seq, claims_ate,
         json.dumps({"frases": v.aceitas}, ensure_ascii=False), texto, len(v.aceitas),
         len(v.recusadas), recusas, entrada_chars, model, run_id))
    novo = str(cur.fetchone()["id"])
    resumo_copias.catalogar(cx, sid)
    return novo


# ── A rodada ──────────────────────────────────────────────────────────────

Pensador = Callable[[str, str], str]


@dataclass
class Relatorio:
    run_id: str = ""
    chamadas: int = 0
    escritos: int = 0
    recusados: int = 0
    frases_aceitas: int = 0
    frases_recusadas: int = 0
    sem_resposta: int = 0          # assunto pedido que o modelo não devolveu
    grandes_demais: list[str] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    erro: Optional[str] = None
    limite: bool = False           # parou no teto de uso da assinatura (retomável)
    falhas: list[str] = field(default_factory=list)   # modo `seguir`: o que foi pulado
    por_assunto: dict[str, dict] = field(default_factory=dict)

    def resumo(self) -> str:
        return (f"rodada {self.run_id} · {self.chamadas} chamada(s) · {self.escritos} resumo(s), "
                f"{self.recusados} recusado(s) · frases {self.frases_aceitas} aceitas / "
                f"{self.frases_recusadas} descartadas"
                + (f" · {self.sem_resposta} sem resposta" if self.sem_resposta else "")
                + (f" · {len(self.grandes_demais)} grande(s) demais" if self.grandes_demais else "")
                + (f" · {len(self.falhas)} falha(s) pulada(s)" if self.falhas else "")
                + (" · PAROU NO TETO DE USO" if self.limite else "")
                + (f" · ERRO: {self.erro}" if self.erro else ""))


import re as _re

_RE_LIMITE = _re.compile(r"usage limit|rate.?limit|limit reached|\b429\b|too many requests|"
                         r"overloaded|quota|hit your limit|5-hour limit", _re.I)


def e_limite(texto: str) -> bool:
    """O erro é o TETO DE USO da assinatura (ou sobrecarga do serviço)? Isso não é
    falha do item: é a janela que fechou — a carga espera e retoma."""
    return bool(_RE_LIMITE.search(texto or ""))


def _pensador_padrao(kobe_home: str) -> Pensador:
    from bot.lucien import brain

    def pensar(prompt: str, system: str) -> str:
        return brain.chamar(prompt, kobe_home=kobe_home, reconstrucao=False,
                            system=system, timeout=900)
    return pensar


def _uso(bruto: str) -> tuple[int, int]:
    try:
        env = json.loads(bruto)
        u = env.get("usage") or {}
        ent = int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) \
            + int(u.get("cache_creation_input_tokens") or 0)
        return ent, int(u.get("output_tokens") or 0)
    except Exception:  # noqa: BLE001
        return 0, 0


def _lotes_conversa(cx, linhas: list[dict], rel: Relatorio) -> list[list[Pedido]]:
    lotes: list[list[Pedido]] = []
    atual: list[Pedido] = []
    tam = 0
    for i, r in enumerate(linhas, start=1):
        p = pedido_conversa(cx, r, f"C{i}")
        if p is None:
            continue
        if p.entrada_chars > CONVERSA_MAX_CHARS:
            rel.grandes_demais.append(p.titulo)
            continue
        if atual and (tam + p.entrada_chars > LOTE_CHARS or len(atual) >= LOTE_MAX):
            lotes.append(atual)
            atual, tam = [], 0
        atual.append(p)
        tam += p.entrada_chars
    if atual:
        lotes.append(atual)
    return lotes


def _lotes_tema(cx, linhas: list[dict]) -> list[list[Pedido]]:
    lotes: list[list[Pedido]] = []
    atual: list[Pedido] = []
    tam = 0
    for i, r in enumerate(linhas, start=1):
        p = pedido_tema(cx, r, f"T{i}")
        if p is None:
            continue
        if atual and (tam + p.entrada_chars > TEMA_LOTE_CHARS or len(atual) >= TEMA_LOTE_MAX):
            lotes.append(atual)
            atual, tam = [], 0
        atual.append(p)
        tam += p.entrada_chars
    if atual:
        lotes.append(atual)
    return lotes


def _chamar(cx, pedidos: list[Pedido], pensar: Pensador, rel: Relatorio, model: str) -> None:
    from bot.lucien import brain

    bruto = pensar(montar_prompt(pedidos), SYSTEM)
    rel.chamadas += 1
    ti, to = _uso(bruto)
    rel.tokens_in += ti
    rel.tokens_out += to
    resposta = brain.extrair_json(bruto, reconhece=_e_resposta)
    if not isinstance(resposta, dict) or not isinstance(resposta.get("resumos"), dict):
        raise brain.CerebroIndisponivel("a resposta não traz o objeto \"resumos\"")
    res = {str(k).strip().upper(): val for k, val in resposta["resumos"].items()}
    for p in pedidos:
        item = res.get(p.apelido)
        if not isinstance(item, dict):
            rel.sem_resposta += 1
            continue
        v = validar(cx, item.get("frases"), p.permitidos)
        novo = gravar(cx, p.sid, v, apurado_ate_seq=p.apurado_ate_seq, claims_ate=p.claims_ate,
                      run_id=rel.run_id, model=model, entrada_chars=p.entrada_chars)
        rel.frases_aceitas += len(v.aceitas)
        rel.frases_recusadas += len(v.recusadas)
        if novo:
            rel.escritos += 1
        else:
            rel.recusados += 1
        rel.por_assunto[p.sid] = {"titulo": p.titulo, "kind": p.kind, "ok": bool(novo),
                                  "aceitas": len(v.aceitas), "recusadas": len(v.recusadas)}


def rodar(cx, *, kobe_home: str, limite_chamadas: Optional[int] = None,
          pensador: Optional[Pensador] = None, quieto_s: int = QUIETO_S,
          min_novas: int = MIN_NOVAS, run_id: Optional[str] = None,
          ritmo_por_hora: Optional[int] = None, seguir: bool = False,
          log: Callable[[str], None] = print) -> Relatorio:
    """Conversas primeiro, temas depois (o tema é feito dos resumos delas).
    Commita chamada a chamada; para na primeira falha — o que falhou continua na
    fila, nada dele foi gravado. `run_id` dado = RETOMAR uma rodada (a carga).
    `ritmo_por_hora` espaça as chamadas. `seguir` (a carga sem supervisão,
    decisão do operador de 03/11 22:05): erro que NÃO é teto de uso não para a
    rodada — o pacote é tentado de novo assunto a assunto, e o que falhar de novo
    é pulado e listado em `falhas` (continua na fila). Teto de uso SEMPRE para
    (`limite=True`): quem chama espera a janela e retoma com o mesmo `run_id`."""
    import time

    from bot.lucien import store

    pensar = pensador or _pensador_padrao(kobe_home)
    model = "(padrão)"
    rel = Relatorio()
    if run_id:
        rel.run_id = run_id
    else:
        rel.run_id = store.abrir_rodada(cx, mode="resumos", topic_id=None, lote=None, model=model)
    cx.commit()
    inicio_ultima = None
    try:
        feitas = 0
        for fase in ("conversas", "temas"):
            fila = pendentes(cx, quieto_s=quieto_s, min_novas=min_novas)[fase]
            lotes = (_lotes_conversa(cx, fila, rel) if fase == "conversas"
                     else _lotes_tema(cx, fila))
            log(f"resumo {rel.run_id}: {len(fila)} {fase} na fila, {len(lotes)} chamada(s)")
            for i, pedidos in enumerate(lotes, start=1):
                if limite_chamadas is not None and feitas >= limite_chamadas:
                    break
                if ritmo_por_hora and inicio_ultima is not None:
                    # Espaça pelo INÍCIO da chamada anterior: a duração da
                    # chamada conta dentro do intervalo (20/h = uma a cada 3 min).
                    time.sleep(max(0.0, 3600.0 / ritmo_por_hora - (time.monotonic() - inicio_ultima)))
                inicio_ultima = time.monotonic()
                try:
                    _chamar(cx, pedidos, pensar, rel, model)
                    cx.commit()
                except Exception as exc:  # noqa: BLE001 — para, diz onde; a fila continua
                    cx.rollback()
                    msg = f"{fase} {i}/{len(lotes)}: {type(exc).__name__}: {exc}"
                    if e_limite(str(exc)) or not seguir:
                        rel.erro, rel.limite = msg, e_limite(str(exc))
                        break
                    log(f"  falhou ({msg[:200]}) — tentando assunto a assunto")
                    for p in pedidos:
                        try:
                            _chamar(cx, [p], pensar, rel, model)
                            cx.commit()
                        except Exception as exc2:  # noqa: BLE001
                            cx.rollback()
                            if e_limite(str(exc2)):
                                rel.erro, rel.limite = f"{fase}: {exc2}", True
                                break
                            rel.falhas.append(f"{p.kind} \"{p.titulo}\": {type(exc2).__name__}: "
                                              f"{str(exc2)[:200]}")
                    if rel.limite:
                        break
                feitas += 1
                log(f"  {fase} {i}/{len(lotes)}: {len(pedidos)} assunto(s) · "
                    f"{sum(1 for p in pedidos if rel.por_assunto.get(p.sid, {}).get('ok'))} ok")
            if rel.erro or (limite_chamadas is not None and feitas >= limite_chamadas):
                break
    except Exception as exc:  # noqa: BLE001
        cx.rollback()
        rel.erro = rel.erro or f"{type(exc).__name__}: {exc}"
        rel.limite = rel.limite or e_limite(str(exc))
    finally:
        cx.cursor().execute(
            "UPDATE lucien_runs SET finished_at = NOW(), ok = %s, error = %s,"
            " summaries_written = summaries_written + %s, summaries_refused = summaries_refused + %s,"
            " sentences_accepted = sentences_accepted + %s,"
            " sentences_rejected = sentences_rejected + %s,"
            " tokens_in = COALESCE(tokens_in, 0) + %s, tokens_out = COALESCE(tokens_out, 0) + %s"
            " WHERE id = %s",
            (rel.erro is None, rel.erro, rel.escritos, rel.recusados, rel.frases_aceitas,
             rel.frases_recusadas, rel.tokens_in, rel.tokens_out, rel.run_id))
        cx.commit()
    return rel


def desfazer(cx, run_id: str) -> dict:
    """Desfaz uma rodada: tira as versões que ela escreveu (vigentes e recusadas)
    e devolve a vigência à versão que ela substituiu — se nenhuma outra rodada
    pôs uma vigente depois. Refaz a cópia no catálogo. Não commita; o arquivo de
    leitura é regravado por quem chama (`resumo_copias.sincronizar_arquivos`)."""
    from bot.lucien import resumo_copias

    cur = cx.cursor()
    cur.execute("SELECT mode FROM lucien_runs WHERE id = %s", (run_id,))
    r = cur.fetchone()
    if not r or r["mode"] != "resumos":
        raise ValueError(f"{run_id} não é uma rodada de resumos")
    cur.execute("SELECT DISTINCT subject_id FROM subject_summaries"
                " WHERE run_id = %s OR replaced_run_id = %s", (run_id, run_id))
    afetados = [str(x["subject_id"]) for x in cur.fetchall()]
    cur.execute("DELETE FROM subject_summaries WHERE run_id = %s", (run_id,))
    tirados = cur.rowcount or 0
    cur.execute(
        "UPDATE subject_summaries s SET status = 'vigente', replaced_at = NULL,"
        " replaced_run_id = NULL WHERE s.replaced_run_id = %s"
        "   AND NOT EXISTS (SELECT 1 FROM subject_summaries o WHERE o.subject_id = s.subject_id"
        "                    AND o.status = 'vigente')", (run_id,))
    devolvidos = cur.rowcount or 0
    for sid in afetados:
        resumo_copias.catalogar(cx, sid)
    return {"tirados": tirados, "devolvidos": devolvidos, "assuntos": len(afetados)}


# ── Exportar / importar (laboratório → produção) ──────────────────────────


def exportar(cx) -> list[dict]:
    cur = cx.cursor()
    cur.execute(
        "SELECT v.subject_id, s.kind, s.title, v.version, v.apurado_ate_seq, v.claims_ate,"
        "       v.body, v.frases_recusadas, v.entrada_chars, v.model, v.created_at"
        "  FROM subject_summaries v JOIN lucien_subjects s ON s.id = v.subject_id"
        " WHERE v.status = 'vigente'"
        " ORDER BY CASE s.kind WHEN 'conversa' THEN 0 ELSE 1 END, v.created_at")
    out = []
    for r in cur.fetchall():
        d = dict(r)
        d["subject_id"] = str(d["subject_id"])
        for k in ("claims_ate", "created_at"):
            d[k] = d[k].isoformat() if d[k] else None
        out.append(d)
    return out


def permitidos_de(cx, sid: str, kind: str) -> set[int]:
    """O que um resumo deste assunto pode citar, recalculado no banco de destino."""
    from bot.lucien import conversa_assunto as ca

    if kind == "conversa":
        msgs = ca.mensagens(cx, sid)
        cur = cx.cursor()
        cur.execute("SELECT id FROM messages WHERE seq = ANY(%s)", ([m.seq for m in msgs],))
        mids = [str(x["id"]) for x in cur.fetchall()]
        afs = _afirmacoes(cx, mensagens=mids, assuntos_=[sid])
        return {m.seq for m in msgs} | {int(c["source_seq"]) for c in afs if c["source_seq"]}
    # Tema: qualquer mensagem da família (as conversas de dentro) e as origens
    # das afirmações dela — o mesmo conjunto que `pedido_tema` permite.
    afs = _afirmacoes(cx, assuntos_=ca.familia(cx, sid))
    return {m.seq for m in ca.mensagens(cx, sid)} | {
        int(c["source_seq"]) for c in afs if c["source_seq"]}


def importar(cx, linhas: list[dict], *, run_id: str) -> dict:
    """Grava no banco de destino o que veio do laboratório, REVALIDANDO cada
    frase contra as mensagens e assuntos daqui. Assunto que não existe, que já
    tem vigente mais nova ou cujas frases não conferem mais fica de fora, contado.
    O que o destino ganhou depois da cópia nasce ATRASADO — e o curador refaz."""
    from datetime import datetime

    cont = {"gravados": 0, "sem_assunto": 0, "ja_tinha": 0, "recusados": 0,
            "frases_descartadas": 0}
    cur = cx.cursor()
    for d in sorted(linhas, key=lambda x: 0 if x.get("kind") == "conversa" else 1):
        sid = d["subject_id"]
        cur.execute("SELECT kind FROM lucien_subjects WHERE id = %s AND status = 'ativo'", (sid,))
        k = cur.fetchone()
        if not k:
            cont["sem_assunto"] += 1
            continue
        cur.execute("SELECT 1 FROM subject_summaries WHERE subject_id = %s AND status = 'vigente'",
                    (sid,))
        if cur.fetchone():
            cont["ja_tinha"] += 1
            continue
        v = validar(cx, (d.get("body") or {}).get("frases"), permitidos_de(cx, sid, k["kind"]))
        cont["frases_descartadas"] += len(v.recusadas)
        ca = d.get("claims_ate")
        novo = gravar(cx, sid, v, apurado_ate_seq=int(d["apurado_ate_seq"]),
                      claims_ate=datetime.fromisoformat(ca) if ca else None, run_id=run_id,
                      model=f"importado: {d.get('model') or '?'}",
                      entrada_chars=d.get("entrada_chars"))
        cont["gravados" if novo else "recusados"] += 1
    return cont


# ── A leitura (o rótulo na busca de documentos) ──────────────────────────


def info_para_rotulo(db_query, doc_ids: list[int]) -> dict[int, dict]:
    """`{doc_id: {apurado_ate_seq, criado, novas, mudou, kind}}` para os documentos
    `resumo_lucien` dados. Só SQL posicional (serve à ponte do bot)."""
    if not doc_ids:
        return {}
    linhas = db_query(
        "WITH RECURSIVE alvo AS ("
        "  SELECT d.doc_id, v.subject_id AS sid, v.apurado_ate_seq, v.claims_ate,"
        "         v.created_at, s.kind, s.title"
        "    FROM doc_subjects d JOIN subject_summaries v"
        "      ON v.subject_id = d.subject_id AND v.status = 'vigente'"
        "    JOIN lucien_subjects s ON s.id = d.subject_id"
        "   WHERE d.origin = 'autoria' AND d.retired_at IS NULL AND d.doc_id = ANY(%s))"
        ", fam(doc_id, id) AS (SELECT doc_id, sid FROM alvo"
        "  UNION SELECT f.doc_id, s.id FROM lucien_subjects s JOIN fam f"
        "    ON s.merged_into = f.id OR s.parent_id = f.id)"
        " SELECT a.doc_id, a.apurado_ate_seq, a.created_at, a.kind, a.title,"
        "   (SELECT COUNT(DISTINCT m.id) FROM fam f JOIN message_subjects ms ON ms.subject_id = f.id"
        "      JOIN messages m ON m.id = ms.message_id"
        "     WHERE f.doc_id = a.doc_id AND m.seq > a.apurado_ate_seq) AS novas,"
        "   COALESCE((SELECT MAX(" + _MOV + ") FROM fam f JOIN lucien_claims c ON c.subject_id = f.id"
        "     WHERE f.doc_id = a.doc_id) > a.claims_ate, FALSE) AS mudou"
        "   FROM alvo a", (list(doc_ids),))
    return {int(l["doc_id"]): dict(l) for l in linhas}


# ── A leitura (o dossiê) ──────────────────────────────────────────────────


def secao_dossie(cx, sid: str, *, fatia: int, titulo_para_comando: str = "") -> list[str]:
    """A seção "Resumo" do "retoma o assunto": o carimbo, o aviso de atraso e o
    texto até a `fatia`. O que não couber diz onde está o completo."""
    if not ativo(cx):
        return []
    try:
        s = situacao(cx, sid)
    except Exception:  # noqa: BLE001
        logger.exception("resumo: falha ao ler a situação de %s", sid)
        return []
    if not s:
        return []
    from bot.lucien import resumo_copias

    carimbo = f"_apurado até #{s['apurado_ate_seq']} ({_data(s['created_at'])})"
    if s["atrasado"]:
        partes = []
        if s["novas"]:
            partes.append(f"depois disso há {s['novas']} mensagem(ns), que estão na conversa abaixo")
        if s["afirmacoes_mudaram"]:
            partes.append("uma afirmação deste assunto mudou depois — o que vale hoje está "
                          "na seção abaixo e MANDA sobre o resumo")
        carimbo += " · **ATRASADO**: " + "; ".join(partes)
    carimbo += " · escrito por um modelo; cada frase cita a mensagem._"
    corpo = [l for l in s["texto"].splitlines()[3:]]   # sem o título e o carimbo do texto
    linhas = ["", "### Resumo (LUCIEN)", "", carimbo]
    usado = sum(len(x) + 1 for x in linhas)
    caminho = resumo_copias.caminho_relativo(cx, sid)
    for i, l in enumerate(corpo):
        if usado + len(l) + 1 > fatia:
            linhas.append(f"_(resumo continua — {len(corpo) - i} linha(s); completo em "
                          f"`kobe-assunto resumo \"{titulo_para_comando}\"`"
                          + (f" ou no arquivo `{caminho}`" if caminho else "") + ")_")
            break
        linhas.append(l)
        usado += len(l) + 1
    return linhas


def _main(argv: Optional[list[str]] = None) -> int:  # pragma: no cover — CLI
    """O que a fonte do curador dispara, destacado: UMA chamada e sai."""
    import argparse

    from bot.lucien import resumo_copias, store, worker

    ap = argparse.ArgumentParser(prog="python -m bot.lucien.resumo_assunto")
    ap.add_argument("--uma-chamada", action="store_true", help="uma chamada e sai (o default)")
    ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cx = store.conectar(worker._conninfo())
    try:
        if not devido(cx):
            cx.rollback()
            print("resumo: nada devido (chave, migration, cota ou fila)")
            return 0
        r = rodar(cx, kobe_home=worker._kobe_home(), limite_chamadas=1,
                  log=lambda m: logger.info("%s", m))
        print(r.resumo())
        try:
            a = resumo_copias.sincronizar_arquivos(cx, worker._kobe_home())
            print(f"arquivos de leitura: {a}")
        except Exception as exc:  # noqa: BLE001 — o arquivo é cópia; a tabela já está certa
            logger.warning("resumo: arquivos de leitura não sincronizados: %s", exc)
        return 0 if r.erro is None else 1
    finally:
        cx.close()


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(_main())
