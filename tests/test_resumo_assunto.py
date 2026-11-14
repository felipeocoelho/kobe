#!/usr/bin/env python3
"""F7.3 — o resumo por assunto (escritor, validação, atraso, cópias, desfazer).

O QUE ESTES TESTES GUARDAM
--------------------------
1. **Frase sem citação que confere não sai** — `#número` fora do assunto, trecho
   que não está na mensagem, seção desconhecida: descartada e contada. Mais da
   metade descartada = resumo recusado; duas recusas no mesmo ponto = fora da fila.
2. **Atraso é conta** — mensagem nova ou afirmação mudada depois do carimbo deixa
   o resumo ATRASADO, sem coluna nenhuma para alguém lembrar de atualizar.
3. **Uma vigente por assunto; desfazer devolve a anterior.**
4. **As cópias saem da tabela numa direção só** — catálogo na mesma transação,
   ligação por autoria (o ligador não pega), arquivo de leitura regravado com a
   edição à mão CONTADA, e nada apagado.
5. **Importar revalida** — frase cujo trecho não confere no destino sai.

Banco: `KOBE_TEST_DATABASE_URL` com a 017 (pulado sem ela). Transação revertida.
O modelo é de mentira.
"""

from __future__ import annotations

import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from bot.lucien import resumo_assunto as ra  # noqa: E402
from bot.lucien import resumo_copias as rc  # noqa: E402

_URL = os.getenv("KOBE_TEST_DATABASE_URL", "")


# ── Sem banco ────────────────────────────────────────────────────────────


def test_trecho_confere_tolera_forma_mas_nao_conteudo():
    msg = "Decidi que o **deploy** é “git, nunca rsync” — e isso vale pra tudo."
    assert ra.trecho_confere('o deploy é "git, nunca rsync"', msg)
    assert ra.trecho_confere("DECIDI QUE O DEPLOY", msg)
    assert ra.trecho_confere("Decidi que o deploy … vale pra tudo", msg)
    assert not ra.trecho_confere("o deploy é rsync", msg)            # conteúdo diferente
    assert not ra.trecho_confere("Decidi", msg)                        # curto demais
    assert not ra.trecho_confere("Decidi que o deploy ... xyz", msg)   # pedaço curto/ausente
    assert not ra.trecho_confere("", msg)


def test_validado_recusa_quando_mais_da_metade_sai():
    v = ra.Validado(aceitas=[{}], recusadas=[{}, {}])
    assert v.recusar_tudo
    assert not ra.Validado(aceitas=[{}, {}], recusadas=[{}, {}]).recusar_tudo
    assert ra.Validado().recusar_tudo


def test_renderizar_cita_e_segue_a_ordem_das_secoes():
    t = ra.renderizar("X", "conversa", [
        {"secao": "aberto", "texto": "Falta A.", "origens": [3]},
        {"secao": "essencia", "texto": "É sobre B.", "origens": [1, 2]},
    ], apurado_ate_seq=3, pai="Tema")
    assert t.index("Em uma linha") < t.index("Em aberto")
    assert "É sobre B. ← #1, #2" in t and "apurado até #3" in t
    assert 'conversa dentro do tema "Tema"' in t


def test_chave_desligada(monkeypatch):
    monkeypatch.delenv("SUBJECT_SUMMARY_ENABLED", raising=False)
    monkeypatch.delenv("SUBJECT_SUMMARY_IN_SEARCH", raising=False)
    assert ra.habilitado() is False and ra.ativo(object()) is False
    assert ra.na_busca() is False
    assert ra.secao_dossie(object(), "x", fatia=4000) == []


# ── Banco ────────────────────────────────────────────────────────────────


