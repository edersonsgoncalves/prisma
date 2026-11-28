import argparse
import hashlib
import secrets
import sys
from datetime import datetime
from pathlib import Path

# Adiciona o diretório raiz ao sys.path para importar app
sys.path.append(str(Path(__file__).resolve().parent.parent))

from app.database import SessionLocal
from app.models import IngestDevice, Usuario


def main():
    parser = argparse.ArgumentParser(description="Cria dispositivo de ingestão e imprime token uma vez.")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--owner-id", type=int, help="ID do usuário dono (usuarios.usuario_id)")
    g.add_argument("--owner-login", type=str, help="Login do usuário dono")
    parser.add_argument("--name", required=True, help="Nome do dispositivo (até 80 chars)")
    args = parser.parse_args()

    name = (args.name or "").strip()
    if not name or len(name) > 80:
        print("Erro: --name deve ter 1..80 caracteres.", file=sys.stderr)
        sys.exit(2)

    db = SessionLocal()
    try:
        if args.owner_id is not None:
            owner = db.query(Usuario).filter(Usuario.usuario_id == args.owner_id).first()
        else:
            owner = db.query(Usuario).filter(Usuario.usuario_login == args.owner_login).first()
        if not owner:
            print("Erro: usuário dono não encontrado.", file=sys.stderr)
            sys.exit(1)

        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        device = IngestDevice(
            owner_id=owner.usuario_id,
            name=name,
            token_hash=token_hash,
            revoked=0,
            created_at=datetime.now(),
            last_seen_at=None,
        )
        db.add(device)
        db.commit()
        db.refresh(device)

        # Imprime o token UMA vez. Não persista este valor.
        print(f"device_id={device.id}")
        print(f"owner_id={device.owner_id}")
        print(f"name={device.name}")
        print(f"token={token}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
