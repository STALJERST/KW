import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models import Conversation, ConversationParticipant, Message
import app.main as main_module

pytestmark = pytest.mark.asyncio


async def register_and_login(client, username: str, email: str) -> str:
    response = await client.post("/api/auth/register", json={
        "username": username,
        "email": email,
        "name": username.title(),
        "password": "a-test-password-123",
    })
    assert response.status_code == 202
    login = await client.post("/api/auth/login", json={"login": username, "password": "a-test-password-123"})
    assert login.status_code == 200
    return login.json()["access_token"]


async def test_users_can_register_and_sign_in(client):
    alice_token = await register_and_login(client, "alice", "alice@example.test")
    bob_token = await register_and_login(client, "bob", "bob@example.test")

    alice = await client.get("/api/users/me", headers={"Authorization": f"Bearer {alice_token}"})
    bob = await client.get("/api/users/me", headers={"Authorization": f"Bearer {bob_token}"})

    assert alice.status_code == 200
    assert alice.json()["username"] == "alice"
    assert bob.status_code == 200
    assert bob.json()["username"] == "bob"

    # A duplicate email returns a generic registration response.
    conflict = await client.post("/api/auth/register", json={
        "username": "alice_copy", "email": "alice@example.test", "name": "Alice Copy",
        "password": "a-test-password-123",
    })
    assert conflict.status_code == 202
    assert conflict.json() == {"message": "If the details are available, the account is ready. Try signing in."}
    rejected_login = await client.post("/api/auth/login", json={
        "login": "alice_copy", "password": "a-test-password-123",
    })
    assert rejected_login.status_code == 401


async def test_message_can_have_uploadable_and_downloadable_attachment(client):
    token = await register_and_login(client, "alice", "alice@example.test")
    await register_and_login(client, "bob", "bob@example.test")
    headers = {"Authorization": f"Bearer {token}"}

    conversation = await client.post("/api/conversations", headers=headers, json={
        "title": "Test chat", "type": "direct", "usernames": ["bob"],
    })
    assert conversation.status_code == 201
    conversation_id = conversation.json()["conversation_id"]

    sent = await client.post(f"/api/conversations/{conversation_id}/messages", headers=headers,
                             json={"content": "Attachment test"})
    assert sent.status_code == 201
    message_id = sent.json()["message_id"]

    payload = b"test attachment data\n"
    initialized = await client.post(f"/api/messages/{message_id}/attachments", headers=headers, json={
        "file_name": "note.txt", "mime_type": "text/plain", "size_byte": len(payload),
    })
    assert initialized.status_code == 201
    upload_id = initialized.json()["upload_id"]

    uploaded = await client.put(f"/api/attachments/uploads/{upload_id}", headers={
        **headers, "Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
        "Content-Type": "application/octet-stream",
    }, content=payload)
    assert uploaded.status_code == 200
    assert uploaded.json()["received_byte"] == len(payload)

    completed = await client.post(f"/api/attachments/uploads/{upload_id}/complete", headers=headers, json={})
    assert completed.status_code == 201
    attachment_id = completed.json()["attachment_id"]

    history = await client.get(f"/api/conversations/{conversation_id}/messages", headers=headers)
    assert history.status_code == 200
    assert history.json()[0]["content"] == "Attachment test"
    assert history.json()[0]["attachments"][0]["file_name"] == "note.txt"

    downloaded = await client.get(f"/api/attachments/{attachment_id}/download", headers=headers)
    assert downloaded.status_code == 200
    assert downloaded.content == payload

    # Aggregation with CTEs, GROUP BY/HAVING and ROW_NUMBER ranking.
    report = await client.get("/api/analytics/conversation-activity", headers=headers, params={
        "start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z", "min_messages": 1,
    })
    assert report.status_code == 200
    assert report.json()[0]["message_count"] == 1
    assert report.json()[0]["sender_count"] == 1
    assert report.json()[0]["attachment_count"] == 1
    assert report.json()[0]["activity_rank"] == 1
    # Optimistic locking accepts the current version and rejects stale writes.
    updated = await client.put(f"/api/conversations/{conversation_id}", headers=headers, json={
        "title": "Renamed chat", "expected_version": 1,
    })
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    stale = await client.put(f"/api/conversations/{conversation_id}", headers=headers, json={
        "title": "Lost update", "expected_version": 1,
    })
    assert stale.status_code == 409

    bob_token = await client.post("/api/auth/login", json={
        "login": "bob", "password": "a-test-password-123",
    })
    bob_headers = {"Authorization": f"Bearer {bob_token.json()['access_token']}"}
    forbidden_update = await client.put(f"/api/conversations/{conversation_id}", headers=bob_headers, json={
        "title": "Not owner", "expected_version": 2,
    })
    assert forbidden_update.status_code == 403
    forbidden_delete = await client.delete(f"/api/conversations/{conversation_id}", headers=bob_headers)
    assert forbidden_delete.status_code == 403

    deleted = await client.delete(f"/api/conversations/{conversation_id}", headers=headers)
    assert deleted.status_code == 204
    deleted_history = await client.get(f"/api/conversations/{conversation_id}/messages", headers=headers)
    assert deleted_history.status_code == 404
    assert list(main_module.UPLOAD_DIR.iterdir()) == []


