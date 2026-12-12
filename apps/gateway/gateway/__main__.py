"""python -m gateway <command>

    serve                              run the HTTP service (HOST / PORT, default 0.0.0.0:8200)
    invite [N]                         print N one-use sign-up codes (GATEWAY_SIGNUP=invite)
    token <email> [--device NAME]      print a new API token, creating a password-less user if needed
    users                              every user with today's usage and budget
    budget <email> <tokens|default>    set one user's daily token budget
    disable <email> | enable <email>   disabling also revokes all the user's tokens
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time

from .auth import normalise_email
from .config import ConfigError, load_settings
from .limits import utc_day
from .store import Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gateway")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    p = sub.add_parser("invite")
    p.add_argument("count", nargs="?", type=int, default=1)
    p = sub.add_parser("token")
    p.add_argument("email")
    p.add_argument("--device")
    sub.add_parser("users")
    p = sub.add_parser("budget")
    p.add_argument("email")
    p.add_argument("tokens")
    for name in ("disable", "enable"):
        sub.add_parser(name).add_argument("email")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(require_upstream=args.command == "serve")
    except ConfigError as err:
        print(f"gateway: {err}", file=sys.stderr)
        return 2

    if args.command == "serve":
        return serve(settings)

    store = Store(settings.db_path)
    if args.command == "invite":
        for code in store.create_invites(max(1, min(args.count, 1000))):
            print(code)
        return 0
    if args.command == "users":
        print(f"{'id':>4}  {'email':<36} {'tokens today':>13} {'budget':>10}  state")
        for user, used in store.users(utc_day(time.time())):
            budget = settings.daily_tokens if user.daily_tokens is None else user.daily_tokens
            print(f"{user.id:>4}  {user.email:<36} {used.tokens:>13} {budget:>10}  {'disabled' if user.disabled else 'active'}")
        return 0

    email = normalise_email(args.email)
    if not email:
        print("gateway: not a valid email address", file=sys.stderr)
        return 2
    found = store.user_by_email(email)
    if args.command == "token":
        user = found[0] if found else store.create_user(email, None)
        print(store.issue_token(user.id, args.device or "cli"))
        return 0
    if not found:
        print(f"gateway: no user {email}", file=sys.stderr)
        return 1
    user = found[0]
    if args.command == "budget":
        if args.tokens == "default":
            store.set_budget(user.id, None)
        elif args.tokens.isdigit():
            store.set_budget(user.id, int(args.tokens))
        else:
            print("gateway: budget must be a whole number of tokens or `default`", file=sys.stderr)
            return 2
    else:
        store.set_disabled(user.id, args.command == "disable")
    print("ok")
    return 0


def serve(settings) -> int:
    import uvicorn

    from .app import JsonFormatter, create_app

    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    app = create_app(settings)
    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8200")),
                access_log=False, log_config=None, proxy_headers=settings.trust_proxy)
    return 0


if __name__ == "__main__":
    sys.exit(main())
