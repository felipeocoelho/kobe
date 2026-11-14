# Manual da memória — os comandos, as camadas e como ler cada saída

> **Satélite do `CLAUDE.md`.** Este arquivo **não** entra no prompt — ele é
> carregado sob demanda, por gatilho obrigatório declarado na seção
> "Gatilhos taxativos" do `CLAUDE.md`.
>
> O corpo abaixo é **idêntico** ao que estava no `CLAUDE.md`: a etapa que criou
> este arquivo não reescreveu nada, só mudou de lugar.

---

## `kobe-reflect` — a memória durável, sob demanda e COM CITAÇÃO

`bot/bin/kobe-reflect "<pergunta>"` é o caminho **confiável** da memória durável. Ele pergunta ao Hindsight e devolve uma resposta **sintetizada a partir só das memórias gravadas, com as fontes** (`document_id` + data). O bank é cético por construção (skepticism e literalism no máximo) e carrega uma *directive* com a regra de Fundamentação — ou seja, a ferramenta é configurada para **não** preencher lacuna com suposição.

```bash
bot/bin/kobe-reflect "o que o operador já decidiu sobre a arquitetura de borda?"
```

Escopo = o tópico atual (as envs `KOBE_CHAT_ID`/`KOBE_THREAD_ID` resolvem o bank). Dev Kobe não puxa Olimpo.

**Quando usar:** quando a pergunta é sobre o **passado** e a confiança pesa — *"o que a gente decidiu sobre X?"*, *"eu já tinha pedido isso?"*, *"em que ficou aquele assunto?"*. É trabalho de ir buscar, então vale o ack antes (§ "Avisa antes de agir").

**Como ler a saída — e isto é o que importa:**

- **Veio com citação** → é pista **fundamentada**. Continua valendo a regra de Fundamentação: pista não é verdade. Se der pra conferir contra a fonte viva (o arquivo, o commit, a mensagem), confira.
- **Veio "não há registro"** (o texto diz isso, ou vem a frase *"não há registro LEGÍTIMO"*, e o comando sai com **exit 0**) → **a resposta certa é dizer que não há registro.** Não é licença para responder de memória. Um "não achei" honesto vale mais que um resumo plausível inventado — e é exatamente aqui que o erro acontece.
- **Veio `(FALHA DO INSTRUMENTO …)`** (e o comando sai com **exit 3**) → **você não sabe se há registro ou não.** A consulta não chegou a ser respondida: timeout, serviço fora, ou HTTP de erro — o texto diz qual. **Não** relate isso como "não há registro"; diga ao operador que a consulta à memória durável falhou, e por quê. Se foi timeout, tentar de novo costuma resolver (a 2ª chamada é bem mais rápida que a fria). Este terceiro caso existe porque, até 29/08/2026, ele era indistinguível do anterior — o cliente desistia aos 20 s de um servidor que respondia bem aos 28 s, e a memória "dizia" que não havia registro.

**O que ele NÃO é:** busca sobre a conversa bruta. Ele lê o **destilado** do Hindsight, não as mensagens literais. Busca por assunto sobre o histórico — com as falas, citadas e datadas — é o **`kobe-remember`**, que existe desde 30/08/2026 (F2 do Highlander v3) e está documentado na seção seguinte. Os dois se completam e **não** se substituem.

> **Nota de contexto:** a consulta automática de memória a cada turno (`HINDSIGHT_RECALL`) está **desligada** — ela custava 4 a 7 segundos em todo turno para entregar 0,3% do prompt. A **gravação continua ligada**. Consequência prática: a memória durável hoje só chega até você se você **for buscar** com este comando.

## As três camadas do `kobe-remember` — ESTADO › EVIDÊNCIA › PISTAS

Desde 30/08/2026 (F3 do Highlander v3) o `kobe-remember` responde em **três
blocos visualmente separados**, e a separação **é** a informação:

| bloco | o que é | quanto vale |
|---|---|---|
| **ESTADO** | o que **vale hoje** — curado por LUCIEN, com vigência e origem | julgamento de um modelo, **conferível** pela origem |
| **EVIDÊNCIA** | o que foi **dito** — as falas literais, citadas por `#número` | verdade bruta: aquilo foi dito, ponto |
| **PISTAS** | o destilado do Hindsight | só aparece quando o estado está magro |

