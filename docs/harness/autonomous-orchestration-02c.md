# Etapa 02C — supervisor de orquestração autônoma

O supervisor (`scripts/agent_supervisor.py` + pacote `scripts/supervisor/`) executa a rota
Coordenador → Orquestrador → Code → Reviewer → QA → Gate → HUMAN a partir de CLIs
configuráveis, grava o journal 02B automaticamente e para em **AWAITING_HUMAN**. Só stdlib,
Python ≥ 3.11 (`py -3`; o `python` do PATH pode ser 3.10). É independente do Zed e do GDA.

> **Política de execução (T0/T0b reconciliada).** Três camadas distintas, sem sobreposição: (1) o **handoff 02B** (`agent_handoff.py`: `validate`, `record`, `handoff`, `collect-hook`) só registra e prepara pacotes e **nunca inicia CLI**; (2) o **supervisor 02C** (`agent_supervisor.py`) só inicia processos de provedor com `run --execute` **e** autorização explícita — por papel (`--authorize`, sem nova pergunta) ou passo a passo (`--confirm-each`, que só pergunta pelos papéis fora de `--authorize`); `plan`/`--dry-run` não iniciam processo nem escrevem; (3) o **gate técnico** nunca substitui a aprovação humana: a rota termina em `AWAITING_HUMAN` e `human_approval` continua `pending`. Um pedido do agente ou do `AGENT_RESULT` não concede autorização. Revisão documental não autoriza provedores reais; smoke real exige decisão separada.
> Nenhum provedor real foi invocado nos testes; `--execute` só roda os papéis nomeados em `--authorize` (ou
> confirmados um a um com `--confirm-each`).

## Uso

```powershell
py -3 scripts/agent_supervisor.py plan --config meu.toml --task-id T-1            # sem processo, sem escrita
py -3 scripts/agent_supervisor.py run  --config meu.toml --task-id T-1 --request pedido.md --dry-run
py -3 scripts/agent_supervisor.py run  --config meu.toml --task-id T-1 --request pedido.md --execute --authorize coordenador,orquestrador
py -3 scripts/agent_supervisor.py status --task-id T-1 [--run-id R]               # somente leitura
py -3 scripts/agent_supervisor.py resume --config meu.toml --task-id T-1 --run-id R --confirm --authorize code
py -3 scripts/agent_supervisor.py abort  --config meu.toml --task-id T-1 --run-id R
```

`--test-mode` aceita `provider = "fake"` (fixtures em `tests/fakes/`). Exit codes: 0 repouso
válido (AWAITING_HUMAN ou aguardando autorização), 1 BLOCKED/FAILED/ABORTED/
ITERATION_LIMIT_EXCEEDED, 2 uso ou configuração inválidos. Exit 0 nunca é aprovação.

## Configuração

Veja [`supervisor.example.toml`](supervisor.example.toml). Por papel: `provider`, `executable`
(descoberto no PATH, sem iniciar), `args` com placeholders `{model} {role} {task_id} {cwd}
{prompt} {prompt_file}`, `model`, `prompt_via` (`stdin` ou `arg`), `timeout_seconds`,
`max_output_bytes`, `env_allow`, `ownership`. Globais em `[run]`: `max_iterations`,
`max_attempts`, `retry_on`. Rejeitado na carga: provider/família de modelo fora da matriz de
`model-policy.md`, alternativo sem `alternate_justification`, flags de bypass
(`--dangerously-*`, `bypassPermissions`, `--mode auto`, `danger-full-access`…), shells,
shims `.cmd/.bat`, variáveis sensíveis em `env_allow`, Codex sem `-s read-only`, Code sem
`ownership`. **Os argv do exemplo vêm de `--help` e não foram exercitados com provedores
reais**; identidade do modelo em runtime nunca é verificada (`runtime_model_verified=false`).

## Estados

`PENDING → AWAITING_AUTHORIZATION → RUNNING → VALIDATING → RECORDED → (próximo passo | AWAITING_HUMAN)`;
terminais: `AWAITING_HUMAN` (único sucesso), `BLOCKED`, `FAILED`, `ABORTED`,
`ITERATION_LIMIT_EXCEEDED`. Falha (`fail`/`changes_required`) de Reviewer/QA/Gate volta a Code
com `iteração+1`; acima de `max_iterations` termina em ITERATION_LIMIT_EXCEEDED. Veredito
`inconclusive` bloqueia. HUMAN é pedido de aprovação: o supervisor recusa qualquer resultado
com `human_approval` ≠ `pending` e nunca preenche esse campo.

