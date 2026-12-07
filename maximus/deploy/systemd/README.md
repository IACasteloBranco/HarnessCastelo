# Retenção do Maximus

O timer executa o módulo já existente, `maximus.backend.scripts.retain`, às 03:00 UTC. O serviço mantém o diretório de trabalho `/home/ia/maximus` e exige que o nome do banco em `DATABASE_URL` seja exatamente `maximus_staging`.

## Antes de habilitar na VM

Não execute a retenção real antes de validar o dump e confirmar o estado do banco e dos agregados vencidos. O dump informado para esta VM é `/home/ia/backups/maximus_staging_20261207_194530.dump`; a existência e o tamanho do arquivo não comprovam que ele pode ser restaurado.

Primeiro confira se o arquivo é legível pelo `pg_restore`:

```bash
pg_restore --list /home/ia/backups/maximus_staging_20261207_194530.dump >/dev/null
```

Depois restaure em um banco descartável separado. Use uma função PostgreSQL com permissão para criar esse banco e confira que o nome não coincide com nenhum banco ativo:

```bash
RESTORE_DB="maximus_restore_check_$(date -u +%Y%m%d%H%M%S)"
case "$RESTORE_DB" in maximus_staging|governanca_staging) exit 1 ;; esac
sudo -u postgres createdb --template=template0 "$RESTORE_DB"
sudo -u postgres pg_restore --exit-on-error --no-owner --dbname="$RESTORE_DB" \
  /home/ia/backups/maximus_staging_20261207_194530.dump
```

Registre o resultado e só remova o banco descartável depois de confirmar que a restauração terminou e as tabelas esperadas estão presentes. Não aponte `pg_restore` para `maximus_staging` ou `governanca_staging`.

Antes da execução, confira sem imprimir a URL nem credenciais:

```bash
cd /home/ia/maximus
set -a
. ./.env
set +a
.venv/bin/python - <<'PY'
import os
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

url = make_url(os.environ["DATABASE_URL"])
print(f"database={url.database}")
if url.database != "maximus_staging":
    raise SystemExit("database does not match the staging target")
with create_engine(url).connect() as db:
    for table, predicate in (
        ("runs", "started_at < now() - interval '90 days'"),
        ("runs_open", "started_at < now() - interval '90 days' AND outcome = 'open'"),
        ("daily_usage", "expires_at <= now()"),
        ("daily_findings", "expires_at <= now()"),
    ):
        source = "runs" if table.startswith("runs") else table
        count = db.scalar(text(f"SELECT count(*) FROM {source} WHERE {predicate}"))
        print(f"{table}={count}")
PY
```

Runs antigos com status `open` são preservados. Os que não têm lease aparecem como `lease_null_manual_review`; runs com lease vencido precisam passar pela recuperação normal ao gerir a conversa.

## Prévia e instalação

A CLI é somente leitura por padrão. A prévia inclui runs elegíveis, linhas que seriam removidas por cascata, agregados expirados e runs antigos ainda abertos:

```bash
cd /home/ia/maximus
.venv/bin/python -m maximus.backend.scripts.retain \
  --expected-database maximus_staging --dry-run
```

Após validar o backup, revisar a prévia e aprovar a execução na VM, instale os arquivos versionados. Faça cópia dos units atuais antes de sobrescrevê-los:

```bash
sudo cp -a /etc/systemd/system/maximus-retain.service \
  /etc/systemd/system/maximus-retain.service.pre-codex
sudo cp -a /etc/systemd/system/maximus-retain.timer \
  /etc/systemd/system/maximus-retain.timer.pre-codex
sudo install -m 0644 maximus/deploy/systemd/maximus-retain.service /etc/systemd/system/
sudo install -m 0644 maximus/deploy/systemd/maximus-retain.timer /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/maximus-retain.service \
  /etc/systemd/system/maximus-retain.timer
sudo systemctl daemon-reload
```

O unit executável exige `--execute` e o nome fixo do banco de staging. Não o inicie manualmente até a aprovação. Para ativar somente o agendamento diário:

```bash
sudo systemctl enable --now maximus-retain.timer
systemctl list-timers --all maximus-retain.timer
systemctl status --no-pager maximus-retain.timer
```

## Verificação e rollback

Depois do próximo horário agendado, verifique o resultado e a saída JSON no journal:

```bash
systemctl status --no-pager maximus-retain.service
journalctl -u maximus-retain.service --since today --no-pager
```

Para voltar à configuração anterior sem executar a rotina:

```bash
sudo systemctl disable --now maximus-retain.timer
sudo cp -a /etc/systemd/system/maximus-retain.service.pre-codex \
  /etc/systemd/system/maximus-retain.service
sudo cp -a /etc/systemd/system/maximus-retain.timer.pre-codex \
  /etc/systemd/system/maximus-retain.timer
sudo systemctl daemon-reload
```

O rollback do unit restaura o agendamento anterior; ele não restaura linhas já removidas. Para recuperação de dados, use a cópia validada em um banco separado e siga o procedimento de restauração do PostgreSQL.

## Monitoramento

Cada execução escreve um registro JSON no journal com destino do banco, resultado, duração, lotes, runs e agregados removidos. A falha também registra o tipo do erro e faz o processo terminar com status diferente de zero. Antes de criar alerta na Cloud Monitoring, confirme que o Ops Agent coleta as mensagens do serviço `maximus-retain`; então alerte para execuções com `result=failure` e para ausência de um resultado de sucesso após o horário diário, com tolerância para manutenção da VM.

## Diagnóstico da retenção da Governança

O expurgo da extensão é separado do Maximus. `governanca/server/app.py` chama `clean_capture_store()` ao iniciar e depois a cada 24 horas. `capture_app/db.py` limita `interactions`, `stream_captures`, `artifact_metadata`, `privacy_audit` e tentativas de exclusão a `retention_days` (padrão de 90 dias); respostas e eventos ligados a interações são apagados pelas chaves estrangeiras em cascata. `machine_nonces` expiram em 10 minutos e são removidos na validação de uma assinatura ou pela limpeza diária. Esse intervalo começa no início do processo, não é um horário fixo.

`internal_sessions` recebe expiração de 8 horas para sessões do portal e 90 dias para sessões da extensão, mas o repositório não tem um expurgo global periódico dessas linhas. Logout, troca de senha e novos logins removem algumas sessões; linhas vencidas podem permanecer. Investigações também guardam `expires_at`, mas não há rotina geral de limpeza de registros de investigação vencidos.

Anexos capturados pela extensão não enviam bytes. Anexos e artefatos do Maximus ficam criptografados no PostgreSQL; documentos de conhecimento também ficam no banco. Backups da Governança têm política de ciclo de vida separada no Cloud Storage (30 dias para recentes, 90 para semanais, 180 para mensais e até 7 dias de soft delete), conforme `governanca/backup/README.md`. Não foi possível confirmar o estado atual da VM, do bucket ou dos logs: a sessão local não disponibilizou um cliente SSH utilizável.

Nenhuma retenção automática da Governança foi alterada nesta correção. Antes de aprovar política nova, recomendo decidir separadamente: prazo e eliminação de sessões expiradas; prazo de conteúdo e metadados capturados; prazo de auditoria e investigações, incluindo suspensão por investigação ativa; e como aplicar esses prazos a cópias de backup. O prazo atual de 90 dias para `privacy_audit` merece validação do responsável de Governança e Jurídico antes de qualquer mudança.
