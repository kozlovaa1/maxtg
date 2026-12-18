# MAX to Telegram relay bot

> Пересылает новые сообщения из выбранных чатов MAX в Telegram и синхронизирует их редактирование и удаление.

Проект основан на [chsrdev/maxtg](https://github.com/chsrdev/maxtg). Один образ можно запускать несколькими Compose-сервисами: у каждого свои токены, маршруты и база соответствий сообщений.

Клиент подключается к `wss://api.oneme.ru/websocket` и обрабатывает бинарные сообщения MAX с MessagePack и LZ4.

## Возможности

- Текст, фото и альбомы, документы, аудио, видео и голосовые сообщения.
- Поддержка пересланных сообщений. Например, если в отслеживаемый чат переслали DOCX, бот может отправить его в Telegram как документ.
- Маршрутизация через общий `TG_CHAT_ID` и карту `TG_CHAT_MAP`. Для личных диалогов можно указать отдельный чат.
- Редактирование текста или подписи в Telegram без создания дубля.
- Удаление всех Telegram-частей исходного MAX-сообщения.
- Устойчивое SQLite-сопоставление MAX → Telegram и безопасная обработка повторных событий.
- Metadata-only мониторинг через `MONITOR_ID`.

## Быстрый запуск

Требуются Python 3.11, аккаунт MAX и Telegram-бот от [@BotFather](https://t.me/BotFather).

Получите `MAX_TOKEN` по [инструкции](docs/max-token.md): сообщение авторизации можно обработать в [декодере](https://ak-net.ru/max-token-decoder) в браузере.

```bash
pip install -r requirements.txt
```

Создайте `.env`:

```env
MAX_TOKEN=token_from_max
MAX_CHAT_IDS=-71032535556121,-72646267836456
TG_BOT_TOKEN=telegram_bot_token
TG_CHAT_ID=-1009999999999
TG_CHAT_MAP=-71032535556121:-1001111111111
TG_PRIVATE_CHAT_ID=-1002222222222
MONITOR_ID=-1003333333333
MONITOR_DEBUG=0
MESSAGE_MAP_DB_PATH=./data/message-map.sqlite3
```

Запустите сервис:

```bash
python starter.py
```

## Конфигурация

| Переменная | Назначение |
|---|---|
| `MAX_TOKEN` | Токен неофициального клиента MAX |
| `MAX_CHAT_IDS` | MAX chat IDs через запятую; поддерживает строки и комментарии `#` |
| `TG_BOT_TOKEN` | Токен Telegram-бота |
| `TG_CHAT_ID` | Telegram target по умолчанию |
| `TG_CHAT_MAP` | Маршруты `max_chat_id:telegram_chat_id` через запятую |
| `TG_PRIVATE_CHAT_ID` | Необязательный общий Telegram target для подтверждённых личных диалогов MAX (`DIALOG`) |
| `MONITOR_ID` | Необязательный target служебных уведомлений |
| `MONITOR_DEBUG` | `1` включает metadata-only диагностику каждого события |
| `MESSAGE_MAP_DB_PATH` | SQLite mapping; локально по умолчанию `./data/message-map.sqlite3` |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARN` или `ERROR` |

`TG_PRIVATE_CHAT_ID` по умолчанию выключен: пустое или отсутствующее значение не меняет старую маршрутизацию. При его включении target нового сообщения выбирается в таком порядке: точный `TG_CHAT_MAP` → подтверждённый личный `DIALOG` в `TG_PRIVATE_CHAT_ID` → явно отслеживаемый `MAX_CHAT_IDS` в `TG_CHAT_ID` → игнорирование.

Если Telegram окончательно отказал в удалении пересланной публикации, бот отправляет в `TG_PRIVATE_CHAT_ID` просьбу удалить её вручную со ссылкой. Для ссылок на закрытый канал получателю нужен доступ к этому каналу. Сообщения, удаление которых завершилось ошибкой ранее, автоматически повторно не обрабатываются.

Личные сообщения в обоих направлениях пересылаются без фильтра по sender. Только подтверждённый `DIALOG` получает broad route: группы, каналы и чаты с неизвестным типом без явного маршрута игнорируются. Это fail-closed правило защищает от случайной пересылки. Включение опции отправляет содержимое личных сообщений в указанный Telegram-чат, поэтому выдавайте доступ к нему осознанно.

Чат из `TG_CHAT_MAP` считается отслеживаемым без дублирования в `MAX_CHAT_IDS`. Для чата только из `MAX_CHAT_IDS` используется `TG_CHAT_ID`. Уже проигнорированные сообщения не пересылаются задним числом; для созданного сообщения target сохраняется, поэтому его последующие edit/delete не меняются при обновлении маршрутов. `docker-compose.example.yml` уже читает `.env` и структурного изменения не требует.

MAX chat id можно взять из URL на [web.max.ru](https://web.max.ru). ID приватного Telegram-канала обычно начинается с `-100`; боту нужны права на публикацию и удаление его сообщений.

## Docker Compose

Требуются Docker и Docker Compose v2. Рабочий `docker-compose.yml` локален и не хранится в Git.

```bash
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build maxtg_bot
docker compose ps maxtg_bot
docker logs --tail 200 maxtg_bot
```

Код копируется в image, поэтому после изменения исходников сервис нужно пересоздать:

```bash
docker compose up -d --build --force-recreate maxtg_bot
```

После изменения env-файла достаточно recreate без build:

```bash
docker compose up -d --force-recreate maxtg_bot
```

Каждый production-сервис использует отдельный named volume на `/data`. Обычные `up --force-recreate` и `docker compose down` сохраняют mapping; `docker compose down -v` удаляет его. Смена Compose project name создаёт другой набор volumes.

## Редактирование и удаление

- Синхронизация работает только для сообщений, созданных после включения mapping; backfill старой истории отсутствует.
- Бот редактирует первую отправленную часть сообщения. Для текста он вызывает `editMessageText`, для подписи к вложению — `editMessageCaption`.
- Замена состава/самих вложений не поддерживается и не создаёт новое сообщение.
- Повторные и устаревшие MAX-события не создают дубликаты; tombstone удаления не позволяет восстановить сообщение replay-событием.
- Для сообщений старше 48 часов бот проверяет тип получателя через Telegram API и пытается удалить публикации в каналах; Telegram может отказать в удалении. Временные ошибки повторяются, постоянные завершаются как terminal failure. Для остальных чатов действует ограничение 48 часов.
- Неоднозначный timeout после create не повторяет отправку автоматически: это защищает от дубля, но может потребовать ручной проверки.

## Данные и резервное копирование

SQLite хранит только IDs, revisions, fingerprints и служебные состояния — без текста, caption, attachment URL и токенов. Для работающей базы используйте SQLite backup API, а не обычное копирование файла вместе с WAL/SHM:

```bash
docker exec maxtg_bot python -c "import sqlite3; s=sqlite3.connect('/data/message-map.sqlite3'); d=sqlite3.connect('/data/message-map.backup.sqlite3'); s.backup(d); d.close(); s.close()"
docker cp maxtg_bot:/data/message-map.backup.sqlite3 ./message-map.backup.sqlite3
```

Файлы `*.sqlite3` и их sidecar-файлы исключены из Git и Docker build context.

## Проверка

Для проверки декодера нужен Node.js.

```bash
python -m unittest discover -s tests
node tests/test_token_decoder.js
docker compose config --quiet
```

Для ручной проверки отправьте новое сообщение в тестовый MAX-чат, дважды измените его и удалите. В Telegram должен измениться тот же post, а после удаления не должно остаться его частей.

## Документация

| Раздел | Содержание |
|---|---|
| [Получение MAX_TOKEN](docs/max-token.md) | Авторизация и использование декодера |
| [Конфигурация](#конфигурация) | Переменные окружения и маршрутизация |
| [Docker Compose](#docker-compose) | Запуск, recreate и persistent volume |
| [Вложения](docs/attachments.md) | Пересланные файлы, лимиты и диагностика по журналу |
| [Редактирование и удаление](#редактирование-и-удаление) | Lifecycle и ограничения |
| [Данные и резервное копирование](#данные-и-резервное-копирование) | SQLite и backup |

## Ограничения

Клиент MAX, авторизация и бинарный протокол неофициальны и могут меняться без предупреждения. Если вместо вложения пришло его имя, см. [«Необработанные файлы»](docs/attachments.md#необработанные-файлы).

## Лицензия

В репозитории есть [текст GNU GPL версии 3](LICENSE). Перед распространением проверьте условия исходного проекта.
