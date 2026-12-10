# Contexto atual do projeto

## Escopo

O repositório contém dois sistemas. O projeto em andamento é a Governança de IA: uma extensão Chrome para ChatGPT e Claude, ligada a um servidor próprio de identidade, captura protegida, inspeção, analytics e investigações.

O Maximus é um protótipo separado de chat e proxy Codex. O harness de IA está em desuso e não está previsto para fazer parte do projeto final. O código permanece no repositório como legado, sem definir o escopo ou o caminho de implantação da Governança.

## Estrutura atual

- `governanca/extension/` contém a extensão Chrome para ChatGPT e Claude.
- `governanca/server/` contém a API, o portal, autenticação, inspeção, captura e analytics da Governança.
- `governanca/server/identity/` contém identidade, sessões, permissões e investigações.
- `governanca/server/capture_app/` contém persistência e rotas de captura e analytics.
- `governanca/server/migrations/` contém as migrações de identidade e Governança.
- `governanca/backup/` documenta o backup PostgreSQL da Governança.
- `maximus/` contém o protótipo legado de chat Codex.
- `shared/` contém código e migrações históricos associados ao Maximus. Não presuma que sejam dependência do servidor da Governança.

O servidor da Governança é iniciado por `python -m governanca.server.app`. Ele monta a API de captura no próprio serviço e usa `GOVERNANCA_DATABASE_URL`; não inicia nem importa o gateway do Maximus. A configuração Docker Compose da Governança está em `governanca/compose.yaml` e usa a porta local `55435` por padrão.

## Comportamento implementado

- A extensão aplica controles de envio e captura conteúdo observável de conversas no ChatGPT e no Claude, além de metadados. Arquivos são registrados por metadados observáveis.
- O servidor autentica colaboradores e instalações, aplica inspeção ao conteúdo capturado e atende o portal e as rotas de captura.
- A inspeção inclui regras locais e integração com Google Sensitive Data Protection. Falha da inspeção obrigatória impede a gravação do conteúdo.
- O servidor mantém analytics, exportações e investigações com controles de acesso e registros de auditoria.
- A configuração de instalação e as instruções operacionais estão nos READMEs de [`Governança`](../governanca/README.md), do [servidor](../governanca/server/README.md) e da [extensão](../governanca/extension/README.md).

Esses pontos descrevem código e documentação presentes no repositório. Eles não confirmam que todos os fluxos foram validados em produção.

## Estado observado em 10 de dezembro de 2026

- A branch atual é `main`, no commit `8a3cab7` (`fix(governanca): refresh TV script cache key`), igual ao `origin/main` no estado observado.
- Há alterações locais não commitadas em três arquivos da extensão: `service-worker.js`, `blocker-bridge.js` e `policy-messages.js`.
- `deliverables/`, `output/` e `tmp/` contêm arquivos locais não rastreados pelo Git.
- Esta revisão não executou testes nem verificou um serviço implantado. Não trate os arquivos locais como parte do commit atual.

## Referências de projeto

- [README da Governança](../governanca/README.md): configuração geral, banco e operações.
- [README do servidor](../governanca/server/README.md): execução, configuração e inspeção.
- [README da extensão](../governanca/extension/README.md): instalação e comportamento no navegador.
- [Continuidade do projeto](HANDOFF.md): estado local e pontos ainda sem validação.
- [Maximus legado](../maximus/README.md): identificação e limites do protótipo fora de escopo.

Os documentos [`BACKEND_ROADMAP.md`](BACKEND_ROADMAP.md), [`FRONTEND_ROADMAP.md`](FRONTEND_ROADMAP.md), [`BROWSER_USE_SPEC.md`](BROWSER_USE_SPEC.md), [`BROWSER_SKILL_DESIGN.md`](BROWSER_SKILL_DESIGN.md) e [`GLOSSARY.md`](../GLOSSARY.md) registram propostas do Maximus. Eles são referências históricas, não o roadmap nem os requisitos atuais da Governança.
