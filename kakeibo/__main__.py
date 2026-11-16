"""python -m kakeibo で起動する。"""
import logging

import discord

from .bot import KakeiboBot
from .config import load


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load()
    bot = KakeiboBot(cfg)
    try:
        bot.run(cfg.discord_token, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        raise SystemExit(
            "Message Content Intent が有効になっていません。\n"
            "Discord Developer Portal → Bot → Privileged Gateway Intents で MESSAGE CONTENT INTENT をONにするか、"
            ".env で UPLOAD_BY_MESSAGE=false にしてください（その場合は /receipt を使います）。"
        )


if __name__ == "__main__":
    main()
