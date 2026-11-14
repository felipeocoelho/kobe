#!/usr/bin/env python3
"""F7.3 — a migration 017 é aditiva e não afrouxa a origem da afirmação.

Roda sem banco: lê o texto da migration.
"""

from __future__ import annotations

import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
MIGRATION = RAIZ / "infra" / "migrations" / "017_resumo_e_conferencia.sql"


def _sql() -> str:
    return "\n".join(l for l in MIGRATION.read_text().splitlines()
                     if not l.lstrip().startswith("--"))


def test_migration_017_e_aditiva():
    sql = _sql()
    assert not re.search(r"\bTRUNCATE\b|(?<!ON )\bDELETE\b", sql, re.I)
    drops = re.findall(r"DROP\s+\w+(?:\s+IF\s+EXISTS)?\s+\w+", sql, re.I)
    # Os únicos DROP são os alargamentos das duas restrições (padrão 012/013/016).
    assert sorted(drops) == ["DROP CONSTRAINT IF EXISTS doc_sources_nature_check",
                             "DROP CONSTRAINT IF EXISTS lucien_runs_mode_check"]
    for velho in ("'incremental'", "'reconstruction'", "'assuntos'", "'marcacao'",
                  "'documentos'", "'artefato_sala'", "'anotacao_agente'", "'base_topico'",
                  "'material_operador'"):
        assert velho in sql, velho
    for novo in ("'resumos'", "'conferencia'", "'ratificacao'", "'resumo_lucien'"):
        assert novo in sql, novo


def test_migration_017_nao_mexe_na_origem_da_afirmacao():
    sql = _sql()
    assert not re.search(r"ALTER\s+TABLE\s+lucien_claims\b", sql, re.I)
    assert "source_message_id" not in sql


def test_migration_017_e_idempotente_no_texto():
    sql = _sql()
    for cria in re.findall(r"CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)\s+(\S+\s+\S+\s+\S+)", sql, re.I):
        assert cria.upper().startswith("IF NOT EXISTS"), cria
    for col in re.findall(r"ADD\s+COLUMN\s+(\S+\s+\S+\s+\S+)", sql, re.I):
        assert col.upper().startswith("IF NOT EXISTS"), col
