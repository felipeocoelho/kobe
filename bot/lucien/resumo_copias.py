"""As duas cópias do resumo por assunto — numa direção só (Highlander v3, F7.3, D2).

A FONTE É A TABELA
------------------
`subject_summaries` é onde o resumo mora (estudo e decisão de 03/11). Daqui
saem duas cópias, SEMPRE da tabela para fora, nunca de volta:

1. **a linha no catálogo de documentos** (`doc_sources`, natureza
   `resumo_lucien`, raiz `lucien`) com os trechos (`doc_chunks`) e a ligação por
   AUTORIA ao assunto (`doc_subjects`). Gravada na MESMA transação que a linha
   da tabela — não tem como divergir. É por ela que o `kobe-remember` acha o
   resumo pelas mesmas três pernas de busca dos documentos, sem motor novo. O
   vetor sai pela fila de sempre do indexador (`embedding IS NULL`). A raiz
   `lucien` não é varrida pelo indexador, então ele nunca a marca "ausente";

2. **o arquivo de leitura** em `user-data/lucien/resumos/`, para o operador abrir
   no Explorer. Escrito depois de confirmar a transação. A pasta fica FORA das
   raízes indexadas: o índice nunca lê o arquivo. Edição à mão é sobrescrita na
   próxima sincronização — e CONTADA, nunca silenciosa. Nada aqui apaga, move ou
   renomeia arquivo: resumo desfeito vira um arquivo que diz "sem resumo
   vigente"; assunto aposentado ganha a linha que diz isso.

O caminho certo para corrigir um resumo é corrigir a causa — a afirmação
(`kobe-fato`) ou a marcação do assunto — e deixar o curador refazer.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger("kobe.lucien.resumo_copias")

RAIZ = "lucien"
PASTA = "resumos"
NATUREZA = "resumo_lucien"

CABECALHO = (
    "<!-- Gerado pelo LUCIEN a partir da tabela subject_summaries. NÃO EDITE: a "
    "edição à mão é sobrescrita na próxima sincronização. Para corrigir, corrija a "
    "afirmação (bot/bin/kobe-fato) ou a marcação do assunto, e o resumo é refeito. -->"
)


# ── Caminho ──────────────────────────────────────────────────────────────


def _info(cx, sid: str) -> Optional[dict]:
    cur = cx.cursor()
    cur.execute("SELECT s.id, s.title, s.slug, s.kind, s.status, p.slug AS pai_slug"
                "  FROM lucien_subjects s LEFT JOIN lucien_subjects p ON p.id = s.parent_id"
                " WHERE s.id = %s", (sid,))
    return cur.fetchone()


def rel_path(info: dict) -> str:
    """`resumos/<tema>/_tema.md` ou `resumos/<tema>/<conversa>.md` (relativo a
    `user-data/lucien/`). Conversa sem tema vai para `_sem-tema/`."""
    slug = info["slug"] or str(info["id"])
    if info["kind"] == "tema":
        return f"{PASTA}/{slug}/_tema.md"
    return f"{PASTA}/{info['pai_slug'] or '_sem-tema'}/{slug}.md"


def pasta_base(kobe_home) -> Path:
    return Path(kobe_home) / "user-data" / RAIZ


def caminho_relativo(cx, sid: str) -> Optional[str]:
    """Para mostrar ao operador: `user-data/lucien/resumos/...`."""
    i = _info(cx, sid)
    return f"user-data/{RAIZ}/{rel_path(i)}" if i else None


def caminho_absoluto(rel: str, kobe_home) -> Path:
    return pasta_base(kobe_home) / rel


# ── 1. O catálogo (mesma transação) ──────────────────────────────────────


def _doc_do_assunto(cur, sid: str) -> Optional[int]:
    cur.execute("SELECT s.id FROM doc_subjects d JOIN doc_sources s ON s.id = d.doc_id"
                " WHERE d.subject_id = %s AND d.origin = 'autoria' AND d.retired_at IS NULL"
                "   AND s.root = %s AND s.nature = %s", (sid, RAIZ, NATUREZA))
    r = cur.fetchone()
    return int(r["id"]) if r else None


def catalogar(cx, sid: str) -> Optional[int]:
    """Deixa o catálogo igual à tabela para este assunto: com resumo vigente, a
    linha do documento, os trechos (vetor pendente) e a ligação de autoria;
    sem resumo vigente, a linha sai (dado derivado; a cascata leva trechos e
    ligação). Não commita. Devolve o id do documento, ou None."""
    from bot.docs import indexer

    cur = cx.cursor()
    cur.execute("SELECT texto FROM subject_summaries WHERE subject_id = %s AND status = 'vigente'",
                (sid,))
    v = cur.fetchone()
    did = _doc_do_assunto(cur, sid)
    if not v:
        if did is not None:
            cur.execute("DELETE FROM doc_sources WHERE id = %s", (did,))
        return None
    info = _info(cx, sid)
    texto = v["texto"]
    sha = hashlib.sha256(texto.encode("utf-8")).hexdigest()
    rel = rel_path(info)
    titulo = f"Resumo — {info['title']}"
    if did is None:
        # O caminho é único no catálogo; se outro assunto ocupou (slug repetido
        # depois de renomear), o id do assunto desempata.
        cur.execute("SELECT 1 FROM doc_sources WHERE root = %s AND rel_path = %s", (RAIZ, rel))
        if cur.fetchone():
            rel = rel[:-3] + f"--{str(sid)[:8]}.md"
        cur.execute(
            "INSERT INTO doc_sources (root, rel_path, nature, topic_slug, title, ext, size_bytes,"
            " file_mtime, sha256, indexable, content, linked_sha256)"
            " VALUES (%s, %s, %s, NULL, %s, '.md', %s, NOW(), %s, TRUE, %s, %s) RETURNING id",
            (RAIZ, rel, NATUREZA, titulo, len(texto.encode("utf-8")), sha, texto, sha))
        did = int(cur.fetchone()["id"])
        cur.execute("INSERT INTO doc_subjects (doc_id, subject_id, origin, doc_sha256)"
                    " VALUES (%s, %s, 'autoria', %s)", (did, sid, sha))
    else:
        cur.execute("SELECT sha256, rel_path FROM doc_sources WHERE id = %s", (did,))
        atual = cur.fetchone()
        if atual["sha256"] == sha and atual["rel_path"] == rel:
            return did
        cur.execute("SELECT 1 FROM doc_sources WHERE root = %s AND rel_path = %s AND id <> %s",
                    (RAIZ, rel, did))
        if cur.fetchone():
            rel = rel[:-3] + f"--{str(sid)[:8]}.md"
        cur.execute(
            "UPDATE doc_sources SET rel_path = %s, title = %s, size_bytes = %s, file_mtime = NOW(),"
            " sha256 = %s, content = %s, linked_sha256 = %s, status = 'presente',"
            " last_seen_at = NOW(), updated_at = NOW() WHERE id = %s",
            (rel, titulo, len(texto.encode("utf-8")), sha, texto, sha, did))
        cur.execute("UPDATE doc_subjects SET doc_sha256 = %s WHERE doc_id = %s AND origin = 'autoria'",
                    (sha, did))
    cur.execute("DELETE FROM doc_chunks WHERE doc_id = %s", (did,))
    for i, (ancora, corpo) in enumerate(indexer.trechos_com_ancora(texto)):
        cur.execute("INSERT INTO doc_chunks (doc_id, idx, anchor, body) VALUES (%s, %s, %s, %s)",
                    (did, i, ancora or None, corpo))
    return did


# ── 2. O arquivo de leitura (depois do commit) ───────────────────────────


def conteudo_arquivo(texto: str, *, status_assunto: str) -> str:
    aviso = ""
    if status_assunto != "ativo":
        aviso = f"\n> Este assunto não está mais ativo (status: {status_assunto}).\n"
    return f"{CABECALHO}\n{aviso}\n{texto}\n"


SEM_VIGENTE = (f"{CABECALHO}\n\n# Sem resumo vigente\n\n"
               "_O resumo que estava aqui foi desfeito ou o assunto mudou de lugar. "
               "O texto antigo continua na tabela `subject_summaries`; a versão atual, se "
               "houver, está em outro arquivo desta pasta._\n")


def _escrever(p: Path, conteudo: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
    tmp.write_text(conteudo, encoding="utf-8")
    os.replace(tmp, p)       # troca atômica: quem lê nunca vê arquivo pela metade


def sincronizar_arquivos(cx, kobe_home) -> dict:
    """Pasta = tabela. Escreve o que falta, regrava o que difere (CONTA quantos
    diferiam — edição à mão, ou versão nova) e marca "sem resumo vigente" o
    arquivo que nenhum resumo vigente reclama. Nunca apaga, move ou renomeia."""
    base = pasta_base(kobe_home)
    cur = cx.cursor()
    cur.execute(
        "SELECT v.subject_id, v.texto, s.status, d.rel_path"
        "  FROM subject_summaries v JOIN lucien_subjects s ON s.id = v.subject_id"
        "  JOIN doc_subjects ds ON ds.subject_id = v.subject_id AND ds.origin = 'autoria'"
        "   AND ds.retired_at IS NULL"
        "  JOIN doc_sources d ON d.id = ds.doc_id AND d.root = %s AND d.nature = %s"
        " WHERE v.status = 'vigente'", (RAIZ, NATUREZA))
    cont = {"escritos": 0, "atualizados": 0, "editados_a_mao": 0, "iguais": 0, "sem_vigente": 0}
    esperados: set[Path] = set()
    for r in cur.fetchall():
        p = base / r["rel_path"]
        esperados.add(p)
        novo = conteudo_arquivo(r["texto"], status_assunto=r["status"])
        try:
            atual = p.read_text(encoding="utf-8") if p.exists() else None
        except OSError:
            atual = None
        if atual == novo:
            cont["iguais"] += 1
            continue
        _escrever(p, novo)
        if atual is None:
            cont["escritos"] += 1
        elif _era_versao_anterior(cx, r["subject_id"], atual):
            cont["atualizados"] += 1
        else:
            cont["editados_a_mao"] += 1
    pasta = base / PASTA
    if pasta.is_dir():
        for p in pasta.rglob("*.md"):
            if p in esperados or p.name.startswith("."):
                continue
            try:
                if p.read_text(encoding="utf-8") == SEM_VIGENTE:
                    continue
            except OSError:
                continue
            _escrever(p, SEM_VIGENTE)
            cont["sem_vigente"] += 1
    if cont["editados_a_mao"]:
        logger.warning("resumo: %d arquivo(s) de leitura tinham sido editados à mão e foram "
                       "regravados a partir da tabela", cont["editados_a_mao"])
    return cont


def _era_versao_anterior(cx, sid, atual: str) -> bool:
    """O arquivo que estava lá é uma versão que a TABELA escreveu (versão nova
    substituindo a velha) — ou alguém mexeu nele?"""
    cur = cx.cursor()
    cur.execute("SELECT v.texto, s.status FROM subject_summaries v JOIN lucien_subjects s"
                "    ON s.id = v.subject_id"
                " WHERE v.subject_id = %s AND v.status = 'substituido'", (sid,))
    for r in cur.fetchall():
        for st in ("ativo", r["status"]):
            if conteudo_arquivo(r["texto"], status_assunto=st) == atual:
                return True
    return atual == SEM_VIGENTE
