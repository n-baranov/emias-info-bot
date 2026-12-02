"""Точка входа: загрузка конфигурации, клиент ЕМИАС, Telegram-бот."""
from __future__ import annotations

import logging

from telegram import BotCommand

from config import load_config, BASE_DIR
from emias import EmiasClient
from bot import build_application


async def _post_init(app):
    await app.bot.set_my_commands([
        BotCommand("start", "Начать запись к врачу"),
        BotCommand("login", "Войти в mos.ru"),
        BotCommand("status", "Статус поиска и записей"),
        BotCommand("stop", "Отменить текущую задачу"),
    ])


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    cfg = load_config()
    token_path = cfg.get("token_path", str(BASE_DIR / "tokens.json"))
    client = EmiasClient(token_path, proxy=cfg.get("proxy"))
    app = build_application(client, cfg)
    app.post_init = _post_init
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