async def test_invalid_conversation_creation_leaves_no_partial_rows(client):
    unauthenticated = await client.get("/api/users/me")
    assert unauthenticated.status_code == 401
    token = await register_and_login(client, "alice", "alice@example.test")
    headers = {"Authorization": f"Bearer {token}"}
    wrong_participant_count = await client.post("/api/conversations", headers=headers, json={
        "title": "Invalid direct", "type": "direct", "usernames": [],
    })
    assert wrong_participant_count.status_code == 422
    response = await client.post("/api/conversations", headers=headers, json={
        "title": "Invalid", "type": "group", "usernames": ["missing-user"],
    })
    assert response.status_code == 404
    conversations = await client.get("/api/conversations", headers=headers)
    assert conversations.status_code == 200
    assert conversations.json() == []
    invalid_range = await client.get("/api/analytics/conversation-activity", headers=headers, params={
        "start": "2026-01-02T00:00:00Z", "end": "2026-01-01T00:00:00Z",
    })
    assert invalid_range.status_code == 422


async def test_http_rate_limit_blocks_the_thirteenth_request(client):
    for _ in range(12):
        response = await client.get("/api/users/me")
        assert response.status_code == 401
    blocked = await client.get("/api/users/me")
    assert blocked.status_code == 429


async def test_foreign_key_failure_rolls_back_message_insert(client):
    async with main_module.SessionLocal() as session:
        session.add(Message(conversation_id=999999, sender_id=999999, content="invalid foreign keys"))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()
        count = await session.scalar(select(func.count(Message.message_id)))
        assert count == 0


async def test_conversation_and_participants_rollback_together_on_duplicate_link(client):
    alice_token = await register_and_login(client, "alice", "alice@example.test")
    bob_token = await register_and_login(client, "bob", "bob@example.test")
    alice = (await client.get("/api/users/me", headers={"Authorization": f"Bearer {alice_token}"})).json()
    bob = (await client.get("/api/users/me", headers={"Authorization": f"Bearer {bob_token}"})).json()

    async with main_module.SessionLocal() as session:
        conversation = Conversation(title="Will roll back", type="group")
        session.add(conversation)
        await session.flush()
        session.add_all([
            ConversationParticipant(conversation_id=conversation.conversation_id, user_id=alice["user_id"], role="owner"),
            ConversationParticipant(conversation_id=conversation.conversation_id, user_id=alice["user_id"], role="member"),
            ConversationParticipant(conversation_id=conversation.conversation_id, user_id=bob["user_id"], role="member"),
        ])
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()
        assert await session.scalar(select(func.count(Conversation.conversation_id))) == 0


async def test_health_check_and_http_body_limit(client):
    health = await client.get("/health")
    assert health.status_code == 200

    oversized = await client.post("/api/auth/register", content=b"x" * (1024 * 1024 + 1),
                                  headers={"Content-Type": "application/json"})
    assert oversized.status_code == 413
