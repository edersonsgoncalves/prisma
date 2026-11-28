# Ingestão de notificações financeiras

## Visão geral
- `POST /ingest/notifications`: ingestão por dispositivo (Bearer token). Valida payload, idempotente por `(device_id, dedup_hash)`.
- `GET/POST /ingest/devices`: gestão web autenticada de dispositivos (listar/revogar).
- `GET/POST /pending`: fila web autenticada para revisão manual, confirmação ou descarte.

## Migração
```bash
docker compose exec app python scripts/migrate_ingest_notificacoes.py
```

## Criar dispositivo
```bash
docker compose exec app python scripts/create_ingest_device.py --owner-login SEU_LOGIN --name "Celular"
```
O token é exibido uma única vez.

## Testes MySQL (integração real)
Os testes marcados com `mysql` rodam contra um banco de teste separado (`<DB_NAME>_test`) e são pulados automaticamente se o MySQL de teste não estiver disponível. **Nunca** usar banco de produção.

Exemplo com docker compose:
```bash
docker compose up -d db
# aguardar MySQL ficar pronto, depois:
docker compose run --rm app pytest -m mysql tests/test_ingest_mysql.py -v
```

Para rodar toda a suíte exceto MySQL:
```bash
pytest -m "not mysql" -v
```

## Notas de segurança
- Token de dispositivo: apenas SHA-256 persistido; comparação via hash.
- Rota `/ingest/notifications` isenta de CSRF por usar Bearer token; não aceita sessão de usuário.
- Sessão de usuário não acessa `/ingest/notifications`; token de dispositivo não acessa rotas web.
- Rate limit em memória: 60 req/60s por device; 10 falhas de auth/5 min por IP.
