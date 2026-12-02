"""Manage hosted accounts from the deployment host."""

import argparse
import asyncio
from getpass import getpass

from dotenv import load_dotenv

load_dotenv()

import accounts  # noqa: E402
import db  # noqa: E402
import run_store  # noqa: E402


async def manage(args) -> None:
    if not db.is_postgres() or not accounts.origin():
        raise accounts.AccountError("请在配置了 PostgreSQL 和 STORY_PUBLIC_ORIGIN 的部署环境执行")
    try:
        if args.command == "invite":
            code = await accounts.issue_invite(is_admin=args.admin, hours=args.hours)
            print(f"{accounts.origin()}/#invite={code}")
        elif args.command == "reset-password":
            password = getpass("新密码：")
            if password != getpass("再次输入："):
                raise accounts.AccountError("两次密码不一致")
            await accounts.reset_password(args.username, password)
            print("密码已重置，现有登录会话已退出。")
        else:
            await accounts.claim_save(args.sid, args.username, args.from_user)
            print("存档已绑定到指定账号。")
    finally:
        await run_store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    invite = commands.add_parser("invite")
    invite.add_argument("--admin", action="store_true")
    invite.add_argument("--hours", type=int, default=48)
    reset = commands.add_parser("reset-password")
    reset.add_argument("username")
    claim = commands.add_parser("claim-save")
    claim.add_argument("sid")
    claim.add_argument("username")
    claim.add_argument("--from-user", default="default")
    try:
        asyncio.run(manage(parser.parse_args()))
    except accounts.AccountError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