## Garantias e mecanismos

- **Processo**: argv sem shell, `stdin` por pipe, saída limitada e redigida, árvore de
  processos isolada (Job Object no Windows, sessão/`killpg` em POSIX); timeout e cancelamento
  (SIGINT ou `abort`) encerram a árvore. Se o isolamento não for possível, a execução é recusada.
- **Resultado**: exatamente um objeto `AGENT_RESULT` na saída, validado pelo schema 02B,
  papel/tarefa corretos, evidências com `criterion` para avanço. Exit 0 não basta.
- **Ownership**: snapshot Git (HEAD + hash dos arquivos sujos) antes/depois de cada passo.
  Só Code escreve, dentro dos globs de `ownership`; HEAD alterado ou escrita fora → BLOCKED.
  Arquivos já sujos antes do passo não são atribuídos ao agente.
- **Journal**: cada passo grava resultado, prompt-log e resumo via `Journal.record` e relê
  arquivos, hashes e índice antes de `RECORDED`; divergência → BLOCKED (`persistence_uncertain`).
- **RunStore**: `.chat-decisions/runs/<task>/<run_id>/` com `state.json` atômico,
  `events.jsonl` encadeado por hash, logs por tentativa e lock por tarefa.
- **Retomada**: exige `--confirm`, mesma configuração, cadeia de eventos íntegra, HEAD e árvore
  iguais ao último snapshot e nenhum PID anterior vivo. Um registro gravado antes de uma queda
  é adotado, não duplicado. Terminais não retomam.
- **Retry**: só `timeout`/`process_failed`, até `max_attempts`; nunca em contrato inválido,
  violação de ownership ou cancelamento.

## Correções M1–M7 em `agent_handoff.py` (aditivas)

M1/M2 `handoff` devolve `criteria`, `resume`, `prompt_log_path` e `baseline` Git; M3 resumes
da mesma sessão não se sobrescrevem; M4 NaN/Infinity rejeitados; M5 UTF-8 com BOM e UTF-16 com
BOM lidos, codificação inválida → exit 2; M6 lock órfão (PID morto) é recuperado; M7 sem
`dt.UTC` (Python 3.10). M6b: stdout/stderr passam por mascaramento extra (Bearer, `sk-`, `ghp_`).

## Limitações

Smoke com provedores reais não executado (exige autorização separada). Argv de `agy` e a
leitura de stdin pelas CLIs não foram verificados. Job Object é atribuído logo após o
`CreateProcess`, e uma corrida teórica com netos criados nesse intervalo não é coberta. Sem
rotação/retensão do journal. PID reutilizado não é distinguível: o supervisor bloqueia em vez
de supor.

## Correções após revisão independente

- **Vínculo provider/executável/modelo:** o executável precisa ser `claude`, `codex` ou `agy`
  conforme o provider, e os args devem selecionar o modelo exatamente uma vez (`--model`/`-m`
  com `{model}` ou o mesmo literal validado); overrides `-c model=...` e duplicatas são recusados.
- **Ownership por papel:** só Code tem globs de escrita (curinga irrestrito recusado); QA só
  declara globs de cache; os demais papéis não aceitam ownership. O guard em runtime aplica a
  mesma regra, independente da configuração.
- **Evidências vs veredito:** um juiz com `verdict=pass` não pode ter evidência `fail` ou
  `inconclusive`; Code não pode avançar com evidência `fail`. `required_criteria` (opcional,
  por papel) exige evidência `pass` para cada critério listado.
- **Retomada:** após queda com tentativa já concluída, o supervisor reconcilia (ok → validação,
  falha sem tentativas → FAILED) e nunca excede `max_attempts`; há também guarda dura em `_attempt`.
- **Runner:** tudo após `Popen` (inclusive `on_start`) fica em `try/finally`, que encerra a
  árvore e fecha handles mesmo se a persistência do PID falhar.
- **Runner (R6):** se a atribuição ao Job falhar, o filho não atribuído é morto diretamente
  (`proc.kill()`), a espera é limitada (10 s) e o Job e os pipes são fechados em `finally`.
- **Runner (R7):** o `finally` do runner executa kill, espera, join, fechamento de pipes e do Job
  de forma independente; qualquer falha vira `ProcessCleanupError` (com o PID, encadeando a
  exceção original). O engine registra o PID, bloqueia como `process_unkillable` e nunca faz retry
  nem declara a árvore encerrada sem confirmação.

## Hardening T02C-HARDENING-001

