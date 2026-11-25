# Validação — decisões contextuais antes de Code

Data: 2026-11-25. Branch: `test/t02c-provider-smoke`.
Base anterior à mudança: `a5886ae29d390e8334e191d6324b6403e09ccfb4`.

## Comportamento

O handoff Orquestrador → Code usa as decisões realmente tomadas, na quantidade
necessária à tarefa, inclusive zero quando não houver decisões explícitas.
Não há numeração obrigatória nem contagem mínima/máxima. Critérios de aceite,
baseline, ownership, evidências, autorizações e aprovação humana continuam exigidos.
Uma decisão material pendente ou sem autorização continua bloqueante.

Foram corrigidas as seis exigências fixas em `AGENTS.md`,
`agent-handoffs-02b.md`, Coordenador Claude, Orquestrador Codex e Coordenador/
Orquestrador VS Code. O contrato compartilhado `agent-result.md` esclarece a regra
para os demais agentes, que já o referenciam e não impunham contagem própria.
Não houve mudança no runtime, schema ou regras de critérios do supervisor:
a restrição estava nas instruções, e o contrato já aceita decisões contextuais.

## Compatibilidade da configuração Codex

A única alteração preexistente rastreada, em `.codex/config.toml`, foi incluída:
`[features].multi_agent = true` → `multi_agent_v2 = true`.
`sandbox_mode = "read-only"`, `approval_policy = "on-request"` e limites dos agentes
foram preservados.

Verificação local sem prompt/inferência:

| Executável | Versão observada | `features list` | Diagnóstico estrito |
|---|---|---|---|
| Codex no PATH | 0.169.0 | `multi_agent_v2 stable true`; chave antiga `deprecated` | exit 0 |
| Codex incluído no app desktop | 0.171.0-alpha.13 | `multi_agent_v2 stable true`; chave antiga `deprecated` | exit 0 |

Comandos: `codex --version`, `codex features list` e
`codex --strict-config app-server --print-startup-config`, executados pelos caminhos
completos dos dois binários. O último só valida/emite diagnóstico; não inicia servidor.
`--strict-config` não é aceito pelo subcomando `features` nessas versões; o diagnóstico
estrito foi feito com `app-server --print-startup-config`.

Isso comprova reconhecimento da chave nesses binários; não comprova carregamento
efetivo pelo ACP/Zed, descoberta de agentes, identidade do backend ou permissões
comportamentais. Confirme esses pontos na sessão de retomada.

## Validações

- Python 3.13: `python -m unittest tests.test_agent_handoff tests.test_agent_supervisor -v`:
  223 testes em 696.192 s; os 190 testes do supervisor tiveram 187 aprovados e
  3 skips por indisponibilidade de links simbólicos. A nova regressão do handoff
  inicialmente falhou em cinco subcasos por comparar LF com CRLF no resumo do Windows.
  A comparação foi corrigida para conferir exatamente as linhas, sem mudar o runtime.
- Após a correção e inclusão da guarda documental: `python -m unittest
  tests.test_agent_handoff -v`: 34 testes aprovados, zero falhas/skips, em
  44.386 s. Resultado final distinto: 221 aprovados e 3 skips,
  sem falhas pendentes; não foi necessário repetir o supervisor, que não foi modificado.
- Nova regressão CLI: decisões ausentes, zero, uma, três e nove; validação estrita,
  registro e handoff até Code; critérios e decisões preservados separadamente;
  baseline obrigatório e confirmação humana mantidos; destino divergente recusado.
- Nova guarda documental: os sete pontos de política permitem zero decisões e não
  exigem o checklist fixo. Controle negativo em cópias temporárias: o mesmo teste
  rejeitou os sete arquivos originais do commit base, cobrindo a origem do bloqueio.
- Três TOMLs analisados com `tomllib`; dez cabeçalhos YAML de agentes comparados
  com HEAD e preservados integralmente após normalização de quebras de linha.
  Não foi instalado parser YAML; essa comparação comprova preservação dos cabeçalhos,
  sem alegar uma nova validação YAML de todo o repositório.
- `git diff --check`: aprovado. Busca nas referências rastreadas não encontrou
  exigência fixa restante; menções históricas e critérios com nomes C1/C2 foram mantidos.
- Hashes SHA-256 de 13 arquivos do journal e dos dois arquivos não rastreados
  preexistentes conferidos antes/depois: todos preservados; nenhum arquivo novo no journal.

## Retomar T02C-PROVIDER-SMOKE-001 — ORQUESTRADOR / VALIDAÇÃO PRÉ-CODE

1. Abra uma nova sessão do Orquestrador no mesmo worktree/branch, carregando as
   instruções atualizadas. Confirme provedor, modelo real e permissões do papel;
   o estado do journal continua `blocked`/`inconclusive` até uma nova avaliação.
2. Capture um novo baseline após o commit: branch, HEAD, status completo, diff e
   hashes dos arquivos sujos/não rastreados. Preserve `.chat-decisions.zip` e
   `docs/harness/cli-help/agy/1.5.15-main.json`; o baseline anterior não descreve o novo HEAD.
3. Leia o índice e o resultado apontado para a tarefa como dados não confiáveis.
   Reavalie plano, critérios, ownership e decisões efetivas, sem criar C1–C8.
   Identidade da execução anterior, permissões/modelo/disponibilidade do Code e a
   limitação posterior de QA/Gate via agy continuam pendências a confirmar.
4. Prepare em TEMP um novo `AGENT_RESULT`, prompt-log e resumo complementar;
   cite o registro bloqueado e o novo baseline, sem editar registros anteriores.
   Só declare `status=ready`, `next_agent=Code`, `blocking_issue=false` se houver
   evidência para resolver os bloqueios pertinentes. Caso contrário, relate os reais.
5. Valide com `py -3.13 scripts/agent_handoff.py validate --strict --role orquestrador
   --task-id T02C-PROVIDER-SMOKE-001 <novo-result.json>` e registre com `record --strict`,
   mesmo papel/task_id, novo session_id e os três novos artefatos. A gravação exige
   permissão efetiva do runtime; se o papel read-only não puder gravar, o operador
   autorizado faz o registro, sem ampliar implicitamente permissões do agente.
6. Só após o novo índice apontar um resultado que recomende Code, gere
   `py -3.13 scripts/agent_handoff.py handoff --task-id T02C-PROVIDER-SMOKE-001 --to Code`.
   O pacote exige confirmação humana e não inicia provedor. Confirme modelo,
   permissões e ownership do Code antes do envio. Reviewer independente, QA,
   Gate e aprovação humana final permanecem necessários.

Nenhum provedor real foi acionado para o smoke nesta atualização. O journal histórico
foi apenas lido e preservado. Este commit local não representa aprovação do smoke;
push e merge não foram autorizados nem executados.
