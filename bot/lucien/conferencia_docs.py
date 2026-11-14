"""O documento conferido contra a tabela de fatos (Highlander v3, F7.3).

POR QUE EXISTE
--------------
Um documento ligado a um assunto (um plano de sala, uma anotação antiga de
`knowledge/`) diz o que dizia quando foi escrito. A tabela de fatos sabe o que
mudou depois. Sem conferência, o agente lê "o plano diz X" sem saber que X foi
superado na semana seguinte — o defeito que o operador apontou em `#4259`
("ninguém diz quando envelhece").

O QUE FAZ
---------
Por par documento↔assunto (a ligação da F7.2), o MODELO lê as afirmações da
família do assunto — as que valem e as que mudaram, com o que entrou no lugar —
junto dos TRECHOS do documento mais próximos delas (escolhidos pelos vetores que
já estão no banco, custo zero), e aponta: "o trecho T3 diz o que a afirmação A2,
superada, dizia" / "o trecho T5 contradiz a afirmação A1, que vale". O CÓDIGO
valida: trecho e afirmação têm que estar no pedido, e "superado" só aponta para
afirmação que não vale mais, "contradiz" só para a que vale. O resto é
descartado e contado.

O QUE NUNCA FAZ
---------------
- não muda o desfecho de plano nenhum (`doc_producoes`). `superado`/`recusado`
  continuam só por comando do operador com `#número`;
- não toca no arquivo; lê `doc_sources.content` e `doc_chunks`;
- não confere documento sem afirmação no assunto — o rótulo diz "não há
  afirmação para conferir", nunca "conferido".

A CHAVE
-------
`DOC_CHECK_ENABLED` — desligada quando ausente. Cota: `DOC_CHECK_MAX_RUNS_HORA=4`.
NENHUMA FUNÇÃO DAQUI DÁ COMMIT, exceto `rodar`.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger("kobe.lucien.conferencia_docs")

LOTE_PARES = 8
LOTE_CHARS = 100_000
DOC_CHARS = 12_000          # texto do documento mostrado por par
NOTA_CHARS = 300
VEREDITOS = ("consistente", "tem_trecho_superado", "contradiz_vigente", "sem_relacao")


def _env(nome: str) -> str:
    return (os.getenv(nome) or "").strip()


def habilitado() -> bool:
    return _env("DOC_CHECK_ENABLED").lower() in ("1", "true", "yes", "on", "sim")


def maximo_rodadas_hora() -> int:
    try:
        return max(1, int(_env("DOC_CHECK_MAX_RUNS_HORA") or 4))
    except ValueError:
        return 4


_DISPONIVEL: dict[str, bool] = {}


def tem_tabela(cx) -> bool:
    chave = str(getattr(cx, "info", None) and cx.info.dsn)
    if chave not in _DISPONIVEL:
        cur = cx.cursor()
        cur.execute("SELECT to_regclass('doc_checks') IS NOT NULL AS ok")
        _DISPONIVEL[chave] = bool(cur.fetchone()["ok"])
    return _DISPONIVEL[chave]


def ativo(cx) -> bool:
    if not habilitado():
        return False
    try:
        return tem_tabela(cx)
    except Exception:  # noqa: BLE001
        return False


# ── A fila ────────────────────────────────────────────────────────────────

# Família de cada assunto ativo: fundidos nele e, num tema, as conversas de
# dentro (e os fundidos nelas) — a mesma de `conversa_assunto.familia`.
_FAM = (
    "WITH RECURSIVE raiz(id, alvo) AS ("
    "  SELECT id, id FROM lucien_subjects WHERE status = 'ativo'"
    "  UNION SELECT s.id, r.alvo FROM lucien_subjects s JOIN raiz r ON s.merged_into = r.id)"
    ", fam(alvo, id) AS ("
    "  SELECT alvo, id FROM raiz"
    "  UNION SELECT t.id, r.id FROM lucien_subjects t"
    "    JOIN lucien_subjects c ON c.parent_id = t.id JOIN raiz r ON r.alvo = c.id)"
    ", mov AS ("
    "  SELECT f.alvo, COUNT(*) AS n,"
    "         MAX(GREATEST(c.created_at, c.updated_at, COALESCE(c.valid_to, c.created_at))) AS mov"
    "    FROM fam f JOIN lucien_claims c ON c.subject_id = f.id GROUP BY f.alvo)"
)


def pendentes(cx, *, limite: Optional[int] = None) -> list[dict]:
    """Pares documento↔assunto devidos: nunca conferidos, documento mudou desde a
    conferência, ou uma afirmação da família se moveu depois dela. Só documento
    com texto, presente, que não é resumo, e assunto com afirmação."""
    cur = cx.cursor()
    cur.execute(
        _FAM +
        " SELECT DISTINCT ON (d.doc_id, d.subject_id) d.doc_id, d.subject_id, s.sha256,"
        "        s.rel_path, s.title AS doc_title, s.content, s.file_mtime, l.title AS assunto,"
        "        mv.mov, mv.n"
        "   FROM doc_subjects d JOIN doc_sources s ON s.id = d.doc_id"
        "   JOIN lucien_subjects l ON l.id = d.subject_id AND l.status = 'ativo'"
        "   JOIN mov mv ON mv.alvo = d.subject_id"
        "   LEFT JOIN doc_checks k ON k.doc_id = d.doc_id AND k.subject_id = d.subject_id"
        "        AND k.status = 'vigente'"
        "  WHERE d.retired_at IS NULL AND d.origin <> 'autoria'"
        "    AND s.indexable AND s.status = 'presente' AND s.content IS NOT NULL"
        "    AND s.nature <> 'resumo_lucien'"
        "    AND (k.id IS NULL OR k.doc_sha256 IS DISTINCT FROM s.sha256"
        "         OR k.claims_ate IS NULL OR mv.mov > k.claims_ate)"
        "  ORDER BY d.doc_id, d.subject_id" + (" LIMIT %s" if limite else ""),
        (limite,) if limite else ())
    return cur.fetchall()


def cota_disponivel(cx) -> bool:
    cur = cx.cursor()
    cur.execute("SELECT COUNT(*) AS n FROM lucien_runs WHERE mode = 'conferencia'"
                "   AND started_at > NOW() - INTERVAL '1 hour'")
    return int(cur.fetchone()["n"]) < maximo_rodadas_hora()


def devido(cx) -> bool:
    return ativo(cx) and cota_disponivel(cx) and bool(pendentes(cx, limite=1))


# ── O que o modelo vê ─────────────────────────────────────────────────────

_ESTADO = {"vigente": "VALE HOJE", "superada": "SUPERADA", "fechada": "FECHADA",
           "abandonada": "ABANDONADA", "contestada": "CONTESTADA"}


def _afirmacoes(cx, sid: str) -> list[dict]:
    from bot.lucien import conversa_assunto

    cur = cx.cursor()
    cur.execute(
        "SELECT c.id, c.kind, c.status, c.statement, c.source_seq, c.valid_from, c.valid_to,"
        "       c.embedding IS NOT NULL AS tem_vetor,"
        "       n.statement AS substituta,"
        "       GREATEST(c.created_at, c.updated_at, COALESCE(c.valid_to, c.created_at)) AS mov"
        "  FROM lucien_claims c LEFT JOIN lucien_claims n ON n.id = c.superseded_by"
        " WHERE c.subject_id = ANY(%s::uuid[]) ORDER BY c.valid_from, c.id",
        (conversa_assunto.familia(cx, sid),))
    return cur.fetchall()


def _trechos(cx, doc_id: int, claim_ids: list[str], content: str) -> list[dict]:
    """Documento curto vai inteiro (todos os trechos, em ordem). Longo: os
    trechos mais parecidos com alguma afirmação (vetor × vetor, já no banco) até
    `DOC_CHARS`, mostrados na ordem do documento."""
    cur = cx.cursor()
    cur.execute("SELECT idx, anchor, body FROM doc_chunks WHERE doc_id = %s ORDER BY idx",
                (doc_id,))
    todos = cur.fetchall()
    if sum(len(t["body"]) for t in todos) <= DOC_CHARS:
        return todos
    cur.execute(
        "SELECT k.idx, MAX(1 - (k.embedding <=> c.embedding)) AS sim"
        "  FROM doc_chunks k JOIN lucien_claims c ON c.id = ANY(%s::uuid[])"
        "   AND c.embedding IS NOT NULL"
        " WHERE k.doc_id = %s AND k.embedding IS NOT NULL GROUP BY k.idx ORDER BY sim DESC",
        (claim_ids, doc_id))
    ordem = [int(r["idx"]) for r in cur.fetchall()]
    por_idx = {int(t["idx"]): t for t in todos}
    ordem += [i for i in por_idx if i not in set(ordem)]       # sem vetor: depois, em ordem
    # O primeiro e o último trecho entram sempre: é onde mora o status, a
    # diretriz e a conclusão — e o "Status: nada codado" que a M5 pegou (05/11).
    pontas = [min(por_idx), max(por_idx)]
    ordem = list(dict.fromkeys(pontas + ordem))
    escolhidos, tam = [], 0
    for i in ordem:
        t = por_idx[i]
        if escolhidos and tam + len(t["body"]) > DOC_CHARS:
            continue
        escolhidos.append(t)
        tam += len(t["body"])
    return sorted(escolhidos, key=lambda t: t["idx"])


@dataclass
class Par:
    apelido: str
    doc_id: int
    sid: str
    sha256: str
    claims_ate: object
    afirmacoes: dict[str, dict]     # A1 -> afirmação
    trechos: dict[str, dict]        # T3 -> trecho
    bloco: str
    doc_mtime: object = None        # data do arquivo — a regra da tabela velha


def montar_par(cx, r: dict, apelido: str) -> Par:
    afs = _afirmacoes(cx, str(r["subject_id"]))
    amap = {f"A{i}": a for i, a in enumerate(afs, start=1)}
    tr = _trechos(cx, int(r["doc_id"]), [str(a["id"]) for a in afs], r["content"] or "")
    tmap = {f"T{int(t['idx'])}": t for t in tr}
    linhas = [f"=== [{apelido}] Documento \"{r['doc_title']}\" ({r['rel_path']}) × assunto "
              f"\"{r['assunto']}\"", "", "AFIRMAÇÕES DO ASSUNTO (tabela de fatos, estado de hoje):"]
    for ap, a in amap.items():
        est = _ESTADO.get(a["status"], str(a["status"]).upper())
        linha = f"{ap} [{est}] {a['statement']}  ←#{a['source_seq']}"
        if a["substituta"]:
            linha += f"\n    → substituída por: {a['substituta']}"
        linhas.append(linha)
    linhas += ["", "TRECHOS DO DOCUMENTO:"]
    for ap, t in tmap.items():
        linhas.append(f"[{ap}]" + (f" ({t['anchor']})" if t["anchor"] else "") + f"\n{t['body']}")
    movs = [a["mov"] for a in afs if a["mov"] is not None]
    return Par(apelido=apelido, doc_id=int(r["doc_id"]), sid=str(r["subject_id"]),
               sha256=r["sha256"], claims_ate=max(movs) if movs else None,
               afirmacoes=amap, trechos=tmap, bloco="\n".join(linhas),
               doc_mtime=r.get("file_mtime"))


SYSTEM = (
    "Você é LUCIEN, o arquivista da memória do Kobe. Você confere documentos contra "
    "a tabela de fatos do operador. Você NÃO conversa, NÃO usa ferramentas e NÃO "
    "escreve nada além do JSON pedido. Documento sem conflito é a resposta mais "
    "comum — diga isso."
)

INSTRUCAO = """\
Para cada par documento × assunto abaixo, confira o DOCUMENTO contra as
AFIRMAÇÕES do assunto (a tabela de fatos: o que vale hoje e o que deixou de
valer). Aponte só o que for claro:

