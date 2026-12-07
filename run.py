import asyncio
import logging

from bot.config import Settings
from bot.telegram_bot import DotaBotApp


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    settings = Settings()
    app = DotaBotApp(settings)
    asyncio.run(app.start())


if __name__ == "__main__":
    main()
