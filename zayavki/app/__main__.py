import argparse
import getpass
import sys
import threading

from sqlalchemy import select


def watchdog(port: int, every: float = 30, fails: int = 4, delay: float = 90, check=None, stop=None) -> threading.Thread:
    """Сторож (15.12.2026, панель зависла белым экраном): раз в 30 с панель спрашивает сама себя /healthz.
    Не ответила 4 раза подряд (~2 мин) — пишет в журнал, где застряли потоки, и завершается;
    Docker (restart: unless-stopped) тут же запускает её заново. Заявки в базе не теряются."""
    import faulthandler
    import os
    import time
    import urllib.request

    check = check or (lambda: urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=10).read())
    stop = stop or os._exit

    def run():
        time.sleep(delay)                                # дать серверу запуститься
        bad = 0
        while True:
            try:
                check()
                bad = 0
            except Exception:
                bad += 1
                print(f"СТОРОЖ: панель не ответила ({bad} из {fails})", file=sys.stderr, flush=True)
                if bad >= fails:
                    print("СТОРОЖ: панель зависла — где стоят потоки:", file=sys.stderr, flush=True)
                    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                    stop(1)
                    return
            time.sleep(every)

    th = threading.Thread(target=run, daemon=True, name="watchdog")
    th.start()
    return th


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m app")
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="запустить сервер")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8100)
    cu = sub.add_parser("create-user", help="создать пользователя (первого владельца, администратора)")
    cu.add_argument("--login", required=True)
    cu.add_argument("--name", required=True)
    cu.add_argument("--role", default="owner", choices=["owner", "director", "admin", "senior", "manager"])
    cu.add_argument("--password", help="если не указан, спросит")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        from .main import create_app

        watchdog(args.port)
        uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=True, forwarded_allow_ips="*")
    elif args.cmd == "create-user":
        from .auth import hash_password
        from .db import init_engine, session_scope
        from .models import User

        init_engine()
        password = args.password or getpass.getpass("Пароль: ")
        if len(password) < 6:
            sys.exit("Пароль от 6 символов")
        with session_scope() as s:
            if s.scalar(select(User).where(User.login == args.login.lower())):
                sys.exit("Такой логин уже есть")
            s.add(User(login=args.login.lower(), name=args.name, role=args.role, password_hash=hash_password(password)))
        print("Готово:", args.login, args.role)


if __name__ == "__main__":
    main()