class _SemCommit:
    def __init__(self, cx):
        self.cx, self.info = cx, cx.info
        cx.execute("SAVEPOINT teste")

    def cursor(self):
        return self.cx.cursor()

    def execute(self, *a, **k):
        return self.cx.execute(*a, **k)

    def commit(self):
        self.cx.execute("RELEASE SAVEPOINT teste")
        self.cx.execute("SAVEPOINT teste")

    def rollback(self):
        self.cx.execute("ROLLBACK TO SAVEPOINT teste")


@pytest.fixture
def cx(monkeypatch):
    if not _URL:
        pytest.skip("KOBE_TEST_DATABASE_URL não definida — sem banco de integração")
    import psycopg
    from psycopg.rows import dict_row

    con = psycopg.connect(_URL, row_factory=dict_row)
    monkeypatch.setenv("SUBJECT_SUMMARY_ENABLED", "true")
    try:
        if not con.execute("SELECT to_regclass('subject_summaries') IS NOT NULL AS ok"
                           ).fetchone()["ok"]:
            pytest.skip("migration 017 não aplicada no banco de teste")
        con.execute("SET CONSTRAINTS ALL IMMEDIATE")
        yield _SemCommit(con)
    finally:
        con.rollback()
        con.close()


T0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


class Mundo:
    """Um tema com duas conversas, mensagens marcadas e afirmações."""

    def __init__(self, cx):
        self.cx = cx
        cur = cx.cursor()
        sfx = uuid.uuid4().hex[:8]
        self.sfx = sfx
        cur.execute("INSERT INTO topics (current_name) VALUES (%s) RETURNING id", (f"Dev {sfx}",))
        self.topic = str(cur.fetchone()["id"])
        cur.execute("INSERT INTO sessions (topic_id, status) VALUES (%s, 'active') RETURNING id",
                    (self.topic,))
        self.session = str(cur.fetchone()["id"])
        self.tema = self.assunto(f"Tema do resumo {sfx}", "tema")
        self.c1 = self.assunto(f"Conversa um {sfx}", "conversa", self.tema)
        self.c2 = self.assunto(f"Conversa dois {sfx}", "conversa", self.tema)
        self.m = {}
        self.m["a"] = self.msg(self.c1, "Vamos decidir o formato do deploy da produção agora", "user")
        self.m["b"] = self.msg(self.c1, "Proponho usar git pull na produção em vez de copiar", "assistant")
        self.m["c"] = self.msg(self.c1, "Fechado: deploy é git, nunca rsync, vale para tudo", "user")
        self.m["d"] = self.msg(self.c2, "Outra conversa sobre o painel de alertas do keyko", "user")
        self.claim = self.afirmacao(self.m["c"], self.tema, "Deploy é git, nunca rsync.")

    def assunto(self, titulo, kind, pai=None):
        cur = self.cx.cursor()
        cur.execute(
            "INSERT INTO lucien_subjects (title, slug, kind, parent_id, opened_at, last_touched_at)"
            " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (titulo, "t-resumo-" + uuid.uuid4().hex[:10], kind, pai, T0, T0))
        return str(cur.fetchone()["id"])

    def msg(self, sid, texto, role, quando=None):
        cur = self.cx.cursor()
        cur.execute(
            "INSERT INTO messages (session_id, topic_id, role, content, created_at)"
            " VALUES (%s, %s, %s, %s, %s) RETURNING id, seq",
            (self.session, self.topic, role, texto, quando or T0))
        r = cur.fetchone()
        cur.execute("INSERT INTO message_subjects (message_id, subject_id, role, parts, content_md5)"
                    " VALUES (%s, %s, 'principal', %s::jsonb, 'x')",
                    (r["id"], sid, json.dumps([[0, len(texto)]])))
        return {"id": str(r["id"]), "seq": int(r["seq"]), "texto": texto}

    def afirmacao(self, m, sid, texto, kind="decision"):
        cur = self.cx.cursor()
        cur.execute(
            "INSERT INTO lucien_claims (topic_id, subject, subject_slug, statement, kind, status,"
            " confidence, valid_from, source_message_id, source_seq, created_by, subject_id)"
            " VALUES (%s, 'deploy', 'deploy', %s, %s, 'vigente', 'alta', %s, %s, %s, 'lucien', %s)"
            " RETURNING id", (self.topic, texto, kind, T0, m["id"], m["seq"], sid))
        return str(cur.fetchone()["id"])


def _pensador(modo="bom", registro=None):
    """O modelo de mentira. Lê só o prompt: para cada bloco, uma frase por
    mensagem (conversa) ou por frase de conversa (tema), citando e copiando."""
    def pensar(prompt, system):
        if registro is not None:
            registro.append(prompt)
        out = {}
        for bloco in re.split(r"(?m)^=== ", prompt)[1:]:
            ap = re.match(r"\[(\w+)\]", bloco).group(1)
            frases = []
            if ap.startswith("C"):
                for seq, texto in re.findall(r"\*\*#(\d+) · [^*]+\*\*\n(.+)", bloco):
                    trecho = " ".join(texto.split()[:5])
                    if modo == "ruim":
                        trecho = "isto não foi dito por ninguém aqui"
                    frases.append({"secao": "caminho", "texto": f"Disseram {trecho}.",
                                   "origens": [int(seq)], "trecho": trecho})
            else:
                for texto, seq, trecho in re.findall(r"^- (.+?)  ←#(\d+)\n    trecho: \"(.+)\"",
                                                     bloco, re.M):
                    frases.append({"secao": "ficou", "texto": texto, "origens": [int(seq)],
                                   "trecho": trecho})
            if frases:
                frases[0]["secao"] = "essencia"
            out[ap] = {"frases": frases}
        return json.dumps({"type": "result", "result": json.dumps({"resumos": out})})
    return pensar


def _vigente(cx, sid):
    cur = cx.cursor()
    cur.execute("SELECT * FROM subject_summaries WHERE subject_id = %s AND status = 'vigente'",
                (sid,))
    return cur.fetchone()


def _rodar(cx, **kw):
    kw.setdefault("pensador", _pensador())
    return ra.rodar(cx, kobe_home="/nao-usado", quieto_s=0, log=lambda m: None, **kw)


def test_carga_resume_conversas_depois_o_tema_e_cataloga(cx):
    w = Mundo(cx)
    prompts = []
    r = _rodar(cx, pensador=_pensador(registro=prompts))
    assert r.erro is None, r.erro
    v1, v2, vt = _vigente(cx, w.c1), _vigente(cx, w.c2), _vigente(cx, w.tema)
    assert v1 and v2 and vt
    assert v1["apurado_ate_seq"] == w.m["c"]["seq"] and v1["frases_aceitas"] == 3
    assert f"#{w.m['a']['seq']}" in v1["texto"]
    # O tema foi feito dos resumos das conversas — não da conversa crua.
    p_tema = next(p for p in prompts if "=== [T" in p)
    assert "Resumo da conversa" in p_tema and "Deploy é git, nunca rsync." in p_tema
    assert vt["frases_aceitas"] >= 1
    # A afirmação nascida na conversa aparece para ela, com o estado de hoje.
    p_conv = next(p for p in prompts if "=== [C" in p)
    assert "[VALE HOJE] decisão: Deploy é git, nunca rsync." in p_conv
    # Catálogo: linha `resumo_lucien`, trechos, ligação por autoria — fora do ligador.
    cur = cx.cursor()
    cur.execute("SELECT s.id, s.rel_path, s.content, s.sha256,"
                "       (SELECT COUNT(*) FROM doc_chunks c WHERE c.doc_id = s.id) AS n"
                "  FROM doc_subjects d JOIN doc_sources s ON s.id = d.doc_id"
                " WHERE d.subject_id = %s AND d.origin = 'autoria'", (w.c1,))
    doc = cur.fetchone()
    assert doc and doc["content"] == v1["texto"] and doc["n"] >= 1
    assert doc["rel_path"].startswith("resumos/") and doc["rel_path"].endswith(".md")
    from bot.lucien import ligador_docs

    assert doc["id"] not in {int(x["id"]) for x in ligador_docs.pendentes(cx, assentado_s=0)}
    # Nada mais na fila destes assuntos.
    p = ra.pendentes(cx, quieto_s=0)
    assert w.c1 not in {str(x["id"]) for x in p["conversas"]}
    assert w.tema not in {str(x["id"]) for x in p["temas"]}
    cur.execute("SELECT mode, ok, summaries_written, sentences_accepted FROM lucien_runs"
                " WHERE id = %s", (r.run_id,))
    run = cur.fetchone()
    assert run["mode"] == "resumos" and run["ok"] and run["summaries_written"] >= 3


def test_atraso_por_mensagem_nova_e_por_afirmacao_mudada(cx):
    w = Mundo(cx)
    _rodar(cx)
    assert ra.situacao(cx, w.c1)["atrasado"] is False
    w.msg(w.c1, "Mais uma coisa sobre o deploy depois do resumo", "user",
          quando=datetime.now(timezone.utc))
    s = ra.situacao(cx, w.c1)
    assert s["atrasado"] and s["novas"] == 1 and not s["afirmacoes_mudaram"]
    # Recente e com poucas mensagens: espera o fim do episódio.
    ids = lambda p: {str(x["id"]) for x in p["conversas"]}   # noqa: E731
    assert w.c1 not in ids(ra.pendentes(cx, quieto_s=3600, min_novas=25))
    assert w.c1 in ids(ra.pendentes(cx, quieto_s=3600, min_novas=1))
    assert w.c1 in ids(ra.pendentes(cx, quieto_s=0))
    # Tema: a afirmação muda depois do carimbo.
    cx.cursor().execute("UPDATE lucien_claims SET status = 'superada', valid_to = NOW(),"
                        " updated_at = NOW() + interval '1 second' WHERE id = %s", (w.claim,))
    st = ra.situacao(cx, w.tema)
    assert st["atrasado"] and st["afirmacoes_mudaram"]


def test_frase_que_nao_confere_sai_e_recusa_conta(cx):
    w = Mundo(cx)
    r = _rodar(cx, pensador=_pensador("ruim"))
    assert r.erro is None
    assert _vigente(cx, w.c1) is None and r.recusados >= 2
    cur = cx.cursor()
    cur.execute("SELECT status, frases_recusadas, recusas FROM subject_summaries"
                " WHERE subject_id = %s", (w.c1,))
    linha = cur.fetchone()
    assert linha["status"] == "recusado" and linha["frases_recusadas"] == 3
    assert linha["recusas"][0]["motivo"] == "trecho não está na mensagem citada"
    assert w.c1 in {str(x["id"]) for x in ra.pendentes(cx, quieto_s=0)["conversas"]}
    _rodar(cx, pensador=_pensador("ruim"))
    # Duas recusas no mesmo ponto: sai da fila (nunca laço) até entrar mensagem nova.
    assert w.c1 not in {str(x["id"]) for x in ra.pendentes(cx, quieto_s=0)["conversas"]}
    w.msg(w.c1, "Mensagem nova que reabre a fila da conversa", "user")
    assert w.c1 in {str(x["id"]) for x in ra.pendentes(cx, quieto_s=0)["conversas"]}


def test_validar_recusa_citacao_fora_do_assunto(cx):
    w = Mundo(cx)
    perm = {w.m["a"]["seq"]}
    v = ra.validar(cx, [
        {"secao": "caminho", "texto": "ok", "origens": [w.m["a"]["seq"]],
         "trecho": "decidir o formato do deploy"},
        {"secao": "caminho", "texto": "fora", "origens": [w.m["d"]["seq"]],
         "trecho": "painel de alertas do keyko"},
        {"secao": "inventada", "texto": "x", "origens": [w.m["a"]["seq"]],
         "trecho": "decidir o formato do deploy"},
        {"secao": "ficou", "texto": "sem número", "origens": [], "trecho": "decidir o formato"},
    ], perm)
    assert len(v.aceitas) == 1
    assert [x["motivo"][:10] for x in v.recusadas] == ["cita mensa", "seção desc", "sem #númer"]


def test_uma_vigente_por_assunto_no_banco(cx):
    import psycopg

    w = Mundo(cx)
    _rodar(cx)
    with pytest.raises(psycopg.errors.UniqueViolation):
        cx.cursor().execute(
            "INSERT INTO subject_summaries (subject_id, version, apurado_ate_seq, body, texto)"
            " VALUES (%s, 99, 1, '{}'::jsonb, 'x')", (w.c1,))


def test_desfazer_devolve_a_versao_anterior_e_o_catalogo(cx):
    w = Mundo(cx)
    r1 = _rodar(cx)
    v1 = _vigente(cx, w.c1)
    w.msg(w.c1, "Nova decisão sobre o deploy com tag assinada sempre", "user")
    r2 = _rodar(cx)
    v2 = _vigente(cx, w.c1)
    assert v2["version"] == v1["version"] + 1 and v2["id"] != v1["id"]
    d = ra.desfazer(cx, r2.run_id)
    assert d["tirados"] >= 1 and d["devolvidos"] >= 1
    assert _vigente(cx, w.c1)["id"] == v1["id"]
    cur = cx.cursor()
    cur.execute("SELECT s.content FROM doc_subjects d JOIN doc_sources s ON s.id = d.doc_id"
                " WHERE d.subject_id = %s AND d.origin = 'autoria'", (w.c1,))
    assert cur.fetchone()["content"] == v1["texto"]
    ra.desfazer(cx, r1.run_id)
    assert _vigente(cx, w.c1) is None
    cur.execute("SELECT COUNT(*) AS n FROM doc_subjects WHERE subject_id = %s", (w.c1,))
    assert cur.fetchone()["n"] == 0
    with pytest.raises(ValueError):
        ra.desfazer(cx, str(uuid.uuid4()))


def test_falha_do_modelo_nao_grava(cx):
    w = Mundo(cx)

    def quebra(prompt, system):
        raise RuntimeError("modelo fora")

    r = _rodar(cx, pensador=quebra)
    assert r.erro and "modelo fora" in r.erro and _vigente(cx, w.c1) is None


def test_exportar_importar_revalida(cx):
    w = Mundo(cx)
    r1 = _rodar(cx)
    linhas = ra.exportar(cx)
    mine = [l for l in linhas if l["subject_id"] in (w.c1, w.c2, w.tema)]
    assert len(mine) == 3
    ra.desfazer(cx, r1.run_id)
    # Adultera uma frase: o trecho deixa de estar na mensagem.
    c1 = next(l for l in mine if l["subject_id"] == w.c1)
    c1["body"]["frases"][1]["trecho"] = "nunca ninguém escreveu isto aqui"
    from bot.lucien import store

    run = store.abrir_rodada(cx, mode="resumos", topic_id=None, lote=None, model="importado")
    cont = ra.importar(cx, json.loads(json.dumps(mine, default=str)), run_id=run)
    assert cont["gravados"] == 3 and cont["frases_descartadas"] == 1
    assert _vigente(cx, w.c1)["frases_aceitas"] == 2
    assert ra.importar(cx, mine, run_id=run)["ja_tinha"] == 3


def test_arquivos_de_leitura_numa_direcao_so(cx, tmp_path):
    w = Mundo(cx)
    r1 = _rodar(cx)
    a = rc.sincronizar_arquivos(cx, tmp_path)
    assert a["escritos"] >= 3
    rel = rc.caminho_relativo(cx, w.c1)
    arq = tmp_path / rel
    assert arq.exists() and rc.CABECALHO in arq.read_text()
    assert (tmp_path / rc.caminho_relativo(cx, w.tema)).name == "_tema.md"
    # Edição à mão: regravada e CONTADA.
    arq.write_text("mexi aqui")
    assert rc.sincronizar_arquivos(cx, tmp_path)["editados_a_mao"] == 1
    assert "mexi aqui" not in arq.read_text()
    # Versão nova: "atualizado", não "editado".
    w.msg(w.c1, "Decisão nova sobre o deploy com tag assinada sempre", "user")
    _rodar(cx)
    b = rc.sincronizar_arquivos(cx, tmp_path)
    assert b["atualizados"] >= 1 and b["editados_a_mao"] == 0
    # Desfeito tudo: o arquivo NÃO é apagado — diz que não há resumo vigente.
    from bot.lucien import store  # noqa: F401

    cur = cx.cursor()
    cur.execute("SELECT DISTINCT run_id FROM subject_summaries WHERE subject_id = %s", (w.c1,))
    for x in cur.fetchall():
        ra.desfazer(cx, str(x["run_id"]))
    ra.desfazer(cx, r1.run_id) if _vigente(cx, w.c1) else None
    c = rc.sincronizar_arquivos(cx, tmp_path)
    assert c["sem_vigente"] >= 1 and arq.exists() and arq.read_text() == rc.SEM_VIGENTE


def test_secao_do_dossie_carimbo_atraso_e_fatia(cx):
    w = Mundo(cx)
    _rodar(cx)
    s = ra.secao_dossie(cx, w.c1, fatia=4000, titulo_para_comando="Conversa um")
    txt = "\n".join(s)
    assert "### Resumo (LUCIEN)" in txt and f"apurado até #{w.m['c']['seq']}" in txt
    assert "ATRASADO" not in txt
    w.msg(w.c1, "Mensagem posterior ao carimbo do resumo", "user")
    txt = "\n".join(ra.secao_dossie(cx, w.c1, fatia=4000))
    assert "ATRASADO" in txt and "1 mensagem(ns)" in txt
    curto = "\n".join(ra.secao_dossie(cx, w.c1, fatia=300, titulo_para_comando="Conversa um"))
    assert "resumo continua" in curto and 'kobe-assunto resumo "Conversa um"' in curto


def test_dossie_abre_com_o_resumo(cx):
    from bot.lucien import dossie_assunto

    w = Mundo(cx)
    sem = dossie_assunto.montar(cx, [w.c1])
    assert "Resumo (LUCIEN)" not in sem
    _rodar(cx)
    com = dossie_assunto.montar(cx, [w.c1])
    assert com.index("Resumo (LUCIEN)") < com.index("O que vale hoje")
    largo = dossie_assunto.montar(cx, [w.c1, w.c2])
    assert largo.count("Resumo (LUCIEN)") == 2 and len(largo) <= dossie_assunto.TETO_CHARS + 400


def test_seguir_pula_o_que_falha_e_teto_de_uso_para(cx):
    """Carga sem supervisão (03/11 22:05): erro comum não para — tenta assunto a
    assunto e pula; teto de uso para sempre, retomável."""
    w = Mundo(cx)
    bom = _pensador()

    def um_quebra(prompt, system):
        if "Conversa dois" in prompt:
            raise RuntimeError("resposta truncada")
        return bom(prompt, system)

    r = _rodar(cx, pensador=um_quebra, seguir=True)
    assert r.erro is None and not r.limite
    assert _vigente(cx, w.c1) and _vigente(cx, w.c2) is None
    assert len(r.falhas) == 1 and "Conversa dois" in r.falhas[0]

    def teto(prompt, system):
        raise RuntimeError("Claude AI usage limit reached|1793800000")

    w2 = Mundo(cx)
    r2 = _rodar(cx, pensador=teto, seguir=True)
    assert r2.limite and r2.erro and _vigente(cx, w2.c1) is None
    assert ra.e_limite("5-hour limit reached ∙ resets 3am") and not ra.e_limite("timeout")
