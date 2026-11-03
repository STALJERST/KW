# Запити до даних

API використовує SQLAlchemy Core/ORM expressions; SQL нижче показує еквівалентну логіку PostgreSQL.

## Простий запит 1: список розмов користувача

**Бізнес-питання:** до яких розмов належить поточний користувач і яка його роль?

```sql
SELECT c.conversation_id, c.title, c.type, cp.role, cp.join_at
FROM conversations AS c
JOIN conversation_participants AS cp
  ON cp.conversation_id = c.conversation_id
WHERE cp.user_id = :current_user_id
ORDER BY c.conversation_id DESC
LIMIT :limit OFFSET :offset;
```

Реалізовано в `GET /api/conversations?limit=50&offset=0`. Є фільтрація за користувачем, JOIN, сортування та пагінація.

## Простий запит 2: сторінка історії розмови

**Бізнес-питання:** які повідомлення належать розмові та де починається сторінка історії?

```sql
SELECT message_id, conversation_id, sender_id, content, sent_at
FROM messages
WHERE conversation_id = :conversation_id
  AND (:before IS NULL OR sent_at < :before)
ORDER BY sent_at DESC, message_id DESC
LIMIT :limit OFFSET :offset;
```

Реалізовано в `GET /api/conversations/{id}/messages`. Endpoint перевіряє членство, підтримує фільтр часу `before`, `LIMIT`, `OFFSET`, а в API повертає сторінку у хронологічному порядку. Метадані вкладень дочитуються окремим запитом для знайдених повідомлень.

## Аналітичний запит: активність розмов

**Бізнес-питання:** які розмови користувача були найактивнішими за період, скільки людей писали й скільки вкладень надіслали?

```sql
WITH message_stats AS (
    SELECT conversation_id,
           COUNT(message_id) AS message_count,
           COUNT(DISTINCT sender_id) AS sender_count,
           MAX(sent_at) AS last_message_at
    FROM messages
    WHERE sent_at >= :start AND sent_at < :end
    GROUP BY conversation_id
    HAVING COUNT(message_id) >= :min_messages
), attachment_stats AS (
    SELECT m.conversation_id, COUNT(a.attachment_id) AS attachment_count
    FROM messages AS m
    JOIN attachments AS a ON a.message_id = m.message_id
    WHERE m.sent_at >= :start AND m.sent_at < :end
    GROUP BY m.conversation_id
)
SELECT c.conversation_id, c.title, s.message_count, s.sender_count,
       COALESCE(a.attachment_count, 0) AS attachment_count,
       s.last_message_at,
       ROW_NUMBER() OVER (ORDER BY s.message_count DESC, s.last_message_at DESC) AS activity_rank
FROM conversations AS c
JOIN conversation_participants AS cp ON cp.conversation_id = c.conversation_id
JOIN message_stats AS s ON s.conversation_id = c.conversation_id
LEFT JOIN attachment_stats AS a ON a.conversation_id = c.conversation_id
WHERE cp.user_id = :current_user_id
ORDER BY s.message_count DESC, s.last_message_at DESC
LIMIT :limit OFFSET :offset;
```

Реалізовано як `GET /api/analytics/conversation-activity?start=...&end=...`. Запит використовує два CTE, агрегати `COUNT`/`MAX`, `GROUP BY`, `HAVING`, чотири пов'язані таблиці та віконну `ROW_NUMBER`. Діапазон часу напіввідкритий: `start` включено, `end` виключено.
