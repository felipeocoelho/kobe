#!/usr/bin/env python3
"""F7.3 — o documento conferido contra a tabela de fatos, e o resumo na busca.

O QUE ESTES TESTES GUARDAM
--------------------------
1. **A saída do modelo é validada** — trecho e afirmação têm que estar no pedido;
   "superado" só aponta para o que não vale mais, "contradiz" só para o que vale.
   O veredito sai DOS ITENS VÁLIDOS.
2. **A fila** — par nunca conferido, documento que mudou, afirmação que se moveu.
3. **Nunca muda o desfecho do documento** e desfazer devolve a anterior.
4. **Importar** acha o documento pelo caminho e exige o mesmo hash.
5. **Na busca** — o resumo sai em linha própria, FORA dos documentos; o rótulo
   do resumo diz que é texto de modelo, com carimbo e atraso; o do documento
   leva a nota da conferência.
6. **Só o alerta** (13/11): sem conflito encontrado não há selo de "em dia"; e a
   regra da tabela velha — fato ou pendência mais velhos que o documento não o
   acusam; decisão e preferência continuam valendo.
7. **Registro histórico e pergunta antiga** (13/11, tarde): a instrução diz que
   medição/retrato datado e pergunta de plano não são conflito.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from bot.docs import query as dq  # noqa: E402
from bot.lucien import conferencia_docs as cd  # noqa: E402

_URL = os.getenv("KOBE_TEST_DATABASE_URL", "")


# ── Sem banco ────────────────────────────────────────────────────────────


def _par():
    return cd.Par(apelido="P1", doc_id=1, sid="s", sha256="h", claims_ate=None,
                  afirmacoes={"A1": {"id": "a1", "status": "vigente", "statement": "vale",
                                     "source_seq": 10},
                              "A2": {"id": "a2", "status": "superada", "statement": "valia",
                                     "source_seq": 5}},
                  trechos={"T0": {"idx": 0, "anchor": "Plano", "body": "o texto do trecho zero"},
                           "T1": {"idx": 1, "anchor": None, "body": "o texto do trecho um"}},
                  bloco="")


def test_validar_exige_item_coerente_e_deriva_o_veredito():
    ver, itens, ruins = cd.validar(_par(), {"veredito": "consistente", "itens": [
        {"trecho": "T0", "afirmacao": "A2", "tipo": "superado", "nota": "diz o velho",
         "citacao": "texto do trecho zero"},
        {"trecho": "T1", "afirmacao": "A2", "tipo": "contradiz"},   # contradiz o que NÃO vale
        {"trecho": "T9", "afirmacao": "A1", "tipo": "contradiz"},   # trecho fora do pedido
        {"trecho": "T1", "afirmacao": "A1", "tipo": "talvez"},      # tipo inválido
    ]})
    assert ver == "tem_trecho_superado" and ruins == 3
    assert itens[0]["afirmacao"] == "a2" and itens[0]["trecho"] == 0
    ver2, itens2, _ = cd.validar(_par(), {"itens": [
        {"trecho": "T1", "afirmacao": "A1", "tipo": "contradiz", "citacao": "o texto do trecho um"}]})
    assert ver2 == "contradiz_vigente" and len(itens2) == 1
    assert itens2[0]["citacao"] == "o texto do trecho um"
    # Sem citação literal, ou citação que não está no trecho: o item sai.
    for cit in (None, "texto do trecho zero", "algo que ninguém escreveu"):
        v, its, r = cd.validar(_par(), {"itens": [
            {"trecho": "T1", "afirmacao": "A1", "tipo": "contradiz", "citacao": cit}]})
        assert not its and r == 1 and v == "consistente"
    # O modelo diz "superado" sem item que se sustente: não basta.
    ver3, itens3, ruins3 = cd.validar(_par(), {"veredito": "tem_trecho_superado", "itens": [
        {"trecho": "T0", "afirmacao": "A1", "tipo": "superado"}]})
    assert ver3 == "consistente" and not itens3 and ruins3 == 1
    assert cd.validar(_par(), {"veredito": "sem_relacao", "itens": []})[0] == "sem_relacao"


def test_regra_da_tabela_velha_os_dois_lados():
    """Autópsia da M5 (13/11): fato ou pendência MAIS VELHOS que o documento não o
    acusam de contradizer; decisão e preferência continuam valendo."""
    from datetime import datetime, timezone

    manha = datetime(2026, 5, 14, 13, 42, tzinfo=timezone.utc)
    noite = datetime(2026, 5, 14, 23, 45, tzinfo=timezone.utc)
    # O caso AssemblyAI: pendência de manhã ("decisão segue pendente") × decisão
    # registrada no documento à noite → cai.
    assert cd.tabela_velha("contradiz", "open", manha, noite)
    assert cd.tabela_velha("contradiz", "fact", manha, noite.isoformat())
    # O caso Bruno: direção de copy do operador (decisão) × documento escrito
    # depois ainda com "terror figurativo" → fica.
    assert not cd.tabela_velha("contradiz", "decision", manha, noite)
    assert not cd.tabela_velha("contradiz", "preference", manha, noite)
    # Fato MAIS NOVO que o documento: fica. "Superado" nunca cai. Sem data: fica.
    assert not cd.tabela_velha("contradiz", "fact", noite, manha)
    assert not cd.tabela_velha("superado", "open", manha, noite)
    assert not cd.tabela_velha("contradiz", "open", manha, None)
    # Na validação: o item cai sem contar como falha do modelo.
    par = _par()
    par.doc_mtime = noite
    par.afirmacoes["A1"].update(kind="open", valid_from=manha)
    v, its, r = cd.validar(par, {"itens": [
        {"trecho": "T1", "afirmacao": "A1", "tipo": "contradiz", "citacao": "o texto do trecho um"}]})
    assert v == "consistente" and not its and r == 0
    par.afirmacoes["A1"]["kind"] = "decision"
    v, its, r = cd.validar(par, {"itens": [
        {"trecho": "T1", "afirmacao": "A1", "tipo": "contradiz", "citacao": "o texto do trecho um"}]})
    assert v == "contradiz_vigente" and len(its) == 1


def test_sem_alerta_nao_tem_selo():
    """Decisão de 13/11: o ✓ "em dia" saiu. Sem conflito encontrado, o texto diz
    que não é garantia."""
    linha = {"doc_id": 7, "verdict": "consistente", "n": 0, "itens": [],
             "checked_at": "2026-11-13 10:00:00+00:00", "itens_recusados": 2,
             "doc_mudou": False, "fatos_mudaram": False}
    nota = cd.notas(lambda s, p: [linha], [7])[7]
    assert "✓" not in nota and "sem conflito" not in nota
    assert "nenhum conflito encontrado" in nota and "não é garantia" in nota


def test_instrucao_trata_registro_historico_e_pergunta_antiga():
    """Recado de 13/11 18:40: o erro que sobrou na M5 era medição/retrato datado e
    pergunta de plano marcados como vencidos. A instrução diz as duas regras, com
    os exemplos reais, e mantém a fronteira: status "em aberto" que fechou é conflito."""
    p = cd.montar_prompt([cd.Par(apelido="P1", doc_id=1, sid="s", sha256="h", claims_ate=None,
                                 afirmacoes={}, trechos={}, bloco="(bloco)")])
    texto = " ".join(p.split())
    assert "REGISTRO HISTÓRICO NÃO É CONFLITO" in texto
    assert "~98 lotes" in texto and "R$ 27,81" in texto
    assert "PERGUNTA OU PROPOSTA REGISTRADA NÃO É SUPERADA" in texto
    assert "aprova a Fase 0?" in texto
    assert '"em aberto"' in texto and "é conflito se a tabela diz que ela fechou" in texto
    # a regra antiga do status dado como atual continua lá
    assert "Status: nada codado" in texto
    assert "Apelidos deste pedido: P1." in texto


def test_rotulo_do_resumo_e_texto_de_modelo_com_carimbo():
    a = dq.DocAchado(doc_id=1, root="lucien", rel_path="resumos/t/c.md", nature="resumo_lucien",
                     topic_slug=None, title="Resumo — Deploy", ext=".md", indexable=True,
                     status="presente", file_mtime=None,
                     resumo={"apurado_ate_seq": 4180, "created_at": "2026-11-03T12:00:00+00:00",
                             "novas": 3, "mudou": True})
    r = dq.rotulo(a)
    assert r.startswith("🧾 resumo do LUCIEN") and '"Deploy"' in r
    assert "apurado até #4180" in r and "ATRASADO: 3 mensagem(ns) depois" in r
    assert "afirmação mudou" in r and "texto de modelo" in r


def test_rotulo_do_documento_leva_a_conferencia():
    a = dq.DocAchado(doc_id=1, root="casa", rel_path="knowledge/x.md", nature="anotacao_agente",
                     topic_slug=None, title="x", ext=".md", indexable=True, status="presente",
                     file_mtime=None, conferencia="⚠ conferido em 03/11/2026: 1 trecho(s) superado(s)")
    assert "⚠ conferido" in dq.rotulo(a) and dq.rotulo(a).startswith("📝")


def test_busca_poe_o_resumo_em_linha_propria(monkeypatch):
    """Seis documentos e dois resumos acima do piso: os cinco documentos ficam,
    e os resumos saem à parte — nunca empurram documento para fora."""
    from bot.docs import indexer
    from bot.search import embedder

    linhas = []
    for i in range(1, 9):
        nat = "resumo_lucien" if i in (1, 2) else "anotacao_agente"
        linhas.append({"doc_id": i, "root": "casa", "rel_path": f"d{i}.md", "nature": nat,
                       "topic_slug": None, "title": f"d{i}", "ext": ".md", "indexable": True,
                       "status": "presente", "file_mtime": None, "anchor": None,
                       "body": "corpo", "cos": 0.9 - i * 0.01})
    monkeypatch.setattr(indexer, "indexer_enabled", lambda: True)
    monkeypatch.setattr(indexer, "pendencia", lambda db: {})
    monkeypatch.setattr(dq, "tabelas_existem", lambda db: True)
    monkeypatch.setattr(dq.q, "literais", lambda p: [])
    monkeypatch.setattr(dq.q, "radicais", lambda db, p: ({}, None, None))
    monkeypatch.setattr(dq, "_literal", lambda db, t, s: ([], []))
    monkeypatch.setattr(dq, "_palavra", lambda db, p, s: [])
    monkeypatch.setattr(dq, "_sentido", lambda db, v, s: linhas)
    monkeypatch.setattr(dq, "_anotar", lambda db, a, k: None)
    monkeypatch.setattr(embedder, "embed_um", lambda p: [0.0])
    monkeypatch.setenv("SUBJECT_SUMMARY_IN_SEARCH", "true")
    r = dq.buscar(object(), "pergunta", limite=5)
    assert [a.doc_id for a in r.achados] == [3, 4, 5, 6, 7]
    assert [a.doc_id for a in r.resumos] == [1, 2]
    monkeypatch.setenv("SUBJECT_SUMMARY_IN_SEARCH", "false")
    r = dq.buscar(object(), "pergunta", limite=5)
    assert [a.doc_id for a in r.achados] == [3, 4, 5, 6, 7] and r.resumos == []


# ── Banco ────────────────────────────────────────────────────────────────


class _SemCommit:
    def __init__(self, cx):
        self.cx, self.info = cx, cx.info
        cx.execute("SAVEPOINT teste")

    def cursor(self):
        return self.cx.cursor()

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
    monkeypatch.setenv("DOC_CHECK_ENABLED", "true")
    monkeypatch.setenv("DOC_SUBJECTS_ENABLED", "true")
    try:
        if not con.execute("SELECT to_regclass('doc_checks') IS NOT NULL AS ok").fetchone()["ok"]:
            pytest.skip("migration 017 não aplicada no banco de teste")
        yield _SemCommit(con)
    finally:
        con.rollback()
        con.close()


class Mundo:
    def __init__(self, cx):
        cur = cx.cursor()
        self.cx = cx
        sfx = uuid.uuid4().hex[:8]
        cur.execute("INSERT INTO topics (current_name) VALUES (%s) RETURNING id", (f"Dev {sfx}",))
        self.topic = str(cur.fetchone()["id"])
        cur.execute("INSERT INTO sessions (topic_id, status) VALUES (%s, 'active') RETURNING id",
                    (self.topic,))
        self.session = str(cur.fetchone()["id"])
        cur.execute("INSERT INTO lucien_subjects (title, slug, kind, opened_at, last_touched_at)"
                    " VALUES (%s, %s, 'tema', NOW(), NOW()) RETURNING id",
                    (f"Deploy {sfx}", "t-conf-" + sfx))
        self.sid = str(cur.fetchone()["id"])
        self.velha = self.afirmacao("Deploy é por rsync.", "superada")
        self.nova = self.afirmacao("Deploy é git, nunca rsync.", "vigente")
        cur.execute("UPDATE lucien_claims SET superseded_by = %s WHERE id = %s",
                    (self.nova, self.velha))
        self.texto = "# Plano\n\n## Passo 1\n\nCopiar com rsync para a produção.\n\n" \
                     "## Passo 2\n\nReiniciar o serviço."
        self.doc = self.documento(f"knowledge/conf-{sfx}.md", self.texto)
        cur.execute("INSERT INTO doc_subjects (doc_id, subject_id, origin) VALUES (%s, %s, 'ligador')",
                    (self.doc, self.sid))

    def afirmacao(self, texto, status):
        cur = self.cx.cursor()
        cur.execute("INSERT INTO messages (session_id, topic_id, role, content) VALUES"
                    " (%s, %s, 'user', %s) RETURNING id, seq", (self.session, self.topic, texto))
        m = cur.fetchone()
        cur.execute(
            "INSERT INTO lucien_claims (topic_id, subject, subject_slug, statement, kind, status,"
            " confidence, valid_from, valid_to, source_message_id, source_seq, created_by, subject_id)"
            " VALUES (%s, 'deploy', 'deploy', %s, 'decision', %s, 'alta', NOW() - interval '2 days',"
            " %s, %s, %s, 'lucien', %s) RETURNING id",
            (self.topic, texto, status, None if status == "vigente" else "now()",
             m["id"], m["seq"], self.sid))
        return str(cur.fetchone()["id"])

    def documento(self, rel, texto):
        from bot.docs import indexer

        cur = self.cx.cursor()
        cur.execute(
            "INSERT INTO doc_sources (root, rel_path, nature, title, ext, size_bytes, sha256,"
            " indexable, content) VALUES ('casa', %s, 'anotacao_agente', 'Plano', '.md', %s, %s,"
            " TRUE, %s) RETURNING id", (rel, len(texto), hashlib.sha256(texto.encode()).hexdigest(), texto))
        did = int(cur.fetchone()["id"])
        for i, (anc, corpo) in enumerate(indexer.trechos_com_ancora(texto)):
            cur.execute("INSERT INTO doc_chunks (doc_id, idx, anchor, body) VALUES (%s,%s,%s,%s)",
                        (did, i, anc, corpo))
        return did


def _pensador(registro=None):
    """Marca como SUPERADO o trecho que fala de rsync contra a afirmação superada,
    e tenta um item incoerente (superado → afirmação vigente), que tem de sair."""
    def pensar(prompt, system):
        if registro is not None:
            registro.append(prompt)
        out = {}
        for bloco in re.split(r"(?m)^=== ", prompt)[1:]:
            ap = re.match(r"\[(\w+)\]", bloco).group(1)
            afs = dict(re.findall(r"^(A\d+) \[([A-Z ]+)\]", bloco, re.M))
            sup = next(k for k, v in afs.items() if v != "VALE HOJE")
            vig = next(k for k, v in afs.items() if v == "VALE HOJE")
            tr = re.findall(r"^\[(T\d+)\][^\n]*\n([^\n]*)", bloco, re.M)
            t_rsync = next(t for t, corpo in tr if "rsync" in corpo or "rsync" in bloco)
            out[ap] = {"veredito": "tem_trecho_superado", "itens": [
                {"trecho": t_rsync, "afirmacao": sup, "tipo": "superado", "nota": "o plano usa rsync",
                 "citacao": "Copiar com rsync para a produção"},
                {"trecho": t_rsync, "afirmacao": vig, "tipo": "superado"}]}
        return json.dumps({"type": "result", "result": json.dumps({"conferencias": out})})
    return pensar


def _checks(cx, did):
    cur = cx.cursor()
    cur.execute("SELECT * FROM doc_checks WHERE doc_id = %s ORDER BY checked_at, id", (did,))
    return cur.fetchall()


def _na_fila(cx, w):
    return any(int(r["doc_id"]) == w.doc and str(r["subject_id"]) == w.sid for r in cd.pendentes(cx))


def test_conferir_validar_fila_e_desfazer(cx):
    w = Mundo(cx)
    assert _na_fila(cx, w)
    prompts = []
    r = cd.rodar(cx, kobe_home="/x", pensador=_pensador(prompts), log=lambda m: None)
    assert r.erro is None, r.erro
    p = next(x for x in prompts if "Deploy é por rsync." in x)
    assert "[SUPERADA] Deploy é por rsync." in p and "→ substituída por: Deploy é git" in p
    ks = _checks(cx, w.doc)
    assert len(ks) == 1 and ks[0]["verdict"] == "tem_trecho_superado"
    assert ks[0]["itens_recusados"] == 1 and ks[0]["itens"][0]["afirmacao"] == w.velha
    assert not _na_fila(cx, w)
    # O desfecho do documento nunca é tocado.
    cur = cx.cursor()
    cur.execute("SELECT COUNT(*) AS n FROM doc_producoes WHERE doc_id = %s", (w.doc,))
    assert cur.fetchone()["n"] == 0
    # Nota do rótulo.
    nota = cd.notas(lambda s, p: (cur.execute(s, p), cur.fetchall())[1], [w.doc])[w.doc]
    assert nota.startswith("⚠ conferido em") and "1 trecho(s) superado(s)" in nota
    assert f"kobe-docs conferencia {w.doc}" in nota
    # Documento muda → volta para a fila (e a nota diz que é de versão anterior).
    cur.execute("UPDATE doc_sources SET sha256 = 'outro' WHERE id = %s", (w.doc,))
    assert _na_fila(cx, w)
    nota = cd.notas(lambda s, p: (cur.execute(s, p), cur.fetchall())[1], [w.doc])[w.doc]
    assert "conferência anterior à última mudança" in nota
    r2 = cd.rodar(cx, kobe_home="/x", pensador=_pensador(), log=lambda m: None)
    assert len(_checks(cx, w.doc)) == 2
    d = cd.desfazer(cx, r2.run_id)
    assert d == {"tirados": 1, "devolvidos": 1}
    vig = [k for k in _checks(cx, w.doc) if k["status"] == "vigente"]
    assert len(vig) == 1 and str(vig[0]["run_id"]) == r.run_id


def test_afirmacao_que_se_move_reabre_o_par(cx):
    w = Mundo(cx)
    cd.rodar(cx, kobe_home="/x", pensador=_pensador(), log=lambda m: None)
    assert not _na_fila(cx, w)
    cx.cursor().execute("UPDATE lucien_claims SET updated_at = NOW() + interval '1 minute'"
                        " WHERE id = %s", (w.nova,))
    assert _na_fila(cx, w)


def test_resumo_e_autoria_ficam_fora_da_fila(cx):
    w = Mundo(cx)
    cx.cursor().execute("UPDATE doc_subjects SET origin = 'autoria' WHERE doc_id = %s", (w.doc,))
    assert not _na_fila(cx, w)


def test_exportar_importar_pelo_caminho_e_hash(cx):
    w = Mundo(cx)
    r = cd.rodar(cx, kobe_home="/x", pensador=_pensador(), log=lambda m: None)
    linhas = [l for l in cd.exportar(cx) if l["doc_id"] == w.doc]
    cd.desfazer(cx, r.run_id)
    from bot.lucien import store

    run = store.abrir_rodada(cx, mode="conferencia", topic_id=None, lote=None, model="importado")
    adulterada = [dict(linhas[0], doc_sha256="nao-e-este")]
    assert cd.importar(cx, adulterada, run_id=run)["sem_doc_ou_mudou"] == 1
    c = cd.importar(cx, json.loads(json.dumps(linhas, default=str)), run_id=run)
    assert c["gravados"] == 1 and c["itens_descartados"] == 0
    assert _checks(cx, w.doc)[-1]["verdict"] == "tem_trecho_superado"


def test_importar_aplica_a_regra_da_tabela_velha(cx):
    """O que veio do laboratório antes da regra passa por ela na importação."""
    w = Mundo(cx)
    r = cd.rodar(cx, kobe_home="/x", pensador=_pensador(), log=lambda m: None)
    linhas = [l for l in cd.exportar(cx) if l["doc_id"] == w.doc]
    cd.desfazer(cx, r.run_id)
    item = dict(linhas[0]["itens"][0], tipo="contradiz", afirmacao=w.nova)
    lab = json.loads(json.dumps([dict(linhas[0], itens=[item])], default=str))
    from bot.lucien import store

    cur = cx.cursor()
    cur.execute("UPDATE doc_sources SET file_mtime = NOW() WHERE id = %s", (w.doc,))
    # Pendência mais velha que o documento: cai.
    cur.execute("UPDATE lucien_claims SET kind = 'open' WHERE id = %s", (w.nova,))
    run = store.abrir_rodada(cx, mode="conferencia", topic_id=None, lote=None, model="importado")
    c = cd.importar(cx, lab, run_id=run)
    assert c["gravados"] == 1 and c["itens_tabela_velha"] == 1
    assert _checks(cx, w.doc)[-1]["verdict"] == "consistente"
    cd.desfazer(cx, run)
    # Decisão mais velha que o documento: fica.
    cur.execute("UPDATE lucien_claims SET kind = 'decision' WHERE id = %s", (w.nova,))
    run = store.abrir_rodada(cx, mode="conferencia", topic_id=None, lote=None, model="importado")
    c = cd.importar(cx, lab, run_id=run)
    assert c["itens_tabela_velha"] == 0
    assert _checks(cx, w.doc)[-1]["verdict"] == "contradiz_vigente"


def test_dossie_mostra_a_conferencia_no_documento_ligado(cx):
    from bot.lucien import dossie_assunto

    w = Mundo(cx)
    linhas, _ = dossie_assunto.documentos_ligados(cx, [w.sid])
    assert any("ainda não conferido contra a tabela de fatos" in l for l in linhas)
    cd.rodar(cx, kobe_home="/x", pensador=_pensador(), log=lambda m: None)
    linhas, _ = dossie_assunto.documentos_ligados(cx, [w.sid])
    assert any("⚠ conferido em" in l for l in linhas)


def test_referente_nao_muda_a_origem_e_aparece_no_dossie(cx):
    from bot.lucien import dossie_assunto, porta

    w = Mundo(cx)
    cur = cx.cursor()
    cur.execute("SELECT source_message_id, source_seq FROM lucien_claims WHERE id = %s", (w.nova,))
    antes = cur.fetchone()
    r = porta.ligar_referente(cx, w.nova, str(w.doc), trecho="Copiar com rsync")
    assert r["novo"] and r["doc_id"] == w.doc
    assert porta.ligar_referente(cx, w.nova, str(w.doc))["novo"] is False   # não duplica
    cur.execute("SELECT source_message_id, source_seq FROM lucien_claims WHERE id = %s", (w.nova,))
    assert cur.fetchone() == antes
    txt = "\n".join(dossie_assunto._vigentes(cx, w.sid))
    assert "sobre o documento `conf-" in txt and f"(doc {w.doc})" in txt
    with pytest.raises(porta.PortaRecusou):
        porta.ligar_referente(cx, w.nova, "nao-existe-nenhum-documento-assim.md")
    with pytest.raises(porta.PortaRecusou):
        porta.ligar_referente(cx, str(uuid.uuid4()), str(w.doc))


def test_conferencia_teto_para_e_erro_comum_pula(cx):
    w = Mundo(cx)

    def teto(prompt, system):
        raise RuntimeError("rate limit: 429 Too Many Requests")

    r = cd.rodar(cx, kobe_home="/x", pensador=teto, seguir=True, log=lambda m: None)
    assert r.limite and _na_fila(cx, w)

    def quebra(prompt, system):
        raise RuntimeError("json inválido")

    r2 = cd.rodar(cx, kobe_home="/x", pensador=quebra, seguir=True, log=lambda m: None)
    assert r2.erro is None and not r2.limite and r2.falhas and _na_fila(cx, w)
