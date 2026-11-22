import asyncio
import json
import os
import re
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path

import jwt
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .db import SessionLocal, engine, get_db
from .models import Attachment, Conversation, ConversationParticipant, Message, User
from .schemas import AttachmentInitIn, ConversationIn, ConversationUpdateIn, LoginIn, MessageIn, RegisterIn
from .security import JWT_SECRET, decode_token, hash_password, make_token, verify_password

api = FastAPI(title="Simple Messenger API", version="1.0.0")
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", "./data/uploads"))
CHUNK_SIZE = 1024 * 1024
MAX_MESSAGE_ATTACHMENTS = 10
MAX_CONNECTIONS = int(os.environ.get("MAX_CONNECTIONS", "10000"))
active_uploads: dict[str, dict] = {}
connection_lock = asyncio.Lock()
active_connections = 0
connection_manager: dict[int, set[WebSocket]] = defaultdict(set)
upload_lock = asyncio.Lock()
rate_buckets: dict[str, deque[float]] = defaultdict(deque)
rate_lock = asyncio.Lock()
dummy_hash = hash_password("not-a-real-user-password")


def fail(status: int, detail: str):
    raise HTTPException(status_code=status, detail=detail)


def user_dict(user: User) -> dict:
    return {"user_id": user.user_id, "name_id": user.name_id, "username": user.username, "email": user.email, "created_at": user.created_at.isoformat()}


def attachment_dict(item: Attachment) -> dict:
    return {"attachment_id": item.attachment_id, "file_name": item.file_name, "mime_type": item.mime_type, "size_byte": item.size_byte}


def message_dict(message: Message, attachments: list[Attachment] | None = None) -> dict:
    return {"message_id": message.message_id, "conversation_id": message.conversation_id, "sender_id": message.sender_id,
            "content": message.content, "sent_at": message.sent_at.isoformat(),
            "attachments": [attachment_dict(item) for item in (attachments if attachments is not None else message.attachments)]}


async def is_member(db: AsyncSession, conversation_id: int, user_id: int) -> bool:
    result = await db.scalar(select(ConversationParticipant.user_id).where(
        ConversationParticipant.conversation_id == conversation_id, ConversationParticipant.user_id == user_id))
    return result is not None