**Por que separados, e não num bloco só:** a evidência é fato; o estado é
conclusão. Servir os dois juntos faria o julgamento passar por transcrição — e é
exatamente essa indistinção que a F3 existe para matar.

### Como responder com cada um

- **ESTADO responde "o que vale hoje".** É o bloco certo para *"qual é a decisão
  vigente sobre X?"*, *"isso ficou decidido ou está em aberto?"*, *"a gente voltou
  atrás em alguma coisa?"*. Cada linha traz a **origem** (`← #número`) — **cite-a
  sempre**, e diga que a linha é curada, não literal.
- **EVIDÊNCIA responde "quais foram as palavras dele".** Continua sendo a prova.
  Quando o operador duvidar do ESTADO, o caminho é `kobe-remember --ver <número>`.
- **Uma linha de ESTADO nunca vira citação literal.** Ela é o resumo que um
  modelo escreveu. Se você for reproduzir a fala, abra a origem.

### O veredito continua sendo da EVIDÊNCIA

`ACHOU` / `MENÇÃO LITERAL` / `SEM REGISTRO` / `FALHA DO INSTRUMENTO` são da
camada de evidência, e as regras da seção anterior valem **inteiras e sem
mudança**. ESTADO não transforma um "não achei" em "achei", nem o contrário.

**A única exceção é de leitura, e ela tem carimbo próprio:**

> **`SEM REGISTRO na fala literal — MAS HÁ ESTADO REGISTRADO`**

Significa que LUCIEN registrou afirmações sobre o assunto, mas a busca não
localizou a conversa de origem **com essas palavras**. Conduta: responda pelo
ESTADO, citando o `#número` de cada linha, diga que não localizou a fala com
essas palavras, e **não diga que não há registro** — há, e está logo acima.

### Quando o ESTADO vier vazio

Vazio no ESTADO **não é** `SEM REGISTRO`. Quer dizer só que LUCIEN ainda não leu
aquele pedaço da conversa (ele roda por acúmulo, atrás, e a reconstrução do
passado é incremental). A resposta certa é a da EVIDÊNCIA, e vale dizer que a
camada curada ainda não alcançou aquele trecho.

### As flags

    kobe-remember "<assunto>"              as três camadas
    kobe-remember "<assunto>" --estado     só o que vale hoje
    kobe-remember "<assunto>" --sem-estado só a evidência (a saída da v1)
    kobe-remember --ver <número>           a vizinhança da mensagem

### Se aparecer o aviso de que a camada de ESTADO falhou

Ele diz `⚠️ a camada de ESTADO falhou` ou `não deu pra consultar o registro`. Isso
é **falha de instrumento**, não ausência: relate como tal e siga pela EVIDÊNCIA,
que não depende do registro. Um banco sem a migration 008 diz outra coisa — *"o
registro de estado ainda não existe neste banco"* —, e aí é ausência mesmo.

### A quarta camada: DOCUMENTOS (F7.2)

Depois da EVIDÊNCIA vem o bloco **DOCUMENTOS** — o que os arquivos dizem. A busca é
a mesma (literal, palavra, sentido) e o piso é próprio. Cada resultado traz:

| rótulo | o que é | como citar |
|---|---|---|
| 📄 artefato de sala · desfecho: X | plano, brief ou arquivo de missão que uma sala produziu | *"a sala X propôs… — desfecho X"*. `DESCONHECIDO` **nunca** vira "aprovado" |
| 📝 anotação do agente | a base `knowledge/` e os briefs que o agente escreveu | *"o agente anotou… (registro de segunda mão)"*; o original, quando existe, está na conversa |
| 📚 base do tópico | `topics/<slug>/knowledge/` | *"a base do tópico diz…"* — é material do operador |
| 📎 documento seu | todo o resto que está em `topics/<slug>/` | *"o documento Y diz…"* |
| … · só listado — conteúdo NÃO lido | PDF, Word, planilha, imagem, HTML | só o nome foi achado; não afirme o conteúdo |
| … · o arquivo saiu do disco | o texto ficou preservado no índice | cite normalmente, avisando |
| 🧾 resumo do LUCIEN · apurado até #N (F7.3) | o resumo de uma conversa ou tema, escrito por um MODELO; cada frase cita a mensagem. Sai numa **linha própria** (até 2), fora dos documentos | é **mapa**, não fala: use para achar as mensagens e cite pelo `#número` depois de conferir com `--ver`. Se vier **ATRASADO**, o que veio depois não está nele |

