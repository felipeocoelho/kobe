# Kobe

> Assistente pessoal IA self-hosted que conecta Telegram ↔ Claude Code numa VPS Linux.

Cada usuário cria seu próprio bot Telegram, instala o Kobe na sua VPS, e passa a conversar com o Claude por mensagens (texto ou áudio) com memória persistente segmentada por tópicos.

## Princípios

- **Inteligência mora no Claude, não no Python.** O bot é só um carteiro.
- **Agnóstico de operador.** Quem clona instala com configuração mínima própria.
- **Memória em camadas.** Identidade (Git), histórico (PostgreSQL), workspace (filesystem).

## Stack

- Python 3.11+ (bot)
- Claude Code CLI (`claude -p`)
- PostgreSQL 16+ (com `vector`, `uuid-ossp` e `pg_trgm`), acessado direto por psycopg
- Telegram Bot API
- Groq Whisper Large-v3 (transcrição)
- systemd `--user`

## Status

Em construção. Veja [SPEC.md](./SPEC.md) pro escopo completo e ordem de implementação.

## Estrutura

```
kobe/
├── bot/                       # Camada de transporte (Python)
├── user-data/                 # Dados do operador (gitignored, exceto .example)
│   ├── persona/SOUL.md        # Personalidade do agente (a partir de SOUL.md.example)
│   ├── identity/USER.md       # Quem é o operador (a partir de USER.md.example)
│   ├── identity/PREFERENCES.md# Preferências de comunicação
│   └── knowledge/             # Conhecimento curado pelo operador
├── plugins/                   # Plugins instalados (gitignored — cada plugin é repo próprio)
│   ├── public/<plugin>/
│   └── private/<plugin>/
├── projetos/                  # Workspace dinâmico (gitignored)
├── infra/                     # schema.sql, systemd template, install-plugin.sh
├── CLAUDE.md                  # Cérebro mestre do agente
└── SPEC.md                    # Especificação completa
```

### Instalando plugins

```bash
bash infra/install-plugin.sh <git-url-do-plugin>
systemctl --user restart kobe   # descoberta acontece no startup
```

Cada plugin é um repo Git separado com um `kobe-plugin.md` (manifest YAML) declarando `name`, `visibility` (public/private), `description`, `triggers` e opcionalmente um subagente em `claude/agents/<nome>.md`. O bot escaneia `plugins/` no startup, sincroniza os symlinks de subagentes em `.claude/agents/`, e injeta a lista de plugins no prompt — o agente decide quando usar.

Para escrever um plugin (incluindo como **prover/consumir capacidades** via Kobe Integrations, o broker que deixa plugins cooperarem sem se conhecer pelo nome), veja [`docs/plugins-autoria.md`](./docs/plugins-autoria.md). Contratos de capacidade ficam em [`docs/integrations/`](./docs/integrations/).

Tudo em `user-data/` é **do usuário** — fica fora do Git público. O instalador cria as cópias iniciais a partir dos `.example` distribuídos com o produto.

## Instalação

Antes de rodar o instalador, tenha em mãos:

