# Ingestão de notificações financeiras

## Visão geral
- `POST /ingest/notifications`: ingestão por dispositivo (Bearer token). Valida payload, idempotente por `(device_id, dedup_hash)`.
- `GET/POST /ingest/devices`: gestão web autenticada de dispositivos (listar/revogar).
- `GET/POST /pending`: fila web autenticada para revisão manual, confirmação ou descarte.

## Moeda (v1.1)
- Cada item pode incluir `currency` (ISO 4217, 3 letras maiúsculas, regex `^[A-Z]{3}$`). Default: `BRL`.
- `BRL` segue direto. Moeda não-BRL suportada deve existir em `contas_moedas`; caso contrário retorna 422 claro.
- `pending_transactions` preserva `currency`. Na confirmação, se a moeda do pending diferir da moeda da conta, o fluxo exige `valor_convertido` (e aceita `cotacao` opcional).

## Migração
```bash
docker compose exec app python scripts/migrate_ingest_notificacoes.py
docker compose exec app python scripts/migrate_ingest_currency.py
```

## Criar dispositivo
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
- Rota `/ingest/notifications` isenta de CSRF por usar Bearer token; não aceita sessão de usuário.
- Sessão de usuário não acessa `/ingest/notifications`; token de dispositivo não acessa rotas web.
- Rate limit em memória: 60 req/60s por device; 10 falhas de auth/5 min por IP.
