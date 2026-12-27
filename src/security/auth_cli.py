# ==============================================================================
# YÖNETİCİ CLI ARACI — ŞİRKET VE İLK ADMİN OLUŞTURMA (auth_cli.py)
# Kullanım:
#   .\.venv\Scripts\python.exe -m src.security.auth_cli create-tenant-admin \
#       --tenant-id tenant_acme --tenant-name "Acme A.Ş." \
#       --email admin@acme.com --display-name "Acme Admin"
#
# Güvenlik: Şifre komut satırı argümanı olarak alınmaz, getpass ile gizli sorulur.
# Varsayılan şifre yoktur; en az 10 karakter zorunludur.
# ==============================================================================

import argparse
import getpass
import sys

from src.config.settings import get_settings
from src.db.repository import SQLiteRepository
from src.security.auth_utils import validate_password_policy


def main() -> int:
    parser = argparse.ArgumentParser(description="ProcureAI şirket ve yönetici CLI aracı")
    sub = parser.add_subparsers(dest="command", required=True)

    create_cmd = sub.add_parser(
        "create-tenant-admin",
        help="Yeni bir şirket (tenant) ve ilk admin kullanıcısını oluşturur.",
    )
    create_cmd.add_argument("--tenant-id", required=True, help="Şirket kimliği (ör. tenant_acme)")
    create_cmd.add_argument("--tenant-name", required=True, help="Şirket görünen adı")
    create_cmd.add_argument("--email", required=True, help="Admin e-posta adresi")
    create_cmd.add_argument("--display-name", required=True, help="Admin görünen adı")

    args = parser.parse_args()
    if args.command == "create-tenant-admin":
        password = getpass.getpass("Admin şifresi (en az 10 karakter): ")
        confirm = getpass.getpass("Admin şifresi (tekrar): ")
        if password != confirm:
            print("Hata: Girilen şifreler eşleşmiyor.", file=sys.stderr)
            return 1
        try:
            validate_password_policy(password, is_demo=False)
        except ValueError as exc:
            print(f"Hata: {exc}", file=sys.stderr)
            return 1

        settings = get_settings()
        repo = SQLiteRepository(db_path=settings.database_path)
        repo.init_schema()
        if repo.get_tenant(args.tenant_id) is None:
            repo.create_tenant(tenant_id=args.tenant_id, name=args.tenant_name)
        try:
            user = repo.create_user(
                tenant_id=args.tenant_id,
                email=args.email,
                display_name=args.display_name,
                role="admin",
                password_plain=password,
                must_change_password=False,
                is_demo=False,
            )
        except ValueError as exc:
            print(f"Hata: {exc}", file=sys.stderr)
            return 1

        print(
            f"Oluşturuldu: şirket='{args.tenant_id}', "
            f"admin='{user['email']}', user_id='{user['user_id']}'"
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