1. **Bot Telegram** criado via [@BotFather](https://t.me/BotFather) — token salvo
2. **Supergrupo Telegram** com tópicos habilitados (você como admin)
3. **PostgreSQL 16+** no ar, e um usuário que possa criar banco nele. **Você não precisa criar o banco** — o instalador cria (com a codificação, a collation e o fuso corretos) e aplica o schema. As extensões `vector`, `uuid-ossp` e `pg_trgm` precisam estar disponíveis (Debian/Ubuntu: `apt install postgresql-<versão>-pgvector`). Escolha um nome pro banco e monte a `DATABASE_URL` — você não roda SQL à mão
4. **Conta Groq** com API key ([console.groq.com](https://console.groq.com))
5. **Claude Code** instalado e autenticado ([docs](https://docs.claude.com/en/docs/claude-code/setup))
6. **Chave da OpenAI** (`OPENAI_API_KEY`) — é ela que gera os vetores da busca por sentido do `kobe-remember` (conversa e documentos). Custo típico: centavos. Sem ela, a busca por sentido fica fora e o comando diz isso em toda saída; a busca por palavra continua

Depois:

```bash
git clone https://github.com/felipeocoelho/kobe.git
cd kobe
./install.sh
```

O instalador é guiado, idempotente, em texto puro, e instala como `systemd --user` (sem precisar root pra rodar o serviço). Veja [SPEC.md §7](./SPEC.md) pra detalhes do fluxo.

### Desinstalar

```bash
bash ~/kobe/uninstall.sh
```

(Ajuste o path se você customizou onde o Kobe foi instalado.)

Remove só o que o instalador criou (diretório + unit do systemd). Não toca em Claude Code, no banco, no Telegram nem nas dependências do sistema. Oferece backup do `.env` antes de apagar.

### Modo dev (sem instalar como serviço)

```bash
cd kobe
cp .env.example .env  # preencha as variáveis
./dev-run.sh          # roda em foreground, logs no terminal
```

## Operação

Comandos do dia-a-dia depois de instalado:

```bash
# Status / logs
systemctl --user status kobe
journalctl --user -u kobe -f                    # follow live
journalctl --user -u kobe --since "1 hour ago"  # janela específica

# Reiniciar (necessário ao mudar o .env)
systemctl --user restart kobe

# Parar / iniciar
systemctl --user stop kobe
systemctl --user start kobe
```

Cada chamada do Claude emite uma linha de métricas no journal:

```
INFO kobe.handler: claude_run status=ok elapsed=12.4s prompt_len=3128
                   history_msgs=18 tool_calls=4 reply_len=812
```

`status` é `ok`, `timeout`, `not_found`, `exit_<N>` ou `error`. Útil pra grep rápido (`journalctl --user -u kobe | grep claude_run`).

### Comandos no chat

- `/nova` — arquiva a sessão ativa do tópico e abre uma nova (memória recente zera).
- `/contexto` — mostra um resumo da memória ativa.
- `/salvar <título>` — consolida a sessão num artefato pesquisável.
- `/retomar <termo>` — busca em artefatos salvos.
- `/handoff` — registra o estado do trabalho corrente pra outra instância retomar.
- `/alerta_lista`, `/alerta_pausar <id>`, `/alerta_retomar <id>`, `/alerta_apagar <id>` — gestão de alertas proativos (criar é conversando, não tem slash).

**Sala de missão** (turno longo de raciocínio numa janela tmux visível) abre por
**linguagem natural** — *"abre uma missão sobre X"* — e não tem comando slash. Veja
[`docs/mission-control.md`](./docs/mission-control.md).

### Helpers de runtime (`bot/bin/`)

Primitivas CORE que o agente (e plugins) usam durante a execução:

- `kobe-notify "<texto>"` — manda texto pro chat ativo (sinal de vida em tarefas longas). Aceita `--topic "<nome>"` pra endereçar um tópico pelo nome (resolve pela tabela `topics`) — útil em salas de código detached, que nascem sem `KOBE_CHAT_ID`.
- `kobe-attach <path> [caption]` — envia arquivo como documento no Telegram. Também aceita `--topic "<nome>"`.
- `kobe-alerta` — helper de alertas proativos (criar/confirmar/dispensar).
- `kobe-revisao` — aplica a resposta do operador à **revisão da memória** (ver abaixo).
- `kobe-assunto ver "<assunto>"` — o **dossiê de um assunto**: o que vale hoje, o que
  mudou e onde se conversou, com a origem de cada linha. É o "retoma o assunto X"
  (ver abaixo).

### Revisão da memória (ligada por padrão)

Toda **segunda às 9h** (horário de Brasília) o bot manda, por iniciativa própria,
**uma** mensagem no seu privado com ele: o que o curador da memória (LUCIEN)
deduziu da conversa na semana — *"confere pra mim?"* — e as pendências abertas há
muito tempo — *"alguma já morreu?"*. Você responde solto, texto ou áudio (*"o 3 tá
errado"*, *"a 12 eu já entreguei"*); o agente corrige e mostra como ficou. Se não
responder, nada muda e ninguém cobra. Nada é apagado: toda correção se desfaz.

Para não receber: `LUCIEN_REVIEW_ENABLED=false` no `.env` e reinicie o bot e o
Keyko. Horário e tetos: ver o bloco "A REVISÃO DA MEMÓRIA" no `.env.example`.

### O assunto como unidade

Cada afirmação da memória pertence (ou não) a um **assunto** — o que, num app de
chat, seria uma thread: uma conversa sobre uma coisa, do tamanho de um documento.
A lista é única para todos os tópicos e plana. O curador reusa os assuntos que
existem em vez de criar um por afirmação, e uma trava no código impede duplicata.
Pedir *"retoma o assunto X"* faz o agente rodar `kobe-assunto ver "X"`. Assuntos que
viraram tópico, ou que ficaram com uma afirmação só, aparecem na revisão de segunda
para você decidir. Numa instalação que já tinha memória, o passado é agrupado uma
vez com `kobe-assunto agrupar` (chamadas de modelo pela assinatura; desfaz com
`kobe-assunto desfazer-agrupamento <run_id>`). Desligar: `LUCIEN_ASSUNTOS_ENABLED=false`.

### Documentos alcançáveis pela busca

O `kobe-remember` também procura nos **documentos**: planos das salas, a base de
anotações do agente, a base de cada tópico e o material que você sobe nos tópicos.
A regra é geral — vale para todo tópico, inclusive os que você criar depois — e nada
disto vai para o prompt: o caminho é a busca. Cada resultado vem rotulado pelo que
o documento é (um plano de sala sai com o **desfecho**: aprovado, recusado, superado
ou desconhecido). Só `.md`/`.txt` têm o conteúdo lido; PDF, Word e imagem são
achados pelo nome. `kobe-docs status` mostra o índice; `kobe-docs desfecho` registra
o desfecho de um plano com o número da sua fala. Desligar: `DOC_INDEX_ENABLED=false`.

### Resumo por assunto e documento conferido

O curador escreve, em segundo plano, um **resumo** de cada conversa e de cada tema,
em que cada frase cita o `#número` da mensagem de onde veio. O código confere um
trecho literal de cada frase na mensagem citada, e a frase que não confere sai. O
resumo leva o carimbo *"apurado até #N"*: se entrou mensagem depois, ou mudou uma
afirmação, ele aparece **atrasado** e é refeito quando a conversa assenta. Ele abre o
*"retoma o assunto"*, aparece no `kobe-remember` rotulado como texto de modelo, e tem
uma cópia de leitura em `user-data/lucien/resumos/`. Essa cópia não deve ser editada,
porque é regravada da tabela: para corrigir um resumo, corrija a afirmação.

O curador também **confere os documentos** ligados a um assunto contra a tabela de
fatos e marca o trecho que ficou para trás ou que contradiz o que vale hoje. O rótulo
do documento passa a dizer isso. A conferência nunca muda o desfecho de um plano.
Só existe o alerta ⚠. Documento sem conflito encontrado **não ganha selo de "em dia"**,
porque não marcar nada não prova que ele vale hoje. Um fato ou uma pendência da tabela
mais velhos que o documento não o acusam de contradizer: o documento mais novo pode ser
justamente quem registrou o que a tabela não pegou. Decisão e preferência do operador
continuam valendo contra documento novo.

- **Carga inicial:** numa instalação que já tem histórico, rode `kobe-assunto resumir --carga --por-hora 20` e `kobe-docs conferir --por-hora 20`. As chamadas usam a cota da assinatura.
- **Desfazer:** `kobe-assunto desfazer-resumos <run>` e `kobe-docs desfazer-conferencia <run>`.
- **Desligar:** `SUBJECT_SUMMARY_ENABLED=false` e `DOC_CHECK_ENABLED=false`. Para tirar o resumo só do `kobe-remember`, `SUBJECT_SUMMARY_IN_SEARCH=false`.

## Keyko — o daemon de despertar por gatilho

**Keyko** é o daemon (`systemd --user`) que acorda o agente por gatilho, sem depender
de você mandar mensagem. Nome em homenagem a um pastor alemão do operador. Foi pensado
**genérico** desde o início: cada capacidade que precisa "acordar sozinha" conecta nele
criando uma `Source` — hoje quem está registrada é a de **alertas proativos** ("me
lembra toda terça de X").

Não há dependência dura do `kobe.service`: bot caindo não para o Keyko, e vice-versa.

### Instalar o Keyko

```bash
# Templating do unit
SERVICE_DIR="$HOME/.config/systemd/user"
mkdir -p "$SERVICE_DIR"
sed "s|{{KOBE_HOME}}|$HOME/kobe|g" \
  "$HOME/kobe/infra/systemd/keyko.service" \
  > "$SERVICE_DIR/keyko.service"
systemctl --user daemon-reload
systemctl --user enable --now keyko
systemctl --user status keyko --no-pager
```

> **Nota histórica (2026-08-25).** A primeira `Source` do Keyko foi o **Sistema de
> Missões v0.13** — um orquestrador que quebrava o pedido em subtarefas paralelas e
> mantinha um painel vivo no Telegram, acionado por `/missao`, `/missao_status`,
> `/missao_abortar` e `/missao_lista`. Ele foi **aposentado** (última atividade real em
> 09/06/2026) e os quatro comandos não existem mais. **Não confundir com as salas de
> missão do Mission Control**, que estão vivas, são abertas por linguagem natural e não
> têm slash command.

## Troubleshooting

### Bot responde "Tive um problema te respondendo agora" ou "Estourei o tempo limite"

Timeout do Claude CLI. Padrão é 300s. Em tarefas pesadas (Claude lendo arquivos, rodando comandos) pode estourar. Solução:

```bash
# No ~/kobe/.env
CLAUDE_TIMEOUT_SECONDS=900    # 15 min
```

Depois `systemctl --user restart kobe`. **O serviço NÃO recarrega o `.env` sozinho** — sem o restart o valor antigo continua em memória.

### "O CLI do Claude não está disponível pro serviço"

`systemd --user` sobe com PATH mínimo que pode não incluir `~/.local/bin` (onde o Claude Code é instalado). O template `infra/kobe.service.template` já força um PATH explícito; se você customizou a unit, garanta:

```ini
Environment=PATH=%h/.local/bin:%h/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
```

### Bot recebe mensagem mas não responde nada (nem erro)

Quase sempre é autorização. Confere `TELEGRAM_ALLOWED_USER_IDS` no `.env` — usuários não-listados são ignorados silenciosamente (por segurança). Pega seu user ID com [@userinfobot](https://t.me/userinfobot).

### Áudio não transcreve

Confere `GROQ_API_KEY` no `.env`. Groq valida extensão case-sensitive — o bot já força lowercase, mas se você mexeu no `transcribe.py`, mantém o cuidado. Voice notes do Telegram viram `.ogg`, áudios anexados mantêm a extensão original.

### Datas do tipo "amanhã" sendo interpretadas como passado

Já corrigido na v0.2 — o prompt agora injeta `America/Sao_Paulo` explícito. Se persistir, confirma que você está em v0.2+ (`git -C ~/kobe log --oneline -1`).

### Personalizar a alma do agente / dados pessoais

A partir da v0.5 todos os arquivos de identidade ficam em `user-data/` e são gitignored (não vão pro repo público). Edite à vontade:

```bash
# personalidade do agente
$EDITOR ~/kobe/user-data/persona/SOUL.md

# quem é você
$EDITOR ~/kobe/user-data/identity/USER.md

# preferências de comunicação
$EDITOR ~/kobe/user-data/identity/PREFERENCES.md
```

Após editar, `systemctl --user restart kobe` (o `.env` e o filesystem só são relidos no restart pra alguns paths).

## Licença

[MIT](./LICENSE)