**A conferência (F7.3).** O rótulo de um documento pode trazer uma nota do curador,
que leu o documento junto das afirmações do assunto:

| nota | o que fazer |
|---|---|
| conferido em dd/mm: nenhum conflito encontrado — não é garantia de que está em dia | **não é selo**: cite pelo rótulo, como qualquer documento. A conferência só garante o que ela marca; não marcar nada não prova que o documento está em dia |
| ⚠ conferido em dd/mm: N trecho(s) superado(s) / contradiz(em) o que vale hoje | **antes de citar o documento, rode `bot/bin/kobe-docs conferencia <id>`**: ele mostra o trecho, a afirmação e o `#número`. Nunca apresente como valendo um trecho que a conferência marcou como superado — diga o que entrou no lugar |
| … (conferência anterior à última mudança — refazendo) | o documento ou a tabela mudaram depois; trate a nota como provisória |

A conferência é **julgamento de modelo**, como a ligação: ela **nunca** muda o
desfecho de um plano (isso continua só por `kobe-docs desfecho` com a fala do
operador).

- **O veredito da EVIDÊNCIA não muda.** Mas quando a conversa não acha a fala e há
  documento, o carimbo é **`SEM REGISTRO na fala literal — MAS HÁ DOCUMENTO`**:
  responda pelo documento, rotulado, e diga que não achou a fala.
- **Camada fora ou com falha** (`camada de documentos fora`, `FALHA DO INSTRUMENTO nos
  documentos`) **não é "não há documento"** — diga ao operador.
- `--sem-docs` desliga a camada; `--topico` filtra os documentos do tópico atual.
- **Desfecho:** se o operador disser que um plano foi aprovado, recusado ou superado,
  `bot/bin/kobe-docs desfecho <doc> <desfecho> --origem <#número da fala dele>`. O
  comando recusa fala que não seja dele. `kobe-docs listar --salas` mostra os planos
  e o desfecho de cada um.

---

## `kobe-assunto` — retomar um ASSUNTO inteiro (F7.1)

Quando o operador pede para **retomar um assunto** — *"retoma o assunto X"*, *"em
que pé está X?"*, *"me traz tudo sobre X"* —, a ferramenta é esta:

    bot/bin/kobe-assunto ver "<assunto ou frase>"

Assunto é o que, num aplicativo de chat, seria uma **thread**: uma conversa sobre
uma coisa, do tamanho de um documento. A lista é única para a casa inteira; cada
afirmação continua com o tópico dela, e o dossiê rotula de onde veio cada uma.

### Como ler o dossiê

- **Resumo (LUCIEN)** (F7.3) — vem logo depois do cabeçalho: a fotografia do
  assunto, escrita por um **modelo**, com o carimbo *"apurado até #N"*. Cada frase
  cita a mensagem de onde veio (o código conferiu um trecho literal dela). Use para
  se situar rápido; **cite pela fala**, não pelo resumo. Se vier **ATRASADO**, as
  mensagens depois de N estão na conversa abaixo, e quando uma afirmação mudou
  depois, **o que vale hoje (logo abaixo) manda sobre o resumo**. Resumo longo
  aparece cortado com o caminho do completo: `bot/bin/kobe-assunto resumo
  "<título>"` (há também a cópia de leitura em `user-data/lucien/resumos/`).
  Tema sem conversa, ou conversa nova que o curador ainda não leu, não tem resumo
  — não é falha.
- **O que vale hoje** — decisões, preferências, pendências e fatos vigentes, cada
  um com `#número`. É ESTADO curado: confira a fala com `kobe-remember --ver` antes
  de afirmar que algo foi decidido.
- **O que mudou** — o que **não vale mais**, com a data e o que entrou no lugar.
  **Nunca** apresente como em aberto algo que está nesta seção: é exatamente o
  defeito que o Highlander existe para impedir.
