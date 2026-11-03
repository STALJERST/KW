# Схема бази даних

СУБД — PostgreSQL. ORM — SQLAlchemy 2 AsyncIO. Таблиці нормалізовані: дані користувачів, розмов, учасників, повідомлень і метадані файлів зберігаються окремо; зв'язок користувачів із розмовами винесений у таблицю `conversation_participants`.

## ER-діаграма

```mermaid
erDiagram
    USERS ||--o{ CONVERSATION_PARTICIPANTS : participates
    CONVERSATIONS ||--|{ CONVERSATION_PARTICIPANTS : has
    USERS ||--o{ MESSAGES : sends
    CONVERSATIONS ||--o{ MESSAGES : contains
    MESSAGES ||--o{ ATTACHMENTS : has

    USERS {
        int user_id PK
        varchar name_id
        varchar username UK
        varchar email UK
        varchar password_hash
        timestamptz created_at
    }
    CONVERSATIONS {
        int conversation_id PK
        varchar title
        varchar type
        int version
    }
    CONVERSATION_PARTICIPANTS {
        int conversation_id PK,FK
        int user_id PK,FK
        varchar role
        timestamptz join_at
    }
    MESSAGES {
        int message_id PK
        int conversation_id FK
        int sender_id FK
        text content
        timestamptz sent_at
    }
    ATTACHMENTS {
        int attachment_id PK
        int message_id FK
        varchar file_name
        varchar mime_type
        bigint size_byte
        varchar storage_key UK
    }
```

## Таблиці

### `users`

Зберігає облікові записи. `name_id` є відображуваним ім'ям користувача.

| Стовпець | PostgreSQL | Обмеження / призначення |
|---|---|---|
| `user_id` | `INTEGER` | Primary key |
| `name_id` | `VARCHAR(100)` | NOT NULL; ім'я для показу |
| `username` | `VARCHAR(32)` | NOT NULL, унікальний індекс; від 3 символів |
| `email` | `VARCHAR(254)` | NOT NULL, унікальний індекс |
| `password_hash` | `VARCHAR(512)` | NOT NULL; Argon2id-хеш |
| `created_at` | `TIMESTAMP WITH TIME ZONE` | NOT NULL; задається застосунком у UTC |

### `conversations`

| Стовпець | PostgreSQL | Обмеження / призначення |
|---|---|---|
| `conversation_id` | `INTEGER` | Primary key |
| `title` | `VARCHAR(120)` | NOT NULL |
| `type` | `VARCHAR(16)` | NOT NULL, CHECK: `direct` або `group` |
| `version` | `INTEGER` | NOT NULL, CHECK > 0; оптимістичне блокування під час редагування |

### `conversation_participants`

Таблиця-зв'язка many-to-many. Composite primary key `(conversation_id, user_id)` не дозволяє двічі додати того самого користувача до розмови.

| Стовпець | PostgreSQL | Обмеження / призначення |
|---|---|---|
| `conversation_id` | `INTEGER` | Частина PK; FK → `conversations`, `ON DELETE CASCADE` |
| `user_id` | `INTEGER` | Частина PK; FK → `users`, `ON DELETE CASCADE` |
| `role` | `VARCHAR(16)` | NOT NULL, CHECK: `owner` або `member` |
| `join_at` | `TIMESTAMP WITH TIME ZONE` | NOT NULL; час приєднання |

Додатковий індекс `ix_conversation_participants_user_id` прискорює пошук розмов користувача.

### `messages`

| Стовпець | PostgreSQL | Обмеження / призначення |
|---|---|---|
| `message_id` | `INTEGER` | Primary key |
| `conversation_id` | `INTEGER` | NOT NULL, FK → `conversations`, CASCADE |
| `sender_id` | `INTEGER` | NOT NULL, FK → `users`, CASCADE |
| `content` | `TEXT` | NOT NULL, CHECK: не більше 2048 символів |
| `sent_at` | `TIMESTAMP WITH TIME ZONE` | NOT NULL; час у UTC |

Індекси за `conversation_id`, `sender_id` і `sent_at` підтримують читання історії та пошук повідомлень.

### `attachments`

| Стовпець | PostgreSQL | Обмеження / призначення |
|---|---|---|
| `attachment_id` | `INTEGER` | Primary key |
| `message_id` | `INTEGER` | NOT NULL, FK → `messages`, CASCADE |
| `file_name` | `VARCHAR(255)` | NOT NULL, CHECK непорожнє |
| `mime_type` | `VARCHAR(127)` | NOT NULL, CHECK непорожнє |
| `size_byte` | `BIGINT` | CHECK від 1 до 10 MiB |
| `storage_key` | `VARCHAR(64)` | NOT NULL, UNIQUE; випадковий ключ файла у Docker volume |

У PostgreSQL зберігаються лише метадані. Бінарний вміст зберігається у volume `uploads`, щоб не роздувати таблиці й резервні копії БД.

## Нормалізація та індекси

Схема відповідає 3НФ для наявних атрибутів: кожен неключовий стовпець описує свою сутність, а атрибути зв'язку користувача з розмовою (`role`, `join_at`) знаходяться у таблиці-зв'язці. Повторюваний список учасників не зберігається в одному стовпці. Файли винесені за межі БД, але кожен файл має рівно один рядок метаданих і належить одному повідомленню.

Індекси створені на унікальних username/email, зовнішніх ключах і даті повідомлення. У таблиці учасників індекс за `user_id` доповнює composite PK, який починається з `conversation_id`.

`CHECK`, `UNIQUE`, `NOT NULL`, PK та FK реалізовані в БД, а Pydantic додатково перевіряє API-вхідні дані. Ролі та типи лишаються `VARCHAR` із CHECK-обмеженнями, щоб не прив'язувати міграції до PostgreSQL ENUM.
