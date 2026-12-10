# Continuidade do projeto

## Estado atual

O projeto em andamento neste repositório é a Governança de IA. A extensão Chrome, o servidor FastAPI e o portal estão em `governanca/`. Para orientação de execução, use o [README da Governança](../governanca/README.md), o [README do servidor](../governanca/server/README.md) e o [README da extensão](../governanca/extension/README.md).

O Maximus e seu harness de IA estão em desuso. Não há previsão de incluí-los no projeto final. O código está em `maximus/` e parte da estrutura histórica também permanece em `shared/`. Os guias de execução do Maximus na raiz são referências do protótipo, não instruções para a Governança.

## Estado local observado

Em 10 de dezembro de 2026, a branch `main` estava no commit `8a3cab7`, igual a `origin/main`. O diretório de trabalho tinha alterações locais em:

- `governanca/extension/src/background/service-worker.js`
- `governanca/extension/src/content/blocker-bridge.js`
- `governanca/extension/src/content/policy-messages.js`

Também havia conteúdo local não rastreado em `deliverables/`, `output/` e `tmp/`. Este handoff não determina se esses arquivos devem ser commitados.

## Limites desta verificação

Esta atualização conferiu documentação, estrutura, código de entrada do servidor e estado do Git. Não executou testes nem confirmou o estado de serviços implantados. A presença de configuração e documentação não comprova uma implantação ativa.

Antes de tratar a extensão como versão final, revise as alterações locais pendentes e valide o fluxo no ambiente de destino. Consulte as decisões e especificações em `docs/` junto com o código atual; algumas páginas registram propostas e fases antigas do Maximus, e não descrevem o escopo atual da Governança.