async def require_user(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        fail(401, "Authentication required")
    try:
        user_id = decode_token(header[7:].strip())
    except (jwt.PyJWTError, ValueError, KeyError):
        fail(401, "Authentication required")
    user = await db.get(User, user_id)
    if user is None:
        fail(401, "Authentication required")
    return user


async def check_rate(identity: str) -> bool:
    now = time.monotonic()
    cutoff = now - 7
    async with rate_lock:
        bucket = rate_buckets[identity]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= 12:
            return False
        bucket.append(now)
        # Bound memory if many distinct unauthenticated IPs visit the server.
        if len(rate_buckets) > 20_000:
            for key in list(rate_buckets):
                entries = rate_buckets[key]
                while entries and entries[0] <= cutoff:
                    entries.popleft()
                if not entries:
                    rate_buckets.pop(key, None)
        return True


async def broadcast(user_ids: list[int], event: dict):
    message = json.dumps(event, ensure_ascii=False)
    sockets = [socket for user_id in set(user_ids) for socket in list(connection_manager.get(user_id, set()))]
    if not sockets:
        return
    results = await asyncio.gather(*(socket.send_text(message) for socket in sockets), return_exceptions=True)
    for socket, result in zip(sockets, results):
        if isinstance(result, Exception):
            for user_id in list(connection_manager):
                connection_manager[user_id].discard(socket)


async def participants_for(db: AsyncSession, conversation_id: int) -> list[int]:
    result = await db.scalars(select(ConversationParticipant.user_id).where(ConversationParticipant.conversation_id == conversation_id))
    return list(result.all())


@api.on_event("startup")
async def startup():
    if len(JWT_SECRET) < 32:
        raise RuntimeError("JWT_SECRET must contain at least 32 characters")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    for stale in UPLOAD_DIR.glob(".upload-*"):
        stale.unlink(missing_ok=True)


@api.on_event("shutdown")
async def shutdown():
    await engine.dispose()


@api.get("/health")
async def health():
    try:
        async with SessionLocal() as db:
            await db.execute(select(1))
    except Exception:
        fail(503, "Service not ready")
    return {"status": "ok"}


@api.post("/api/auth/register", status_code=202)
async def register(data: RegisterIn, db: AsyncSession = Depends(get_db)):
    # Deliberately identical status and body whether either unique field is taken.
    user = User(name_id=data.name.strip(), username=data.username.lower(), email=data.email,
                password_hash=hash_password(data.password))
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
    return {"message": "If the details are available, the account is ready. Try signing in."}


@api.post("/api/auth/login")
async def login(data: LoginIn, db: AsyncSession = Depends(get_db)):
    login_value = data.login.strip().lower()
    user = await db.scalar(select(User).where((User.username == login_value) | (User.email == login_value)))
    if not verify_password(data.password, user.password_hash if user else dummy_hash) or user is None:
        fail(401, "Invalid login or password")
    return {"access_token": make_token(user.user_id), "token_type": "bearer", "expires_in": int(os.environ.get("JWT_EXPIRE_MINUTES", "1440")) * 60}


@api.get("/api/users/me")
async def me(user: User = Depends(require_user)):
    return user_dict(user)


@api.post("/api/conversations", status_code=201)
async def create_conversation(data: ConversationIn, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    usernames = list(dict.fromkeys(name.strip().lower() for name in data.usernames if name.strip()))
    if user.username in usernames:
        usernames.remove(user.username)
    if data.type == "direct" and len(usernames) != 1:
        fail(422, "A direct conversation requires one other username")
    if data.type == "group" and len(usernames) < 1:
        fail(422, "A group conversation requires at least one other username")
    users = list((await db.scalars(select(User).where(User.username.in_(usernames)))).all()) if usernames else []
    if len(users) != len(usernames):
        fail(404, "One or more participants were not found")
    conversation = Conversation(title=(data.title.strip() or (users[0].name_id if data.type == "direct" else "Group"))[:120], type=data.type)
    db.add(conversation)
    await db.flush()
    db.add(ConversationParticipant(conversation_id=conversation.conversation_id, user_id=user.user_id, role="owner"))
    db.add_all(ConversationParticipant(conversation_id=conversation.conversation_id, user_id=other.user_id, role="member") for other in users)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        fail(409, "Conversation could not be created; reload participants and retry")
    return {"conversation_id": conversation.conversation_id, "title": conversation.title, "type": conversation.type,
            "version": conversation.version, "participants": [user.user_id] + [other.user_id for other in users]}


@api.put("/api/conversations/{conversation_id}")
async def update_conversation(conversation_id: int, data: ConversationUpdateIn,
                              user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    role = await db.scalar(select(ConversationParticipant.role).where(
        ConversationParticipant.conversation_id == conversation_id,
        ConversationParticipant.user_id == user.user_id,
    ))
    if role is None:
        fail(404, "Conversation not found")
    if role != "owner":
        fail(403, "Only the owner can update the conversation")
    title = data.title.strip()
    if not title:
        fail(422, "Title cannot be empty")
    result = await db.execute(
        update(Conversation)
        .where(Conversation.conversation_id == conversation_id, Conversation.version == data.expected_version)
        .values(title=title, version=Conversation.version + 1)
        .returning(Conversation.conversation_id, Conversation.title, Conversation.type, Conversation.version)
    )
    updated = result.one_or_none()
    if updated is None:
        await db.rollback()
        fail(409, "Conversation changed; reload it and retry")
    await db.commit()
    return {"conversation_id": updated.conversation_id, "title": updated.title,
            "type": updated.type, "version": updated.version}


@api.delete("/api/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: int, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    role = await db.scalar(select(ConversationParticipant.role).where(
        ConversationParticipant.conversation_id == conversation_id,
        ConversationParticipant.user_id == user.user_id,
    ))
    if role is None:
        fail(404, "Conversation not found")
    if role != "owner":
        fail(403, "Only the owner can delete the conversation")

    message_ids = list((await db.scalars(select(Message.message_id).where(
        Message.conversation_id == conversation_id))).all())
    storage_keys = list((await db.scalars(select(Attachment.storage_key).where(
        Attachment.message_id.in_(message_ids)))).all()) if message_ids else []
    await db.execute(delete(Conversation).where(Conversation.conversation_id == conversation_id))
    await db.commit()

    # Database cascades remove relational rows; remove corresponding files too.
    for storage_key in storage_keys:
        (UPLOAD_DIR / storage_key).unlink(missing_ok=True)
    async with upload_lock:
        pending_ids = [key for key, item in active_uploads.items() if item["message_id"] in set(message_ids)]
        for upload_id in pending_ids:
            active_uploads.pop(upload_id)["path"].unlink(missing_ok=True)
    return Response(status_code=204)


@api.get("/api/conversations")
async def list_conversations(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
                             user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(Conversation, ConversationParticipant.role, ConversationParticipant.join_at)
        .join(ConversationParticipant).where(ConversationParticipant.user_id == user.user_id)
        .order_by(Conversation.conversation_id.desc()).limit(limit).offset(offset))).all()
    return [{"conversation_id": conv.conversation_id, "title": conv.title, "type": conv.type,
             "version": conv.version, "role": role, "join_at": join_at.isoformat()}
            for conv, role, join_at in rows]


@api.post("/api/conversations/{conversation_id}/messages", status_code=201)
async def create_message(conversation_id: int, data: MessageIn, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    if not await is_member(db, conversation_id, user.user_id):
        fail(404, "Conversation not found")
    message = Message(conversation_id=conversation_id, sender_id=user.user_id, content=data.content)
    db.add(message)
    await db.commit()
    payload = message_dict(message, [])
    await broadcast(await participants_for(db, conversation_id), {"type": "message", "message": payload})
    return payload


@api.get("/api/conversations/{conversation_id}/messages")
async def list_messages(conversation_id: int, before: datetime | None = None, limit: int = Query(50, ge=1, le=100),
                       offset: int = Query(0, ge=0),
                       user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    if not await is_member(db, conversation_id, user.user_id):
        fail(404, "Conversation not found")
    stmt = select(Message).where(Message.conversation_id == conversation_id)
    if before is not None:
        stmt = stmt.where(Message.sent_at < before)
    messages = list((await db.scalars(stmt.order_by(Message.sent_at.desc(), Message.message_id.desc())
        .limit(limit).offset(offset))).all())
    if not messages:
        return []
    ids = [message.message_id for message in messages]
    attachments = (await db.scalars(select(Attachment).where(Attachment.message_id.in_(ids)))).all()
    grouped: dict[int, list[Attachment]] = defaultdict(list)
    for item in attachments:
        grouped[item.message_id].append(item)
    return [message_dict(message, grouped[message.message_id]) for message in reversed(messages)]


@api.get("/api/analytics/conversation-activity")
async def conversation_activity(start: datetime, end: datetime, min_messages: int = Query(1, ge=1),
                                limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
                                user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    if start >= end:
        fail(422, "start must be earlier than end")

    message_stats = (
        select(
            Message.conversation_id.label("conversation_id"),
            func.count(Message.message_id).label("message_count"),
            func.count(func.distinct(Message.sender_id)).label("sender_count"),
            func.max(Message.sent_at).label("last_message_at"),
        )
        .where(Message.sent_at >= start, Message.sent_at < end)
        .group_by(Message.conversation_id)
        .having(func.count(Message.message_id) >= min_messages)
        .cte("message_stats")
    )
    attachment_stats = (
        select(Message.conversation_id.label("conversation_id"),
               func.count(Attachment.attachment_id).label("attachment_count"))
        .join(Attachment, Attachment.message_id == Message.message_id)
        .where(Message.sent_at >= start, Message.sent_at < end)
        .group_by(Message.conversation_id)
        .cte("attachment_stats")
    )
    activity_rank = func.row_number().over(
        order_by=(message_stats.c.message_count.desc(), message_stats.c.last_message_at.desc())
    ).label("activity_rank")
    stmt = (
        select(Conversation.conversation_id, Conversation.title, Conversation.type,
               message_stats.c.message_count, message_stats.c.sender_count,
               func.coalesce(attachment_stats.c.attachment_count, 0).label("attachment_count"),
               message_stats.c.last_message_at, activity_rank)
        .join(ConversationParticipant, ConversationParticipant.conversation_id == Conversation.conversation_id)
        .join(message_stats, message_stats.c.conversation_id == Conversation.conversation_id)
        .outerjoin(attachment_stats, attachment_stats.c.conversation_id == Conversation.conversation_id)
        .where(ConversationParticipant.user_id == user.user_id)
        .order_by(message_stats.c.message_count.desc(), message_stats.c.last_message_at.desc())
        .limit(limit).offset(offset)
    )
    rows = (await db.execute(stmt)).mappings().all()
    return [{**row, "last_message_at": row["last_message_at"].isoformat(),
             "activity_rank": row["activity_rank"]} for row in rows]


@api.post("/api/messages/{message_id}/attachments", status_code=201)
async def start_upload(message_id: int, data: AttachmentInitIn, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    message = await db.get(Message, message_id)
    if message is None or not await is_member(db, message.conversation_id, user.user_id):
        fail(404, "Message not found")
    if message.sender_id != user.user_id:
        fail(403, "Only the sender can attach files")
    count = await db.scalar(select(func.count(Attachment.attachment_id)).where(Attachment.message_id == message_id)) or 0
    clean_name = re.split(r"[/\\]", data.file_name)[-1].strip()
    if not clean_name or any(ord(char) < 32 for char in clean_name):
        fail(422, "Invalid file name")
    async with upload_lock:
        expired_uploads = [key for key, item in active_uploads.items() if time.monotonic() - item["created_at"] > 3600]
        for key in expired_uploads:
            active_uploads.pop(key)["path"].unlink(missing_ok=True)
        pending = sum(1 for item in active_uploads.values() if item["message_id"] == message_id)
        if count + pending >= MAX_MESSAGE_ATTACHMENTS:
            fail(400, "A message can have at most 10 attachments")
        upload_id = uuid.uuid4().hex
        temp_path = UPLOAD_DIR / f".upload-{upload_id}"
        temp_path.touch(exist_ok=False)
        active_uploads[upload_id] = {"message_id": message_id, "user_id": user.user_id, "name": clean_name,
            "mime_type": data.mime_type, "size": data.size_byte, "received": 0, "path": temp_path, "created_at": time.monotonic()}
    return {"upload_id": upload_id, "chunk_size": CHUNK_SIZE, "expires_after_seconds": 3600}


@api.put("/api/attachments/uploads/{upload_id}")
async def upload_chunk(upload_id: str, request: Request, user: User = Depends(require_user)):
    upload = active_uploads.get(upload_id)
    if upload is not None and time.monotonic() - upload["created_at"] > 3600:
        active_uploads.pop(upload_id, None)
        upload["path"].unlink(missing_ok=True)
        upload = None
    if upload is None or upload["user_id"] != user.user_id:
        fail(404, "Upload not found")
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", request.headers.get("content-range", ""))
    if not match:
        fail(400, "Content-Range is required")
    start, end, total = map(int, match.groups())
    body = await request.body()
    if total != upload["size"] or start != upload["received"] or end < start or end - start + 1 != len(body) or len(body) > CHUNK_SIZE:
        fail(400, "Invalid chunk range or size")
    if end >= total:
        fail(400, "Chunk exceeds declared file size")
    with upload["path"].open("ab") as target:
        target.write(body)
    upload["received"] += len(body)
    return {"received_byte": upload["received"], "size_byte": total}


@api.post("/api/attachments/uploads/{upload_id}/complete", status_code=201)
async def complete_upload(upload_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    upload = active_uploads.get(upload_id)
    if upload is not None and time.monotonic() - upload["created_at"] > 3600:
        active_uploads.pop(upload_id, None)
        upload["path"].unlink(missing_ok=True)
        upload = None
    if upload is None or upload["user_id"] != user.user_id:
        fail(404, "Upload not found")
    if upload["received"] != upload["size"]:
        fail(400, "Upload is incomplete")
    message = await db.get(Message, upload["message_id"])
    if message is None:
        fail(404, "Message not found")
    storage_key = uuid.uuid4().hex
    final_path = UPLOAD_DIR / storage_key
    item = Attachment(message_id=message.message_id, file_name=upload["name"], mime_type=upload["mime_type"],
                      size_byte=upload["size"], storage_key=storage_key)
    db.add(item)
    await db.flush()
    os.replace(upload["path"], final_path)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        final_path.unlink(missing_ok=True)
        raise
    active_uploads.pop(upload_id, None)
    await broadcast(await participants_for(db, message.conversation_id), {"type": "attachment", "message_id": message.message_id, "attachment": attachment_dict(item)})
    return attachment_dict(item)


@api.get("/api/attachments/{attachment_id}/download")
async def download_attachment(attachment_id: int, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    item = await db.get(Attachment, attachment_id)
    if item is None:
        fail(404, "Attachment not found")
    message = await db.get(Message, item.message_id)
    if message is None or not await is_member(db, message.conversation_id, user.user_id):
        fail(404, "Attachment not found")
    path = UPLOAD_DIR / item.storage_key
    if not path.is_file():
        fail(404, "Attachment file not found")
    return FileResponse(path, media_type=item.mime_type, filename=item.file_name)


@api.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    global active_connections
    header = websocket.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        await websocket.close(code=4401)
        return
    try:
        user_id = decode_token(header[7:].strip())
    except (jwt.PyJWTError, ValueError, KeyError):
        await websocket.close(code=4401)
        return
    async with connection_lock:
        if active_connections >= MAX_CONNECTIONS:
            await websocket.close(code=4429, reason="Connection limit reached")
            return
        active_connections += 1
    await websocket.accept()
    connection_manager[user_id].add(websocket)
    try:
        async with SessionLocal() as db:
            if await db.get(User, user_id) is None:
                await websocket.close(code=4401)
                return
        while True:
            raw = await websocket.receive_text()
            if not await check_rate(f"user:{user_id}"):
                await websocket.send_json({"type": "error", "detail": "Rate limit exceeded"})
                await websocket.close(code=4429)
                break
            try:
                payload = json.loads(raw)
                if payload.get("type") != "message":
                    raise ValueError()
                data = MessageIn.model_validate({"content": payload.get("content", "")})
                conversation_id = int(payload["conversation_id"])
            except (ValueError, TypeError, KeyError):
                await websocket.send_json({"type": "error", "detail": "Invalid message payload"})
                continue
            async with SessionLocal() as db:
                if not await is_member(db, conversation_id, user_id):
                    await websocket.send_json({"type": "error", "detail": "Conversation not found"})
                    continue
                message = Message(conversation_id=conversation_id, sender_id=user_id, content=data.content)
                db.add(message)
                await db.commit()
                event = {"type": "message", "message": message_dict(message, [])}
                await broadcast(await participants_for(db, conversation_id), event)
    except WebSocketDisconnect:
        pass
    finally:
        connection_manager[user_id].discard(websocket)
        if not connection_manager[user_id]:
            connection_manager.pop(user_id, None)
        async with connection_lock:
            active_connections = max(0, active_connections - 1)


class BodyLimitMiddleware:
    def __init__(self, inner, limit=1024 * 1024):
        self.inner = inner
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        length = next((value for key, value in scope.get("headers", []) if key.lower() == b"content-length"), None)
        if length:
            try:
                if int(length) > self.limit:
                    return await JSONResponse({"detail": "Request body exceeds 1 MiB"}, status_code=413)(scope, receive, send)
            except ValueError:
                return await JSONResponse({"detail": "Invalid Content-Length"}, status_code=400)(scope, receive, send)
        chunks = []
        size = 0
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            chunk = event.get("body", b"")
            size += len(chunk)
            if size > self.limit:
                return await JSONResponse({"detail": "Request body exceeds 1 MiB"}, status_code=413)(scope, receive, send)
            chunks.append(chunk)
            if not event.get("more_body", False):
                break
        sent = False
        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return {"type": "http.disconnect"}
        await self.inner(scope, replay, send)


class RateLimitMiddleware:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/health":
            return await self.inner(scope, receive, send)
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        identity = "ip:" + (scope.get("client") or ("unknown",))[0]
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        if authorization.lower().startswith("bearer "):
            try:
                identity = "user:" + str(decode_token(authorization[7:].strip()))
            except (jwt.PyJWTError, ValueError, KeyError):
                pass
        if not await check_rate(identity):
            return await JSONResponse({"detail": "Rate limit exceeded"}, status_code=429, headers={"Retry-After": "7"})(scope, receive, send)
        await self.inner(scope, receive, send)


app = RateLimitMiddleware(BodyLimitMiddleware(api))
