# Dota 2 Patch & Client Monitor Telegram Bot

Телеграм-бот для мониторинга всех изменений клиента и веба Dota 2 (`muk-as/DOTA2_CLIENT`, `muk-as/DOTA2_WEB`, официальный Datafeed патчей и Steam News API):

- **Мониторинг изменений клиента**: публикует новые коммиты с изменёнными файлами и ссылками.
- **Авто-закрепление**: автоматически закрепляет в Telegram-группе выходы патчей, официальных новостей и **крупных** изменений клиента (по порогу файлов или ключевым файлам `npc_heroes`, `items.txt`, `client.dll` и т.д.).
- **Перевод через LLM**: переводит патчноуты и новости на русский язык через любой **OpenAI-compatible** API (OpenAI, OpenRouter, LM Studio, Ollama `/v1`) или **Anthropic Claude** API.
- **HTML-страница в стиле Dota 2**: генерирует автономный `.html` файл на русском языке с иконками героев/предметов и поиском, сохраняет в `output/` и отправляет в группу.

## Установка и запуск

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Заполните `.env`:
- `TELEGRAM_BOT_TOKEN` — токен от `@BotFather`
- `TELEGRAM_CHAT_ID` — ID группы (бот должен быть администратором с правом закреплять сообщения)
- `LLM_PROVIDER` (`openai` или `anthropic`) и соответствующий API-ключ (`OPENAI_API_KEY` / `ANTHROPIC_API_KEY`)

Запуск:
```powershell
python run.py
```

## Команды бота
- `/start` — справка
- `/status` — текущий статус мониторинга
- `/check_now` — принудительная проверка обновлений
- `/patch [версия]` — перевести и сгенерировать HTML для последнего или указанного патча (например `/patch 7.42a`)
