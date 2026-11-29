# Ingestão de notificações financeiras

## Visão geral
- `POST /ingest/notifications`: ingestão por dispositivo (Bearer token). Valida payload, idempotente por `(device_id, dedup_hash)`.
- `POST /ingest/pair`: pareamento por QR/código de uso único (sem sessão, sem Bearer). Troca código por token de dispositivo.
- `GET/POST /ingest/devices`: gestão web autenticada de dispositivos (listar, parear, revogar).
- `GET/POST /pending`: fila web autenticada para revisão manual, confirmação ou descarte.

## Pareamento por QR (PNS)
- O usuário logado acessa `/ingest/devices`, informa o nome e clica em "Parear novo celular".
- O Prisma gera um código de uso único (5 min), salva apenas `SHA-256(code_hash)` e exibe o QR uma vez.
- Payload do QR (JSON compacto): `{"v":1,"url":"<PNS_PUBLIC_BASE_URL>","code":"<código>"}`.
- O app chama `POST /ingest/pair` com `{"code":"..."}` e recebe `{"token","device_id","name"}` (Cache-Control: no-store).
- O código é de uso único; respostas 404 são genéricas para inválido/expirado/usado/cancelado.

### Variável de ambiente
- `PNS_PUBLIC_BASE_URL`: origem pública HTTPS do Prisma (sem barra final, sem caminho, sem credenciais). Usada no QR; nunca usa Host/X-Forwarded-Host.
- `PNS_PAIRING_ALLOW_INSECURE_HTTP=true`: apenas desenvolvimento explícito; permite `http://` na URL pública.

## Moeda (v1.1)
- Cada item pode incluir `currency` (ISO 4217, 3 letras maiúsculas, regex `^[A-Z]{3}$`). Default: `BRL`.
- `BRL` segue direto. Moeda não-BRL suportada deve existir em `contas_moedas`; caso contrário retorna 422 claro.
- `pending_transactions` preserva `currency`. Na confirmação, se a moeda do pending diferir da moeda da conta, o fluxo exige `valor_convertido` (e aceita `cotacao` opcional).

## Migração
```bash
docker compose exec app python scripts/migrate_ingest_notificacoes.py
docker compose exec app python scripts/migrate_ingest_currency.py
docker compose exec app python scripts/migrate_ingest_pairing.py
```

## Criar dispositivo (manual/legado)
```bash
docker compose exec app python scripts/create_ingest_device.py --owner-login SEU_LOGIN --name "Celular"
```
O token é exibido uma única vez.

## Testes MySQL (integração real)
Os testes marcados com `mysql` rodam **somente** com `TEST_DATABASE_URL` definida (nunca usam `.env` padrão do app). Sem a variável, a suíte é pulada. A fixture valida antes de qualquer DDL/DML: banco termina em `_test` e porta == `TEST_MYSQL_DEV_PORT` (default `3307`).

Exemplo (dev local, banco `prisma_test` no MySQL de dev 3307):
```bash
TEST_DATABASE_URL="mysql+pymysql://USER:PASS@127.0.0.1:3307/prisma_test?charset=utf8mb4" \
TEST_MYSQL_DEV_PORT=3307 \
PYTHONPATH=. .venv-tools/bin/pytest -m mysql tests/test_ingest_mysql.py -v
```

Para rodar toda a suíte exceto MySQL:
```bash
PYTHONPATH=. .venv-tools/bin/pytest -m "not mysql" -v
```

## Notas de segurança
- Token de dispositivo: apenas SHA-256 persistido; comparação via hash.
- Código de pareamento: apenas SHA-256 persistido; código em texto puro nunca persistido/logado; uso único; validade 5 min.
- Rota `/ingest/notifications` e `/ingest/pair` isentas de CSRF (sem sessão de usuário; credencial própria).
- Sessão de usuário não acessa `/ingest/notifications`/`/ingest/pair`; token de dispositivo não acessa rotas web.
- Rate limit em memória: 60 req/60s por device; 10 falhas de auth/5 min por IP (inclui falhas de pareamento).
