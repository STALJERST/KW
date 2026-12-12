# Simple Messenger

Простий месенджер без графічного інтерфейсу: REST API + WebSocket сервер на Python, окремий CLI-клієнт, PostgreSQL та TLS reverse proxy Caddy.

## Можливості

- Реєстрація з username, email, відображуваним ім'ям і паролем; пароль хешується Argon2id.
- Вхід через username **або** email. API не розкриває, чи існує email/username: реєстрація відповідає однаково `202`, а login повертає загальну помилку.
- Особисті та групові розмови, історія повідомлень, доставка подій через WebSocket.
- Оптимістичне редагування назви розмови, каскадне видалення розмови та звіт активності з CTE й ранжуванням.
- Вкладення передаються блоками до 1 MiB; загальний розмір одного файлу до 10 MiB, максимум 10 вкладень на повідомлення.
- PostgreSQL зберігає дані та метадані вкладень; вміст файлів розміщується у Docker volume.
- Caddy завершує TLS. Для `localhost` Caddy використовує власний локальний CA; для production домену автоматично отримує публічний сертифікат.

## Технологічний стек

- Python у контейнері сервера;
- FastAPI, Uvicorn, SQLAlchemy AsyncIO, asyncpg, Alembic, PostgreSQL.
- CLI: `requests`, `websockets`; тести: `pytest`, `pytest-asyncio`, `httpx`.
- Контейнеризація: Docker Compose; TLS reverse proxy: Caddy.

## Структура проєкту

- `server/app/` — API, моделі PostgreSQL, валідація та автентифікація.
- `server/migrations/` — ревізії Alembic.
- `server/tests/` — інтеграційні тести з PostgreSQL.
- `client/` — консольний клієнт без графічного інтерфейсу.
- `docs/` — ER-діаграма, опис схеми та SQL-запитів.
- `docker-compose.yml` — PostgreSQL, API і Caddy; `docker-compose.test.yml` — локальний доступ до PostgreSQL для тестів.

## Запуск локально

Потрібні Docker Desktop з Compose та Python 3.11+ для CLI-клієнта.

1. Скопіюйте `.env.example` у `.env` та замініть `JWT_SECRET` і `POSTGRES_PASSWORD` на різні випадкові секрети. Виконайте команду двічі й вставте значення у відповідні рядки `.env`:

   ```powershell
   python -c "import secrets; print(secrets.token_hex(48))"
   ```

2. Запустіть сервер із кореня репозиторію:

   ```powershell
   docker compose up --build -d
   docker compose ps
   ```

   API доступний через `https://localhost`. Caddy створює локальний кореневий сертифікат. Для перевірки з CLI експортуйте його:

   ```powershell
   New-Item -ItemType Directory -Force .certs | Out-Null
   docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt .certs/caddy-root.crt
   ```

   `.certs` та `.env` виключені з Git. Клієнт використовує `.certs/caddy-root.crt` автоматично. Для браузерних/інших клієнтів встановіть цей CA як довірений лише на локальній машині розробника.

3. Створіть окреме Python-середовище для клієнта:

   ```powershell
   py -3 -m venv client/.venv
   .\client\.venv\Scripts\Activate.ps1
   pip install -r client/requirements.txt
   ```

4. Зареєструйте обліковий запис, потім увійдіть. Під час старту API застосовує версійовані міграції Alembic. Для старої бази з таблицями попередньої версії початкова міграція визначає наявну схему як baseline і додає наступні зміни, не видаляючи дані. Частково створена схема зупиняє міграцію з помилкою для ручної перевірки.

   Для реєстрації відповідь завжди однакова; якщо username/email зайняті, команда не розкриває, яке саме поле конфліктує. Спробуйте увійти, щоб перевірити облікові дані.

   ```powershell
   python -m client register --username alice --email alice@example.test --name "Alice Doe"
   python -m client login --login alice --token-file .token
   ```

   Команда `login` запитає пароль приховано з консолі. CLI надалі читає токен з `.token`.

5. Приклади:

   ```powershell
   python -m client conversations
   python -m client create-conversation --title "Team" --type group --users bob,charlie
   python -m client update-conversation --conversation 1 --title "New title" --version 1
   python -m client activity --start 2026-01-01T00:00:00Z --end 2027-01-01T00:00:00Z
   python -m client send --conversation 1 --text "Привіт!" --file .\photo.png
   python -m client history --conversation 1
   python -m client download --attachment 1 --output .\photo-downloaded.png
   python -m client delete-conversation --conversation 1
   python -m client listen
   ```

   `listen` підтримує відкриті WebSocket-з'єднання та виводить отримані події у консоль. Для іншого шляху до CA задайте `MESSENGER_CA_CERT`; для локальної діагностики можна вказати `MESSENGER_CA_CERT=false` (не використовуйте це для production).