- "superado": um trecho do documento afirma, propõe ou dá como certo algo que
  uma afirmação SUPERADA, FECHADA, ABANDONADA ou CONTESTADA dizia — ou seja, o
  documento ficou para trás;
- "contradiz": um trecho afirma o CONTRÁRIO de uma afirmação que VALE HOJE.

Como julgar:
- o trecho tem que DIZER aquilo (com essas palavras ou equivalentes). Tratar do
  mesmo assunto, ser cabeçalho de contexto ou dado de apoio NÃO é conflito; o
  que é compatível com a afirmação, ou só a omite, também não;
- DIREÇÃO: "superado" é o trecho REPETIR o que a afirmação antiga dizia. Se o
  trecho diz o contrário da antiga, ou já reflete o que entrou no lugar, NÃO é
  superado;
- MAS documento que dá como ATUAL — status, diretriz adotada, conclusão, fato —
  algo que a tabela diz que mudou É conflito, mesmo numa linha só (ex.: "Status:
  nada codado" quando vale hoje que foi implementado; "diretriz: X" quando X
  saiu). Leia também status, cabeçalho e conclusão;
- REGISTRO HISTÓRICO NÃO É CONFLITO: medição, retrato ou registro de um momento
  (um número, um custo, uma contagem, o que foi feito ou enviado naquele dia —
  ex.: "a prod tem ~98 lotes de passado não lido", "custou R$ 27,81", "branch
  enviado") conta o que ERA verdade quando foi escrito; não marque, mesmo que a
  tabela diga que depois mudou. O que conta é o trecho que diz o que VALE ou o
  que FALTA fazer (status, pendência dada como aberta, diretriz, conclusão);
- PERGUNTA OU PROPOSTA REGISTRADA NÃO É SUPERADA: "aprova a Fase 0?", "proposta:
  fazer X", uma opção posta para decisão — o documento registrou a pergunta, não
  afirmou nada; a decisão ter vindo depois não a torna superada. Já uma linha que
  dá a questão como "em aberto", "pendente", "aguardando decisão" é status, e é
  conflito se a tabela diz que ela fechou;
- cada item traz em "citacao" as palavras LITERAIS do trecho que dizem a coisa
  em conflito (copiadas do trecho, sem parafrasear). Sem citação literal que
  sustente o item, não há item.

Um documento que só discute alternativas, ou que é anterior e não afirma nada
em conflito, é "consistente". Se o documento não fala do que as afirmações
tratam, é "sem_relacao".

Veredito por par (o mais grave vale): "contradiz_vigente" > "tem_trecho_superado"
> "consistente" | "sem_relacao".

Responda só JSON:
{{"conferencias": {{"<apelido>": {{"veredito": "...", "itens": [
   {{"trecho": "T<n>", "afirmacao": "A<n>", "tipo": "superado|contradiz",
     "citacao": "palavras literais do trecho",
     "nota": "uma frase: o que o trecho diz e o que vale"}}, ...]}}, ...}}}}
Apelidos deste pedido: {apelidos}.
"""


def montar_prompt(pares: list[Par]) -> str:
    return "\n".join([INSTRUCAO.format(apelidos=", ".join(p.apelido for p in pares)), "",
                      "─" * 60, "PARES", "─" * 60, "", "\n\n".join(p.bloco for p in pares)])


def _e_resposta(d: dict) -> bool:
    return "conferencias" in d


# ── A validação ───────────────────────────────────────────────────────────

# A regra da tabela velha (autópsia da M5, 13/11): um FATO ou uma PENDÊNCIA da
# tabela, mais velhos que o documento, não acusam o documento de contradizer o
# que vale. Medido: nos 84 alertas do laboratório essa família derrubou 6, os 6
# errados — a pendência de maio nunca fechada que acusava a decisão registrada à
# noite, o plugin padronizado depois do fato antigo. O documento mais novo pode
# ser justamente quem registrou o que a tabela não pegou. DECISÃO e PREFERÊNCIA
# do operador continuam valendo contra documento novo: aí o documento que vai
# contra é que desobedece (os documentos do Bruno escritos depois da direção nova).
KINDS_TABELA_VELHA = ("fact", "open")


def _como_data(v):
    from datetime import datetime, timezone

    if v is None or isinstance(v, datetime):
        d = v
    else:
        try:
            d = datetime.fromisoformat(str(v).replace(" ", "T"))
        except ValueError:
            return None
    if d is not None and d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def tabela_velha(tipo: str, kind: object, afirmacao_desde: object, doc_mtime: object) -> bool:
    """True se o item cai pela regra: "contradiz" apoiado em fato/pendência mais
    velho que o arquivo. Sem uma das datas, a regra não se aplica (fica o item)."""
    if tipo != "contradiz" or kind not in KINDS_TABELA_VELHA:
        return False
    a, d = _como_data(afirmacao_desde), _como_data(doc_mtime)
    return a is not None and d is not None and a < d


def validar(par: Par, resposta: object) -> tuple[str, list[dict], int]:
    from bot.lucien.resumo_assunto import trecho_confere

    """(veredito, itens válidos, descartados). O veredito sai DOS ITENS
    VÁLIDOS: o modelo dizer "superado" sem um item que se sustente não basta."""
    if not isinstance(resposta, dict):
        return "consistente", [], 1
    itens, ruins = [], 0
    for it in resposta.get("itens") or []:
        if not isinstance(it, dict):
            ruins += 1
            continue
        t = par.trechos.get(str(it.get("trecho") or "").strip().upper())
        a = par.afirmacoes.get(str(it.get("afirmacao") or "").strip().upper())
        tipo = str(it.get("tipo") or "").strip().lower()
        if t is None or a is None or tipo not in ("superado", "contradiz"):
            ruins += 1
            continue
        if (tipo == "superado") == (a["status"] == "vigente"):
            ruins += 1          # "superado" aponta para o que vale, ou "contradiz" para o que não vale
            continue
        if tabela_velha(tipo, a.get("kind"), a.get("valid_from"), par.doc_mtime):
            continue            # a regra da tabela velha — não é falha do modelo, não conta
        citacao = " ".join(str(it.get("citacao") or "").split())
        if not trecho_confere(citacao, t["body"]):
            ruins += 1          # sem as palavras literais do trecho, o item não se sustenta (M5, 05/11)
            continue
        itens.append({"trecho": int(t["idx"]), "ancora": t["anchor"],
                      "corpo": " ".join(t["body"].split())[:NOTA_CHARS],
                      "afirmacao": str(a["id"]), "afirmacao_texto": a["statement"],
                      "origem_seq": a["source_seq"], "tipo": tipo,
                      "citacao": citacao[:NOTA_CHARS],
                      "nota": " ".join(str(it.get("nota") or "").split())[:NOTA_CHARS]})
    if any(i["tipo"] == "contradiz" for i in itens):
        ver = "contradiz_vigente"
    elif itens:
        ver = "tem_trecho_superado"
    else:
        dito = str(resposta.get("veredito") or "").strip().lower()
        ver = "sem_relacao" if dito == "sem_relacao" else "consistente"
    return ver, itens, ruins


def gravar(cx, par: Par, veredito: str, itens: list[dict], ruins: int, *, run_id: str,
           model: str) -> str:
    cur = cx.cursor()
    cur.execute("UPDATE doc_checks SET status = 'substituido', replaced_at = NOW(),"
                " replaced_run_id = %s WHERE doc_id = %s AND subject_id = %s"
                "   AND status = 'vigente'", (run_id, par.doc_id, par.sid))
    cur.execute(
        "INSERT INTO doc_checks (doc_id, subject_id, doc_sha256, verdict, itens, itens_recusados,"
        " claims_ate, model, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (par.doc_id, par.sid, par.sha256, veredito, json.dumps(itens, ensure_ascii=False),
         ruins, par.claims_ate, model, run_id))
    return str(cur.fetchone()["id"])


# ── A rodada ──────────────────────────────────────────────────────────────

Pensador = Callable[[str, str], str]


@dataclass
class Relatorio:
    run_id: str = ""
    chamadas: int = 0
    conferidos: int = 0
    marcados: int = 0
    itens: int = 0
    descartados: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    erro: Optional[str] = None
    limite: bool = False
    falhas: list[str] = field(default_factory=list)
    vereditos: dict[str, int] = field(default_factory=dict)

    def resumo(self) -> str:
        return (f"rodada {self.run_id} · {self.chamadas} chamada(s) · {self.conferidos} par(es) "
                f"conferido(s) · {self.vereditos} · {self.itens} trecho(s) marcado(s), "
                f"{self.descartados} descartado(s)"
                + (f" · {len(self.falhas)} falha(s) pulada(s)" if self.falhas else "")
                + (" · PAROU NO TETO DE USO" if self.limite else "")
                + (f" · ERRO: {self.erro}" if self.erro else ""))


def _pensador_padrao(kobe_home: str) -> Pensador:
    from bot.lucien import brain

    def pensar(prompt: str, system: str) -> str:
        return brain.chamar(prompt, kobe_home=kobe_home, reconstrucao=False,
                            system=system, timeout=900)
    return pensar


def _lotes(cx, fila: list[dict]) -> list[list[Par]]:
    lotes, atual, tam = [], [], 0
    for i, r in enumerate(fila, start=1):
        p = montar_par(cx, r, f"P{i}")
        if atual and (tam + len(p.bloco) > LOTE_CHARS or len(atual) >= LOTE_PARES):
            lotes.append(atual)
            atual, tam = [], 0
        atual.append(p)
        tam += len(p.bloco)
    if atual:
        lotes.append(atual)
    return lotes


def _conferir_lote(cx, pares: list[Par], pensar: Pensador, rel: Relatorio, model: str) -> None:
    from bot.lucien import brain, resumo_assunto

    bruto = pensar(montar_prompt(pares), SYSTEM)
    rel.chamadas += 1
    ti, to = resumo_assunto._uso(bruto)
    rel.tokens_in += ti
    rel.tokens_out += to
    resp = brain.extrair_json(bruto, reconhece=_e_resposta)
    if not isinstance(resp, dict) or not isinstance(resp.get("conferencias"), dict):
        raise brain.CerebroIndisponivel("a resposta não traz \"conferencias\"")
    res = {str(k).strip().upper(): v for k, v in resp["conferencias"].items()}
    for p in pares:
        if p.apelido not in res:
            rel.descartados += 1      # não respondido: fica na fila
            continue
        ver, itens, ruins = validar(p, res[p.apelido])
        gravar(cx, p, ver, itens, ruins, run_id=rel.run_id, model=model)
        rel.conferidos += 1
        rel.itens += len(itens)
        rel.descartados += ruins
        rel.marcados += 1 if itens else 0
        rel.vereditos[ver] = rel.vereditos.get(ver, 0) + 1


def rodar(cx, *, kobe_home: str, limite_chamadas: Optional[int] = None,
          pensador: Optional[Pensador] = None, run_id: Optional[str] = None,
          ritmo_por_hora: Optional[int] = None, seguir: bool = False,
          log: Callable[[str], None] = print) -> Relatorio:
    """Commita pacote a pacote. Para na primeira falha — ou, com `seguir`, tenta
    de novo par a par e pula (listando) o que falhar de novo. Teto de uso da
    assinatura sempre para, com `limite=True`, para quem chama esperar e retomar."""
    import time

    from bot.lucien import resumo_assunto, store

    e_limite = resumo_assunto.e_limite
    pensar = pensador or _pensador_padrao(kobe_home)
    model = "(padrão)"
    rel = Relatorio(run_id=run_id or store.abrir_rodada(cx, mode="conferencia", topic_id=None,
                                                         lote=None, model=model))
    cx.commit()
    inicio_ultima = None
    try:
        fila = pendentes(cx)
        lotes = _lotes(cx, fila)
        if limite_chamadas is not None:
            lotes = lotes[:limite_chamadas]
        log(f"conferência {rel.run_id}: {len(fila)} par(es) na fila, {len(lotes)} chamada(s)")
        for i, pares in enumerate(lotes, start=1):
            if ritmo_por_hora and inicio_ultima is not None:
                time.sleep(max(0.0, 3600.0 / ritmo_por_hora - (time.monotonic() - inicio_ultima)))
            inicio_ultima = time.monotonic()
            try:
                _conferir_lote(cx, pares, pensar, rel, model)
                cx.commit()
            except Exception as exc:  # noqa: BLE001
                cx.rollback()
                msg = f"lote {i}/{len(lotes)}: {type(exc).__name__}: {exc}"
                if e_limite(str(exc)) or not seguir:
                    rel.erro, rel.limite = msg, e_limite(str(exc))
                    break
                log(f"  falhou ({msg[:200]}) — tentando par a par")
                for p in pares:
                    try:
                        _conferir_lote(cx, [p], pensar, rel, model)
                        cx.commit()
                    except Exception as exc2:  # noqa: BLE001
                        cx.rollback()
                        if e_limite(str(exc2)):
                            rel.erro, rel.limite = f"lote {i}: {exc2}", True
                            break
                        rel.falhas.append(f"doc {p.doc_id} × {p.sid[:8]}: {type(exc2).__name__}: "
                                          f"{str(exc2)[:200]}")
                if rel.limite:
                    break
            log(f"  lote {i}/{len(lotes)}: {len(pares)} par(es)")
    except Exception as exc:  # noqa: BLE001
        cx.rollback()
        rel.erro = rel.erro or f"{type(exc).__name__}: {exc}"
        rel.limite = rel.limite or e_limite(str(exc))
    finally:
        cx.cursor().execute(
            "UPDATE lucien_runs SET finished_at = NOW(), ok = %s, error = %s,"
            " doc_checks_written = doc_checks_written + %s,"
            " doc_check_items_rejected = doc_check_items_rejected + %s,"
            " tokens_in = COALESCE(tokens_in, 0) + %s, tokens_out = COALESCE(tokens_out, 0) + %s"
            " WHERE id = %s",
            (rel.erro is None, rel.erro, rel.conferidos, rel.descartados, rel.tokens_in,
             rel.tokens_out, rel.run_id))
        cx.commit()
    return rel


def desfazer(cx, run_id: str) -> dict:
    cur = cx.cursor()
    cur.execute("SELECT mode FROM lucien_runs WHERE id = %s", (run_id,))
    r = cur.fetchone()
    if not r or r["mode"] != "conferencia":
        raise ValueError(f"{run_id} não é uma rodada de conferência")
    cur.execute("DELETE FROM doc_checks WHERE run_id = %s", (run_id,))
    tirados = cur.rowcount or 0
    cur.execute(
        "UPDATE doc_checks k SET status = 'vigente', replaced_at = NULL, replaced_run_id = NULL"
        " WHERE k.replaced_run_id = %s AND NOT EXISTS (SELECT 1 FROM doc_checks o"
        "   WHERE o.doc_id = k.doc_id AND o.subject_id = k.subject_id AND o.status = 'vigente')",
        (run_id,))
    return {"tirados": tirados, "devolvidos": cur.rowcount or 0}


def exportar(cx) -> list[dict]:
    cur = cx.cursor()
    cur.execute("SELECT k.doc_id, s.root, s.rel_path, k.subject_id, k.doc_sha256, k.verdict,"
                "       k.itens, k.itens_recusados, k.claims_ate, k.model"
                "  FROM doc_checks k JOIN doc_sources s ON s.id = k.doc_id"
                " WHERE k.status = 'vigente'")
    out = []
    for r in cur.fetchall():
        d = dict(r)
        d["subject_id"] = str(d["subject_id"])
        d["claims_ate"] = d["claims_ate"].isoformat() if d["claims_ate"] else None
        out.append(d)
    return out


def importar(cx, linhas: list[dict], *, run_id: str) -> dict:
    """Grava no destino o que veio do laboratório. O documento é achado pelo
    CAMINHO (não pelo id) e tem que ter o MESMO hash; a afirmação citada em cada
    item tem que existir. O que não confere fica de fora, contado. O que mudou
    no destino depois da cópia volta para a fila sozinho (hash ou movimento)."""
    from datetime import datetime

    cont = {"gravados": 0, "sem_doc_ou_mudou": 0, "sem_assunto": 0, "ja_tinha": 0,
            "itens_descartados": 0, "itens_tabela_velha": 0}
    cur = cx.cursor()
    for d in linhas:
        cur.execute("SELECT id, sha256, file_mtime FROM doc_sources WHERE root = %s AND rel_path = %s",
                    (d["root"], d["rel_path"]))
        doc = cur.fetchone()
        if not doc or doc["sha256"] != d["doc_sha256"]:
            cont["sem_doc_ou_mudou"] += 1
            continue
        cur.execute("SELECT 1 FROM lucien_subjects WHERE id = %s", (d["subject_id"],))
        if not cur.fetchone():
            cont["sem_assunto"] += 1
            continue
        cur.execute("SELECT 1 FROM doc_checks WHERE doc_id = %s AND subject_id = %s"
                    "   AND status = 'vigente'", (doc["id"], d["subject_id"]))
        if cur.fetchone():
            cont["ja_tinha"] += 1
            continue
        itens = []
        for it in d.get("itens") or []:
            cur.execute("SELECT status, kind, valid_from FROM lucien_claims WHERE id = %s",
                        (it.get("afirmacao"),))
            c = cur.fetchone()
            if c and tabela_velha(it.get("tipo"), c["kind"], c["valid_from"], doc["file_mtime"]):
                cont["itens_tabela_velha"] += 1
            elif c and (it.get("tipo") == "superado") != (c["status"] == "vigente"):
                itens.append(it)
            else:
                cont["itens_descartados"] += 1
        # O veredito sai dos itens que ficaram (como na validação), nunca do rótulo
        # que veio no arquivo.
        ver = d["verdict"]
        if itens:
            ver = ("contradiz_vigente" if any(i["tipo"] == "contradiz" for i in itens)
                   else "tem_trecho_superado")
        elif d.get("itens"):
            ver = "consistente"
        ca = d.get("claims_ate")
        cur.execute(
            "INSERT INTO doc_checks (doc_id, subject_id, doc_sha256, verdict, itens,"
            " itens_recusados, claims_ate, model, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (doc["id"], d["subject_id"], d["doc_sha256"], ver, json.dumps(itens, ensure_ascii=False),
             int(d.get("itens_recusados") or 0), datetime.fromisoformat(ca) if ca else None,
             f"importado: {d.get('model') or '?'}", run_id))
        cont["gravados"] += 1
    return cont


# ── A leitura: o rótulo ───────────────────────────────────────────────────


def _dia(v) -> str:
    """dd/mm no fuso do operador; aceita datetime (conexão crua) ou ISO (a ponte)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace(" ", "T"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=ZoneInfo("UTC"))
        return d.astimezone(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")
    except ValueError:
        return str(v)[:10]


def notas(db_query, doc_ids: list[int]) -> dict[int, str]:
    """`{doc_id: nota}` para o rótulo do documento. `db_query(sql, params)` →
    linhas (a ponte do bot ou um cursor). Une as conferências vigentes do
    documento (um por assunto ligado). Desatualizada é dito."""
    if not doc_ids:
        return {}
    linhas = db_query(
        _FAM +
        " SELECT k.doc_id, k.verdict, jsonb_array_length(k.itens) AS n, k.itens,"
        "        k.checked_at, k.itens_recusados,"
        "        (k.doc_sha256 IS DISTINCT FROM s.sha256) AS doc_mudou,"
        "        (mv.mov > k.claims_ate) AS fatos_mudaram"
        "   FROM doc_checks k JOIN doc_sources s ON s.id = k.doc_id"
        "   LEFT JOIN mov mv ON mv.alvo = k.subject_id"
        "  WHERE k.status = 'vigente' AND k.doc_id = ANY(%s)", (list(doc_ids),))
    por: dict[int, list[dict]] = {}
    for l in linhas:
        por.setdefault(int(l["doc_id"]), []).append(l)
    out = {}
    for did, ls in por.items():
        sup = sum(1 for l in ls for i in (l["itens"] or []) if i.get("tipo") == "superado")
        con = sum(1 for l in ls for i in (l["itens"] or []) if i.get("tipo") == "contradiz")
        dia_s = _dia(max(str(l["checked_at"]) for l in ls))
        if sup or con:
            partes = []
            if sup:
                partes.append(f"{sup} trecho(s) superado(s)")
            if con:
                partes.append(f"{con} contradiz(em) o que vale hoje")
            nota = f"⚠ conferido em {dia_s} contra a tabela de fatos: {', '.join(partes)} — " \
                   f"`kobe-docs conferencia {did}`"
        elif all(l["verdict"] == "sem_relacao" for l in ls):
            nota = f"conferido em {dia_s}: não trata do que a tabela de fatos registra"
        else:
            # Sem selo (decisão de 13/11, autópsia da M5): um "✓ em dia" errado é
            # silencioso e dá confiança onde ela não cabe. Ausência de alerta não
            # é garantia — e o texto diz isso.
            nota = (f"conferido em {dia_s}: nenhum conflito encontrado — não é garantia "
                    "de que está em dia")
        if any(l["doc_mudou"] or l["fatos_mudaram"] for l in ls):
            nota += " (conferência anterior à última mudança — refazendo)"
        out[did] = nota
    return out


def _main(argv: Optional[list[str]] = None) -> int:  # pragma: no cover — CLI
    """O que a fonte do curador dispara, destacado: UMA chamada e sai."""
    import argparse

    from bot.lucien import store, worker

    ap = argparse.ArgumentParser(prog="python -m bot.lucien.conferencia_docs")
    ap.add_argument("--uma-chamada", action="store_true", help="uma chamada e sai (o default)")
    ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cx = store.conectar(worker._conninfo())
    try:
        if not devido(cx):
            cx.rollback()
            print("conferência: nada devido (chave, migration, cota ou fila)")
            return 0
        r = rodar(cx, kobe_home=worker._kobe_home(), limite_chamadas=1,
                  log=lambda m: logger.info("%s", m))
        print(r.resumo())
        return 0 if r.erro is None else 1
    finally:
        cx.close()


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(_main())