Cada item indica o nível de evidência: **config validada** (rejeitada/aceita na carga), **execução fake** (CLIs
determinísticas em `tests/fakes/`, diretórios temporários) ou **não verificado** (provedor real, nunca exercitado).

- **Ownership vs. arquivos ignorados** (execução fake). `git status` não lista arquivos do `.gitignore`; o snapshot agora
  consulta também `git ls-files --others --ignored --exclude-standard` e `ls-files -v` (assume-unchanged/skip-worktree).
  Ignorados entram só com tamanho e mtime (o conteúdo nunca é lido, hasheado nem persistido). Symlinks/junctions são
  fingerprints do próprio link (nunca seguidos) e nenhum papel pode criá-los ou alterá-los, nem dentro do ownership.
  Caminhos precisam ser relativos e normalizados (recusa `..`, absolutos, `\`, ADS `:`, ponto/espaço final, alias 8.3).
  Exceções justificadas: `.chat-decisions/` (o supervisor o escreve entre passos; risco residual: um agente poderia
  adulterá-lo: a adulteração é detectada pelo manifesto de hashes, ver "Journal íntegro") e diretórios de cache **ignorados** (`__pycache__`, `.pytest_cache`...).
  **Mudança de comportamento:** globs de `ownership` diferenciam maiúsculas e minúsculas, `*`/`?` não atravessam `/` e `**`
  atravessa; `out/*` já não cobre `out/sub/x` (use `out/**`). Mais de 200 000 entradas → BLOCKED (`baseline_unavailable`).
- **Sandbox contraditório** (config validada). Codex exige **exatamente uma** seleção `read-only` (`-s v`, `-sv`, `-s=v`,
  `--sandbox v`, `--sandbox=v`); recusa repetição, outro valor, `--add-dir`, `--profile/-p`, opções `*sandbox*`
  desconhecidas e qualquer `-c/--config` fora de `model_reasoning_effort`. `--permission-mode`/`--mode` repetidos são
  recusados em qualquer provider. As flags de `claude`/`agy` continuam **não verificadas** contra as CLIs reais.
- **Journal** (execução fake, com processos). `rebuild_index` roda sob lock global `_index.lock` (espera até 60 s); locks
  órfãos são tomados atomicamente (guarda `.takeover`, reconferindo a obsolescência), e o `RunStore` usa o mesmo
  mecanismo. A escrita é `prompt-log` → `resume` → `AGENT_RESULT` (resultado por último) e uma falha antes disso remove
  só o que a chamada criou. Empate no índice: maior (`recorded_at_utc`, caminho). Reuso de PID continua sem detecção.
- **Contrato** (execução fake). `agent_handoff.semantic_errors` é a fonte única das regras (status × verdict ×
  blocking_issue × next_agent × evidências × `human_approval`); `contract.validate_contract` delega a ela.
  `validate --strict [--role --task-id]` e `record --strict` são opt-in: `validate`/`record` sem a flag seguem lenientes,
  e os 22 registros históricos continuam válidos (16 também no modo estrito; os demais têm `blocking_issue` com
  `changes_required` ou evidências sem `criterion`). Um registro já existente só é adotado após reprovar/aprovar o
  contrato do supervisor e coincidir com o resultado deste passo; senão → BLOCKED (`persistence_uncertain`).
- **Critérios** (execução fake). `run --criterion X` (repetível) e `--criteria-file` (um por linha, `#` comenta; use-o
  para o checklist A1–A17) gravam `run.criteria`. Code e os juízes precisam de evidência `pass` para cada um. Os
  critérios são **carregados** passo a passo (`metadata.criteria`, pacote `criteria`, `handoff`) e
  `metadata.supervisor.criteria_coverage` mostra `pass/fail/inconclusive/reported/missing`; omitir a evidência nunca faz o
  critério sumir. O pacote traz `resume_truncated` quando o resumo passa de 8000 caracteres.
- **Prompt** (execução fake). O hash do prompt enviado (`step.prompt_sha256`) precisa coincidir com `prompt.md` (antes e
  depois do processo, senão BLOCKED `prompt_mismatch`), com `metadata.supervisor.prompt_sha256`, com o cabeçalho e o corpo
  do `prompt-log` e com a linha `prompt_sha256=` do resume.

### Segunda rodada (achados R1–R9 do Reviewer)

- **Autorização** (execução fake). `--authorize` vence: o papel pré-autorizado nunca aciona o confirmador;
  `--confirm-each` pergunta uma vez por passo só pelos demais papéis, o "sim" vale para aquele passo e não é
  lembrado, e EOF/sem resposta é recusa. Saem com exit 2, sem escrever nada: `--confirm-each` sem terminal
  (no Windows `NUL` não conta), `--authorize`/`--confirm-each` com `plan`/`--dry-run`, papel inválido e
  `--test-mode` com provider real. O evento `authorized` registra origem (`flag`/`interactive`), papel, iteração e `config_digest`.
- **Workspace** (execução fake). Entradas do `git status` guardam o código `XY` (staging visível sem mudar o conteúdo) e a
  origem de renames/cópias também é vigiada. Refs, índice (`ls-files -s`), `config`, `hooks/` e `info/` entram como digests
  em pseudo-caminhos `.git-meta/*`: o namespace é **reservado** no guard (nenhum glob de ownership, nem `**`, o libera) e
  qualquer mudança vira `ownership_violation`. Symlinks/junctions dentro de `hooks/` e `info/` entram no digest (tipo e destino). Staging feito por
  Code dentro do ownership também é bloqueado.
- **Journal íntegro** (execução fake). Antes de cada passo o supervisor grava só **hashes** (`step.journal_manifest`); depois
  do processo, alterar/remover entrada existente, criar arquivo desconhecido, gravar como outro papel da mesma tarefa,
  registro novo sem hashes válidos ou mexer em outro run da mesma tarefa → BLOCKED `journal_tampered`. Registros novos
  válidos de outras tarefas e o índice reconstruído são aceitos; as execuções de outras tarefas (escritores legítimos
  concorrentes) ficam isentas. Todo registro novo é auditado por conteúdo: schema, `content_sha256`, papel/tarefa do JSON
  iguais aos do nome do arquivo, artefatos no mesmo diretório de papel, hashes do resume e do corpo do prompt-log
  (`prompt_log_body_sha256` obrigatório); prompt-log/resume órfãos são recusados. O **próprio run** também é protegido: logo
  após o processo, arquivos do run (prompts e logs de passos anteriores, arquivos novos), `state.json` (igual ao que o
  supervisor gravou) e a cadeia de eventos (mesmo último hash) devem estar intactos, senão BLOCKED `journal_tampered`; a
  corrupção de eventos não gera traceback. `cancel.flag` é o canal de abort do operador e **não pode ser autenticado**: é a
  única exceção nesta rodada (substituída na quarta: o canal passou para o git dir). A adoção do registro do agente foi implementada (quarta rodada).
- **Permissões** (config validada). Claude: só opções conhecidas; `--permission-mode` por papel e por versão da CLI (`CLAUDE_PERMISSION_MODES`; claude 2.1.326: Code acceptEdits/plan, demais plan; `default`
  e `manual` recusados, ver sexta rodada); `--tools`/`--allowedTools` só para Code. Codex: só opções conhecidas. Opção desconhecida é recusada.
  **agy**: a configuração carrega e o `plan` declara a limitação, mas `run --execute`/`resume` são recusados porque nenhuma flag
  foi verificada. Listas por versão da CLI: ver quarta rodada (anotadas, não reconferidas nas CLIs reais). Claude: `--agent`
  precisa ser o do próprio papel (coordenador não seleciona `--agent code`), sem repetição. Codex: `-C/--cd` só `{cwd}`, `.` ou
  caminho relativo seguro; `-o/--output-last-message` só caminho relativo seguro (ou `{cwd}/...`); cada um no máximo uma vez.
  Isso valida a **configuração**, não o efeito real das CLIs (o sandbox do filho não prova confinamento das gravações da própria CLI).
- **Contrato** (execução fake). Juiz com `verdict=fail` devolve a Code tanto com `changes_required` quanto com
  `reviewed/tested/evaluated`; `blocking_issue=true` é aceito para falha de juiz, mas o supervisor então para em `agent_blocked`
  (`states.decide` não foi alterado).
- **Retomada/abort** (execução fake). `resume` adquire o lock **antes** de ler e validar estado, `config_digest` e eventos;
  `abort` reconfere o estado terminal sob o lock.
- **Locks** (execução fake, threads e processos). A decisão de tomar um lock órfão usa um lock do SO (`msvcrt.locking`/`flock`)
  num arquivo `.takeover` permanente: o kernel o libera se o processo morrer, então não há guarda órfã nem remoção dupla (a
  guarda anterior, por `O_EXCL`, falhou 1 vez em 25 rodadas com guarda órfã). No Windows a criação `O_EXCL` pode devolver
  `PermissionError` durante a remoção por outro processo: é tratada como "ocupado". Reuso de PID: ver quarta rodada (início do processo).
  Os arquivos `*.takeover` permanecem em `.locks/` por desenho.
- **Auditoria** (execução fake). `status --task-id T --run-id R --verify` é somente leitura e confere cadeia de eventos,
  `content_sha256`, corpo do prompt-log (`prompt_log_body_sha256`, novo e aditivo), resume, hash do prompt, **`prompt.md`,
  `stdout.log` e `stderr.log` de cada tentativa** contra os hashes registrados, e a semântica do índice (papel, status,
  veredito, próximo e `recorded_at_utc` iguais aos do registro apontado). Registros sem o campo novo geram **aviso** (o hash
  legado do prompt-log não é reconstituível porque o input original podia ter espaços/quebras nas pontas), nunca falha
  (exit 1 só com problema). Eventos ilegíveis viram problema do relatório, não traceback. A saída de `agent_handoff.py`/`agent_supervisor.py` nunca vira
  traceback em console cp1252 (`errors=backslashreplace`).
- **Papel read-only** (limitação). Codex read-only não grava o journal: a rota é o operador (ou o supervisor) gravar a partir do
  texto emitido com `validate --strict` + `record`, sem relaxar o sandbox; um registro gravado pelo próprio agente é adotado (quarta rodada).

## Segunda revisão (F1–F6)

Revisão independente da correção 1 apontou F1–F6; F1–F5 foram corrigidos (fake/config, sem provedor real) e cada um tem teste
(`HardeningF1OwnRunTests`, `HardeningF2GitMetaTests`, `HardeningF3ScopeConfigTests`, `HardeningF4F5AuditTests`). `latest` agora lê
o índice sob o lock global (`locked=False` só para a auditoria somente leitura).

## Terceira revisão (G1–G5)

G1: `{cwd}` só vale exato ou como `{cwd}/...` (`{cwd}-sibling` é recusado) e, antes do processo, os `-C`/`-o` já expandidos do Codex
são conferidos contra a raiz (BLOCKED `unsafe_argv`). G2: a pasta da tentativa atual entra inteira no manifesto do próprio run.
G3: `status` (com ou sem `--verify`) não gera traceback com `events.jsonl` malformado. **G4 (F6) e G5 foram resolvidos na quarta rodada.** G5 (histórico) — `cancel.flag` do próprio run continua exceção (canal do operador, não autenticável; criar força abort e removê-lo
antes do poll pode suprimir um pedido legítimo, risco não reproduzido ponta a ponta); separá-lo da área gravável do filho ou
autenticar a autoria exige mudar o desenho/critério C5. (Resolvido na quarta rodada.)

## Quarta rodada (plano r6 completo)

Implementados os itens que a revisão marcou como omitidos (todos em fake/config, sem provedor real):
- **Adoção (C5):** se o agente gravou o próprio resultado (validate + record) durante o passo, o supervisor adota esse registro, sem
  duplicar, desde que seja único, tenha hashes válidos (inclusive `prompt_log_body_sha256`) e o corpo seja igual ao resultado emitido
  no stdout; divergente ou mais de um → BLOCKED `persistence_uncertain`. Evento `record_adopted` com `origin` (`agent` ou
  `crash_recovery`). Os critérios carregados ficam no estado do passo (`criteria_carried`/`criteria_coverage`), não no registro do agente; `handoff` os recupera do estado do run.
- **Cancelamento (G5/C5/K4):** o canal fica em `<git-dir>/supervisor-cancel/<tarefa>/<run>.flag` e o pedido é **autenticado**: MAC
  (HMAC-SHA256 sobre tarefa|run|hora|nonce) com uma chave por usuário fora do worktree e do git dir (`$GODOT_AI_HARNESS_STATE`, senão
  `%LOCALAPPDATA%`/`$XDG_STATE_HOME`). Pedido sem MAC válido é **forjado**: nunca obedecido e vira `journal_tampered`. Supressão: `abort`
  espera o supervisor ativo chegar a um estado terminal (reescreve o pedido se sumir) e falha com erro se não houver confirmação.
  Um diretório de estado que resolva (caminho relativo, link ou override) para dentro do worktree ou do git dir é **recusado**
  (`StoreError`) antes de qualquer execução e ao criar/ler a chave. O `handoff` ignora estados de run malformados (dado não confiável).
  Limite: a segurança depende de o filho não conseguir ler o diretório de estado do usuário (sandbox da CLI, não exercitado). Além disso, `cancel.flag` dentro do run deixou de ser exceção e criar/remover algo ali durante o processo é `journal_tampered`.
  Limite: um filho que escreva dentro do `.git` do worktree ainda poderia forjar o canal (o sandbox da CLI é que o impede).
- **Lock (C6):** o lock grava `pid`, `nonce` e `pstart` (início do processo pelo kernel: `GetProcessTimes` no Windows,
  `/proc/<pid>/stat` no Linux). PID vivo com início diferente é lock órfão (reuso de PID; só se as duas identidades forem reais: `pstart=unknown` ou leitura indisponível mantêm o dono vivo); `release_lock` exige pid **e** nonce da
  própria aquisição. Sem leitura de início (ex.: macOS) ou lock legado sem `pstart`, o PID vivo continua sendo dono.
- **Flags por versão (C4):** `FLAG_LISTS[(provider, versão)]` anota as listas (claude 2.1.326, codex-cli 0.169.0; agy 1.5.10 sem lista
  verificada). `cli_version` opcional por papel; versão sem lista é recusada. A fonte primária é o `--help` registrado em
  `docs/harness/cli-help/<cli>/<versão>-<comando>.json` por `scripts/cli_help.py` (decisão E3); `tests/test_cli_help.py` exige que toda flag
  de `FLAG_LISTS` apareça no `--help` registrado da mesma versão (claude: `main`; codex: `main`/`exec`). A comparação achou `--max-turns` na lista do
  claude 2.1.326 sem constar da ajuda registrada; ele foi retirado da lista (só estreita) e não é usado por nenhuma configuração.
  - `cli_help.py capture <cli> [--command C ...] [--discover]`: roda **somente** `--version`, `--help` e `<subcomando> --help`; sem shell, prompt nem inferência;
    ambiente mínimo sem chaves, stdin fechado, timeout 30 s; executável resolvido (`claude`/`codex`/`agy`, nunca `.cmd`/`.bat`/`.ps1`); saída saneada e
    redigida (perfil do usuário → `<HOME>`); grava só em `docs/harness/cli-help/<cli>/`. Subcomandos padrão: `codex exec` e `codex resume`;
    `--discover` acrescenta os da ajuda principal fora de uma lista de negação (install, update, login, auth, mcp, plugin ...).
  - Campos de cada JSON: `format, cli, version, command, argv, captured_at_utc, exit_code, raw_sha256, raw, flags, subcommands`. `raw_sha256` é o SHA-256 do texto saneado em UTF-8 (`"\n".join(raw)`, sem quebra final); `raw` guarda as linhas desse texto, então o hash é recomputável.
  - `cli_help.py show <cli> [--version V] [--command C] [--flag F]` consulta em JSON compacto (`raw` é sempre preservado; `flags` é extração heurística).
  - `cli_help.py check <cli>` compara a versão instalada com as registradas e, se não houver registro, pede o `capture`.
  - **Versão nova:** o supervisor recusa e pede o registro. Capturar a ajuda **não** a torna executável: a entrada de `FLAG_LISTS` dessa versão é
    acrescentada por mudança revisada, nunca derivada da ajuda, e o teste de flags precisa passar com a captura nova.
  - `--permission-mode`: o claude 2.1.326 lista `acceptEdits, auto, bypassPermissions, manual, dontAsk, plan`; resolvido na sexta rodada (N2).
  A presença de cada flag na ajuda registrada está testada; o **comportamento** real das flags (sandbox, permissões) continua não exercitado.
- **`interactive_upgrade` (C2):** no prompt do `--confirm-each`, `s` vale para o passo, `a` promove o papel **só para aquela tarefa e run** (chave tarefa/run/papel) (origem
  `interactive_upgrade`; não persiste, `resume` pergunta de novo; nenhuma saída de agente aciona isso).
- **Coordenador (C1, decisão humana A):** `Edit` permanece nas tools; o corpo traz a lista explícita do que é permitido (leitura, Git somente leitura,
  `--version`/`--help`, `agent_handoff.py`, Write/Edit só em TEMP e no próprio journal via `record`) e a cláusula de exceção (pedido ao usuário por ação,
  registrado no journal; não afrouxa o sandbox). A mesma lista e exceção, adaptadas, estão em Orquestrador, Reviewer, QA e Gate. A restrição é do corpo,
  não do runtime. Entrada já gravada no journal é imutável por padrão (novo registro complementar); edição literal só pela exceção, fora de run ativo e com
  rastro (Q2 ainda a confirmar; `status --verify` ainda **não** sinaliza "edição autorizada registrada" — F4b, opcional, não implementado).

### Quinta rodada (resposta ao Gate; F1–F5 do Coordenador r7/r8)

- **F1 (C6):** o `.lock` só é lido/removido sob a guarda `.takeover`, inclusive o teste de lock órfão em `take_lock` e o `release_lock` (sexta rodada, N3:
  a leitura "dica" sem guarda que a quinta rodada manteve foi removida). Uma violação de
  compartilhamento (WinError 32: OneDrive, antivírus, outro processo com o arquivo aberto) na remoção durante o takeover é disputa (`False`, o chamador tenta
  de novo). `release_lock` tenta por até 5 s e depois levanta `LockReleaseError` (`lock_release_failed`): o supervisor vai para `BLOCKED lock_release_failed`
  (estado salvo primeiro) e a CLI sai com exit 2, sem traceback; o lock nunca é dado como liberado em silêncio. `agent_handoff.py` também sai com 2.
- **F3 (C8, E2):** evidência da causa em execuções reais do teste (hook só de observação): sem carga, 1 de 6 falhou (`process_started` a 1498 ms e o timer de
  1,5 s a 1515 ms: o cancelamento chegou antes de o filho gravar o pid-file); com 12 processos de CPU, 20 de 20 falharam por cancelamento **antes do spawn**
  (`attempts` vazio). O produto se comportou corretamente em todos (ABORTED, 0 processos, sem exceção). Cada snapshot custa ~380 ms (9 chamadas Git de ~42 ms);
  o spawn vem depois de dois. Só o gatilho do teste legado mudou (cancelar quando o pid-file tem pai e filho, com timeout de segurança de 60 s); as asserções são as
  mesmas. Testes novos cobrem o cancelamento antes do spawn e durante os snapshots de preparação (ABORTED, 0 processos, sem exceção). Com a troca, 20 de 20
  iterações passaram sob a mesma carga.
- **F4 (C4, E3):** `scripts/cli_help.py` e `docs/harness/cli-help/` (acima); `tests/test_cli_help.py`.

### Sexta rodada (reprovação do Reviewer pós-fix10: N1–N3)

- **N1 (C4/E3, versão instalada):** a lista de flags é validada para uma versão da CLI, então o executável instalado precisa ser dessa versão.
  `AgentConfig.cli_version` guarda a versão esperada (`cli_version` do papel ou a registrada em `RECORDED_CLI_VERSION`; vazia para o provider `fake`).
  Na execução autorizada, antes de criar a tentativa e antes de entregar o prompt, o supervisor roda `<executável resolvido> --version` (módulo
  `scripts/supervisor/cliversion.py`) e compara com a versão esperada. A sonda usa o mesmo `ProcessRunner` dos agentes (sétima rodada, R12-2): árvore
  isolada (Job Object/grupo de processos), sem shell, stdin fechado, ambiente do papel, timeout de 20 s que encerra a árvore, e coleta **limitada enquanto
  a saída é produzida** (4096 bytes por stream; o excesso é drenado e descartado, então a memória não cresce e o filho não trava). Saída acima do limite
  recusa a versão (`cli_version_unverified`). O cancelamento é consultado durante a sonda e **reconferido depois dela** (R12-1): se o operador cancelou
  enquanto ela rodava, o run termina `ABORTED cancelled` sem criar tentativa nem entregar o prompt, mesmo que a versão devolvida fosse a esperada.
  Divergência → `BLOCKED cli_version_mismatch`; versão que não pôde ser lida (timeout, exit ≠ 0, saída sem versão) → `BLOCKED cli_version_unverified`;
  nos dois casos nenhum processo com prompt é iniciado, nenhuma tentativa é consumida, e a mensagem manda registrar a ajuda com
  `py -3 scripts/cli_help.py capture <provider>` e acrescentar a lista por mudança revisada. Uma conferência bem-sucedida grava o evento
  `cli_version_checked`. `plan`/`--dry-run` não rodam o processo (apenas mostram `cli_version`). Teste negativo: instalada ≠ declarada.
- **N2 (C4, modo `default`):** `CLAUDE_PERMISSION_MODES[("claude", "2.1.326")]` = Code `acceptEdits`/`plan`; demais papéis `plan`. Cada valor é a política do
  papel interseccionada com as opções registradas no `--help` da versão; `tests/test_cli_help.py` confere cada valor contra o `choices:` registrado.
  `default` não consta da captura e **não** é presumido igual a `manual`; `manual` não tem comportamento verificado aqui e também é recusado
  (`auto`, `bypassPermissions` e `dontAsk` seguem recusados). O exemplo passou a usar `plan` (Coordenador) e `acceptEdits` (Code).
  **Decisão humana pendente:** `plan` impede o Coordenador de gravar o próprio resultado se o fluxo real exigir escrita, e o efeito real de `acceptEdits`/
  `plan` em `-p` não foi exercitado (nenhum provider foi executado); se o fluxo real precisar de `manual`, é uma mudança revisada da tabela.
- **N3 (C6, leitura fora da guarda):** `take_lock` não lê mais o `.lock` fora da guarda `.takeover`; só `_take_over` lê (sob a guarda). Para não deixar quem
  libera em starvation, cada processo só vai à guarda uma vez por `DECISION_INTERVAL` (20 ms) por lock e nunca espera nela (`_os_lock` não bloqueante); o
  `release_lock` tenta a guarda a cada 1 ms, portanto sempre encontra janela livre. Testes: leitura só sob a guarda (guarda ocupada por outro → nenhuma leitura)
  e oito waiters em laço apertado não impedem a liberação.

### Sétima rodada (Reviewer pós-fix12: R12-1 e R12-2)

- **R12-1 (C8, cancelamento):** `_cli_version_matches` passa o cancelamento do supervisor à sonda e o reconfere logo depois dela, antes de decidir mismatch/ok;
  cancelamento vence: `ABORTED cancelled`, 0 tentativas, 0 processos com prompt, sem evento `cli_version_checked`. Testes determinísticos: a sonda sinaliza
  o cancelamento e ainda devolve a versão correta; a sonda levanta `VersionProbeCancelled`; e a sonda real é encerrada ao ser cancelada.
- **R12-2 (C4, coleta):** a sonda deixou de usar `subprocess.run(capture_output=True)` (que acumulava tudo antes do corte) e passou ao `ProcessRunner`
  (acima). Testes com um executável que escreve megabytes em stdout/stderr (o que ficou retido em memória é ≤ 4096 bytes) e com um que nunca para de escrever
  (encerrado no timeout). Descendentes ficam sob o Job Object/grupo de processos da sonda, como nos agentes.

**Não verificado:** provedores reais (`claude`, `codex`, `agy`), a identidade do modelo em runtime, o comportamento das
flags reais, reuso de PID, `.chat-decisions/` adulterado por um agente e desempenho com árvores ignoradas muito grandes.
Gate técnico e testes verdes não substituem a aprovação humana.

### Ajustes pré-commit (T02C-PRECOMMIT-001)

- **F1 (teste):** `HardeningF1OwnRunTests.run_dir()` usava `next(glob("*"))` em `.chat-decisions/runs/T-1/`, que também contém
  o arquivo `active.lock`; conforme a ordem devolvida pelo sistema de arquivos poderia escolher o lock em vez do diretório do run.
  O helper `select_run_dir()` considera só diretórios reais (sem symlinks), não depende da ordem de `glob`, falha se não houver
  diretório e se houver mais de um. Só o teste mudou; as asserções de `journal_tampered` e de cancelamento foram preservadas.
- **Incidente de QA (registro factual, T02C-HARDENING-001):** na Thread exportada
  `.chat-decisions/qa/QA  — T02C-HARDENING-001.md` o QA executou duas vezes `Remove-Item -Recurse -Force .venv, .ruff_cache`
  (linhas 711 e 1454 do arquivo exportado), na raiz do worktree. Não foi identificada autorização humana específica para essa
  remoção; o pedido de execução apenas permitia testes locais com efeitos limitados a diretórios temporários ou caches previstos.
  O log não permite concluir quais arquivos foram efetivamente removidos: a Thread mostra `uv run` com "Creating virtual environment at: .venv"
  antes das remoções, mas não é possível afirmar apenas pelo log se havia um `.venv`/cache anterior ao QA. Estado atual: nenhum dos
  dois diretórios existe no worktree. Nada foi restaurado nem reconstruído por esta tarefa.
- **Regra adicionada** em `.agents/agents/qa/agent.md` (seção "Remoção destrutiva e limpeza"): remover `.venv`, `.ruff_cache`,
  ambientes virtuais, caches, dependências, logs ou outros artefatos do worktree (`Remove-Item`, `rm -rf`, `rmdir`, `git clean` e
  equivalentes) exige autorização humana específica para a ação e a sessão; criar um arquivo temporário não autoriza apagá-lo;
  autorizar testes não autoriza limpar o ambiente; sem autorização o QA preserva e registra a limitação. A regra é do corpo do
  agente, **não** imposta pelo runtime, e não bloqueia testes, escrita em TEMP nem o journal via `record`. As políticas dos
  outros agentes não foram alteradas.