## Production TLS

Вкажіть у `.env` `PUBLIC_DOMAIN=chat.example.com`, `ACME_EMAIL=ops@example.com`, відкрийте TCP порти 80 і 443 на сервері, потім перезапустіть `docker compose up -d`. Caddyfile перемикається на ACME TLS і автоматично видає/оновлює сертифікат. Зберігайте `.env` і Docker volumes у захищеному місці; налаштуйте резервне копіювання PostgreSQL та `uploads`.

## Міграції

Міграції виконуються Alembic під час старту API, до запуску Uvicorn. Ревізії лежать у `server/migrations/versions/`. `0001_initial` створює початкові таблиці на чистій базі та розпізнає повну схему попереднього `create_all`; `0002_integrity` додає CHECK-обмеження, індекс учасників і версію розмови. Після зміни моделей з каталогу `server` та з налаштованим `DATABASE_URL` створіть ревізію командою `python -m alembic revision --autogenerate -m "опис зміни"`, перевірте її SQL, додайте файл у Git і застосуйте через `python -m alembic upgrade head`. `python -m alembic check` перевіряє, чи схема відповідає моделям.

Усі маршрути API, окрім реєстрації/входу та health, вимагають Bearer JWT. Сервер обмежує HTTP запити до 1 MiB та застосовує rolling-window ліміт 12 запитів на 7 секунд за IP до входу / за ідентифікатором користувача після входу; WebSocket-повідомлення мають такий самий ліміт. Лічильник зберігається в пам'яті єдиного процесу API. Повідомлення — до 2048 Unicode символів.

## PostgreSQL інтеграційні тести

Тести працюють лише з окремою PostgreSQL базою, назва якої закінчується на `_test`; fixture відмовиться запускатися з іншою назвою.

1. Встановіть тестові залежності та запустіть PostgreSQL із локальним портом:

   ```powershell
   pip install -r server/requirements-dev.txt
   docker compose -f docker-compose.yml -f docker-compose.test.yml up -d db
   ```

2. Створіть тестову базу (виконати один раз):

   ```powershell
   docker compose -f docker-compose.yml -f docker-compose.test.yml exec db psql -U messenger -d postgres -c "CREATE DATABASE messenger_test OWNER messenger;"
   ```

3. Задайте `TEST_DATABASE_URL`, використавши пароль `POSTGRES_PASSWORD` зі свого `.env`, і запустіть тести:

   ```powershell
   $env:TEST_DATABASE_URL = "postgresql+asyncpg://messenger:<POSTGRES_PASSWORD>@localhost:5433/messenger_test"
   pytest -q server/tests
   pytest -q server/tests/test_messenger.py
   ```

   Тести охоплюють користувачів, дубль email, створення розмови й повідомлення з вкладенням, скачування файла, оновлення з оптимістичним блокуванням, каскадне видалення, аналітичний звіт, rate limit, обмеження HTTP-тіла та rollback при порушенні FK/унікальності зв'язку.

   `pytest.ini` автоматично показує покриття та завершує запуск помилкою, якщо воно нижче 70%.

## Схема даних

`User` (`user_id`, `name_id`, `username`, `email`, `password_hash`, `created_at`); `Conversation` (`conversation_id`, `title`, `type`, `version`); `ConversationParticipant` (`conversation_id`, `user_id`, `role`, `join_at`); `Message` (`message_id`, `conversation_id`, `sender_id`, `content`, `sent_at`); `Attachment` (`attachment_id`, `message_id`, `file_name`, `mime_type`, `size_byte`, `storage_key`). `CHECK`, PK, FK, UNIQUE та індекси описані в [docs/schema.md](docs/schema.md), складний аналітичний запит — у [docs/queries.md](docs/queries.md). `name_id` є відображуваним ім'ям. Username та email нормалізуються до нижнього регістру; email не повертається у відповіді реєстрації.

## Перевірка й адміністрування

Переглянути логи: `docker compose logs -f api caddy`. Зупинити: `docker compose down`. Дані зберігаються у volumes і переживають зупинку. `docker compose down -v` видаляє базу та вкладення.
