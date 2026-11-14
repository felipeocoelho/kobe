-- Migration 017 — o resumo por assunto, o documento conferido e o referente (2026-11-03)
--
-- Highlander v3, F7.3. Plano aprovado pelo operador em 03/11/2026 (~21h, "aprovo
-- todas as recomendações"), depois do estudo de armazenamento (D2).
--
-- ┌────────────────────────────────────────────────────────────────────────┐
-- │ ESTA MIGRATION NÃO É DESTRUTIVA.                                       │
-- │   CRIA três tabelas (`subject_summaries`, `doc_checks`,                │
-- │   `lucien_claim_referents`), ACRESCENTA contadores com default zero em │
-- │   `lucien_runs` e ALARGA duas restrições (o modo da rodada aceita três │
-- │   valores a mais; a natureza do documento aceita `resumo_lucien`) —    │
-- │   mesmo padrão da 012/013/016. Não apaga linha, coluna nem tabela, não │
-- │   altera linha existente, e `lucien_claims` NÃO muda de forma: a       │
-- │   origem de uma afirmação continua sendo uma mensagem                  │
-- │   (`source_message_id NOT NULL` fica como está). Reaplicá-la não faz   │
-- │   nada de novo.                                                        │
-- └────────────────────────────────────────────────────────────────────────┘
--
-- O RESUMO MORA AQUI, E POR QUÊ (D2, estudado e aprovado em 03/11)
-- ----------------------------------------------------------------
-- O resumo é CALCULADO a partir das mensagens, não escrito por alguém. Cada
-- frase cita o `#número` e traz um trecho literal que o código conferiu na
-- mensagem citada. Editar esse texto à mão quebraria a garantia (a citação
-- deixaria de bater) e se perderia na regeração. Por isso a FONTE é esta tabela,
-- com versão, carimbo e desfazer por rodada; dela saem, numa direção só:
--   - a linha no catálogo de documentos (natureza `resumo_lucien`, raiz
--     `lucien`), gravada na MESMA transação — é por ela que o resumo é achado
--     pela busca de palavra e de sentido, sem motor novo;
--   - um arquivo `.md` de LEITURA em `user-data/lucien/resumos/`, regravado a
--     partir daqui (edição à mão é sobrescrita e contada).
--
-- "ATRASADO" NÃO É COLUNA — É CONTA
-- ---------------------------------
-- O resumo guarda até onde foi apurado (`apurado_ate_seq`, a última mensagem que
-- ele viu; `claims_ate`, o último movimento de afirmação que ele viu). Se depois
-- disso entrou mensagem no assunto ou mudou uma afirmação, ele está atrasado —
-- e quem diz isso é uma consulta na hora da leitura, nunca uma coluna que
-- alguém precisa lembrar de atualizar.
--
-- O DOCUMENTO CONFERIDO NUNCA MUDA O DESFECHO
-- -------------------------------------------
-- `doc_checks` guarda o que um MODELO achou ao ler um documento junto das
-- afirmações do assunto: "este trecho foi superado", "este contradiz o que vale".
-- É rótulo de leitura. O desfecho de um plano (`doc_producoes.outcome`) continua
-- só por comando do operador com `#número` — esta tabela não tem como tocar nele.
--
-- O DOCUMENTO COMO REFERENTE (#4134/#4136)
-- ----------------------------------------
-- Quando o operador diz "concordo com o plano X", a origem da afirmação é a FALA
-- dele; o documento é o que estava na mesa. `lucien_claim_referents` registra
-- esse "sobre o quê", sem afrouxar a origem.
--
-- ROLLBACK
-- --------
-- `SUBJECT_SUMMARY_ENABLED=false` / `DOC_CHECK_ENABLED=false` param o curador e
-- tiram as seções do dossiê; `SUBJECT_SUMMARY_IN_SEARCH=false` tira o resumo do
-- `kobe-remember`. Uma rodada sai com `kobe-assunto desfazer-resumos <run>` ou
-- `kobe-docs desfazer-conferencia <run>`. As tabelas ficam inertes; sair de vez
-- seria uma migration de remoção, que não está prevista.

-- ============================================================================
-- subject_summaries — o resumo por assunto, uma linha por versão
-- ============================================================================

CREATE TABLE IF NOT EXISTS subject_summaries (
  id               UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
  subject_id       UUID NOT NULL REFERENCES lucien_subjects(id) ON DELETE CASCADE,
  version          INT NOT NULL,
  -- vigente: a que vale; substituido: veio outra depois; recusado: o modelo
  -- escreveu e o código recusou (mais da metade das frases sem citação que
  -- confere) — guardado para auditoria e para não repetir sem fim.
  status           TEXT NOT NULL DEFAULT 'vigente',
  apurado_ate_seq  BIGINT NOT NULL,
  claims_ate       TIMESTAMPTZ,
  -- As frases aceitas, cada uma com seção, texto, origens (`#número`) e o
  -- trecho literal conferido. É daqui que o texto é renderizado.
  body             JSONB NOT NULL,
  texto            TEXT NOT NULL,
  frases_aceitas   INT NOT NULL DEFAULT 0,
  frases_recusadas INT NOT NULL DEFAULT 0,
  -- As frases recusadas, com o motivo. Só auditoria; nunca são mostradas.
  recusas          JSONB,
  entrada_chars    INT,
  model            TEXT,
  run_id           UUID REFERENCES lucien_runs(id) ON DELETE SET NULL,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  replaced_at      TIMESTAMPTZ,
  replaced_run_id  UUID REFERENCES lucien_runs(id) ON DELETE SET NULL,

  CONSTRAINT subject_summaries_status_check
    CHECK (status IN ('vigente', 'substituido', 'recusado')),
  CONSTRAINT subject_summaries_substituido_check
    CHECK ((status = 'substituido') = (replaced_at IS NOT NULL))
);

-- Uma vigente por assunto — o banco recusa a segunda.
CREATE UNIQUE INDEX IF NOT EXISTS uq_subject_summaries_vigente
  ON subject_summaries(subject_id) WHERE status = 'vigente';
CREATE INDEX IF NOT EXISTS idx_subject_summaries_assunto
  ON subject_summaries(subject_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_subject_summaries_run
  ON subject_summaries(run_id);
CREATE INDEX IF NOT EXISTS idx_subject_summaries_replaced_run
  ON subject_summaries(replaced_run_id) WHERE replaced_run_id IS NOT NULL;

-- ============================================================================
-- doc_checks — o documento conferido contra a tabela de fatos
-- ============================================================================

CREATE TABLE IF NOT EXISTS doc_checks (
  id               UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
  doc_id           BIGINT NOT NULL REFERENCES doc_sources(id) ON DELETE CASCADE,
  subject_id       UUID NOT NULL REFERENCES lucien_subjects(id) ON DELETE CASCADE,
  -- A versão do documento lida. Se o arquivo mudou depois, a conferência é de
  -- uma versão velha e volta para a fila.
  doc_sha256       TEXT,
  verdict          TEXT NOT NULL,
  -- [{trecho, ancora, afirmacao (id), tipo: superado|contradiz, nota}]
  itens            JSONB NOT NULL DEFAULT '[]'::jsonb,
  itens_recusados  INT NOT NULL DEFAULT 0,
  -- O último movimento de afirmação da família do assunto que esta leitura viu.
  claims_ate       TIMESTAMPTZ,
  status           TEXT NOT NULL DEFAULT 'vigente',
  model            TEXT,
  run_id           UUID REFERENCES lucien_runs(id) ON DELETE SET NULL,
  checked_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  replaced_at      TIMESTAMPTZ,
  replaced_run_id  UUID REFERENCES lucien_runs(id) ON DELETE SET NULL,

  CONSTRAINT doc_checks_verdict_check
    CHECK (verdict IN ('consistente', 'tem_trecho_superado', 'contradiz_vigente', 'sem_relacao')),
  CONSTRAINT doc_checks_status_check
    CHECK (status IN ('vigente', 'substituido')),
  CONSTRAINT doc_checks_substituido_check
    CHECK ((status = 'substituido') = (replaced_at IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_doc_checks_vigente
  ON doc_checks(doc_id, subject_id) WHERE status = 'vigente';
CREATE INDEX IF NOT EXISTS idx_doc_checks_doc
  ON doc_checks(doc_id) WHERE status = 'vigente';
CREATE INDEX IF NOT EXISTS idx_doc_checks_run
  ON doc_checks(run_id);
CREATE INDEX IF NOT EXISTS idx_doc_checks_replaced_run
  ON doc_checks(replaced_run_id) WHERE replaced_run_id IS NOT NULL;

-- ============================================================================
-- lucien_claim_referents — o documento que estava na mesa
-- ============================================================================

CREATE TABLE IF NOT EXISTS lucien_claim_referents (
  id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
  claim_id    UUID NOT NULL REFERENCES lucien_claims(id) ON DELETE CASCADE,
  doc_id      BIGINT NOT NULL REFERENCES doc_sources(id) ON DELETE CASCADE,
  doc_sha256  TEXT,
  -- O trecho do documento a que a fala se refere, quando há um. Opcional.
  trecho      TEXT,
  created_by  TEXT NOT NULL DEFAULT 'operador',
  run_id      UUID REFERENCES lucien_runs(id) ON DELETE SET NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

  CONSTRAINT lucien_claim_referents_created_by_check
    CHECK (created_by IN ('operador', 'lucien')),
  UNIQUE (claim_id, doc_id)
);

CREATE INDEX IF NOT EXISTS idx_claim_referents_doc ON lucien_claim_referents(doc_id);

-- ============================================================================
-- doc_sources — a natureza `resumo_lucien`
-- ============================================================================
-- A linha do resumo no catálogo não tem arquivo varrido por trás: a raiz
-- `lucien` não é uma raiz do indexador, então ele nunca a marca "ausente".

ALTER TABLE doc_sources
  DROP CONSTRAINT IF EXISTS doc_sources_nature_check;
ALTER TABLE doc_sources
  ADD CONSTRAINT doc_sources_nature_check
  CHECK (nature IN ('artefato_sala', 'anotacao_agente', 'base_topico', 'material_operador',
                    'resumo_lucien'));

-- ============================================================================
-- lucien_runs — os modos `resumos`, `conferencia`, `ratificacao` e os contadores
-- ============================================================================
-- Mesmo motivo dos contadores da 012/016: a saída do modelo é VALIDADA pelo
-- código, e o quanto foi descartado só é auditável se estiver à vista.

ALTER TABLE lucien_runs ADD COLUMN IF NOT EXISTS summaries_written     INT NOT NULL DEFAULT 0;
ALTER TABLE lucien_runs ADD COLUMN IF NOT EXISTS summaries_refused     INT NOT NULL DEFAULT 0;
ALTER TABLE lucien_runs ADD COLUMN IF NOT EXISTS sentences_accepted    INT NOT NULL DEFAULT 0;
ALTER TABLE lucien_runs ADD COLUMN IF NOT EXISTS sentences_rejected    INT NOT NULL DEFAULT 0;
ALTER TABLE lucien_runs ADD COLUMN IF NOT EXISTS doc_checks_written    INT NOT NULL DEFAULT 0;
ALTER TABLE lucien_runs ADD COLUMN IF NOT EXISTS doc_check_items_rejected INT NOT NULL DEFAULT 0;

ALTER TABLE lucien_runs
  DROP CONSTRAINT IF EXISTS lucien_runs_mode_check;
ALTER TABLE lucien_runs
  ADD CONSTRAINT lucien_runs_mode_check
  CHECK (mode IN ('incremental', 'reconstruction', 'assuntos', 'marcacao', 'documentos',
                  'resumos', 'conferencia', 'ratificacao'));