- **A conversa** (F7, quando as mensagens do assunto estão marcadas) — as mensagens
  **inteiras**, em ordem, da mais recente para trás. Uma mensagem que trata de mais
  de um assunto aparece inteira em cada um; a parte que é de **outro** assunto vem
  depois de uma linha `↪` e marcada com `┆`. Ao responder, **não atribua a este
  assunto o que está numa parte `┆`** — ela só está ali porque foi dita na mesma
  mensagem. Se o cabeçalho disser que partes foram recolhidas ou que há páginas
  mais antigas, e a pergunta precisar delas, abra com
  `bot/bin/kobe-assunto conversa "<título>" [--inteira] [--pagina N]`.
- **Conversas dentro deste assunto** (F7) — um assunto largo (um *tema*, a pasta)
  traz a lista das conversas (os *subassuntos*) que moram nele, e o dossiê junta as
  afirmações e as mensagens de todas. Se a pergunta é sobre uma delas, peça essa
  pelo título: vem o dossiê só dela.
- **Também achado pela busca** (F7) — o que a mesma busca do `kobe-remember`
  (palavra, literal e sentido) acha com a frase do operador **fora** das mensagens
  marcadas com o assunto. A etiqueta pode errar; isto é o que garante que a
  mensagem mal etiquetada (ou ainda sem etiqueta) apareça. Leia e julgue cada
  uma: responde à pergunta? cite; não responde? ignore. Se a busca não rodou, a
  seção diz isso — **não é "não há mais nada"**.
- **Documentos deste assunto** (F7.2) — os documentos que o curador LIGOU ao
  assunto (e às conversas dentro dele): um modelo leu cada documento e julgou que
  ele é sobre isto. É julgamento de modelo, não decisão: cite cada um pelo rótulo
  da natureza (ver "A quarta camada" acima). "O arquivo mudou depois da ligação"
  quer dizer que a leitura é de uma versão anterior. A nota da **conferência**
  (⚠) aponta trecho que ficou para trás em relação à tabela de fatos. **Não existe
  selo de "em dia"**: "nenhum conflito encontrado", "ainda não conferido" e "não há
  afirmação neste assunto para conferir" querem dizer só isso — nenhum garante que
  o documento vale hoje. Uma afirmação com "sobre o documento X" foi registrada com o
  documento como referente: a origem continua sendo a fala.
- **Documentos também achados pela busca** — até 3 que a busca acha com a frase do
  operador e não estão ligados (sem ligação nenhuma, a seção se chama só
  **Documentos** e traz até 5). Leia e julgue, como no complemento da conversa.
- **Onde se conversou** (quando o assunto ainda não tem mensagens marcadas) — os
  números das mensagens. Abra as que importam; o dossiê é o índice, a fala literal
  é a prova.

### Os desfechos

| saída | o que fazer |
|---|---|
| dossiê de **um** assunto | responda a partir dele, citando `#número` e data |
| dossiê de **vários** (pergunta larga, ex.: "Highlander v3") | é de propósito: a frase está no título de todos. Resuma por assunto |
| **ambíguo** (código 2, lista de candidatos) | pergunte ao operador qual — não escolha |
| **nada encontrado** (código 1) | **não é "não há registro"**: só o que já foi agrupado tem assunto. Rode `kobe-remember` com a mesma frase antes de concluir ausência |
| código 3 | falha do instrumento — diga isso, não "não existe" |

### `kobe-assunto` × `kobe-remember`

Não são dois buscadores para a mesma pergunta. **Pergunta sobre o passado em
geral → `kobe-remember`.** **Pedido para retomar um assunto inteiro →
`kobe-assunto ver`.** Se o dossiê levantar uma dúvida pontual, aí sim um
`kobe-remember` sobre ela.

### Arrumação da lista

Assunto com uma afirmação só há mais de 30 dias, ou com mais de 40, aparece no
**bloco C da revisão de segunda** — o operador responde ali ("junta o 3", "pode
dividir o 5"). Fora da revisão, só arrume com pedido explícito dele:
`kobe-assunto fundir | renomear | dividir`, todos com caminho de volta.
