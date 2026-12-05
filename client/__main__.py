import argparse
import asyncio
import getpass
import json
import os
import ssl
import sys
from pathlib import Path

import requests
import websockets

BASE_URL = os.environ.get("MESSENGER_URL", "https://localhost").rstrip("/")
DEFAULT_TOKEN = Path(".token")


def verify_setting():
    value = os.environ.get("MESSENGER_CA_CERT")
    if value and value.lower() == "false":
        return False
    if value:
        return value
    local_ca = Path(".certs/caddy-root.crt")
    return str(local_ca) if local_ca.exists() else True


def token_from(path: str | None):
    token_path = Path(path) if path else DEFAULT_TOKEN
    if not token_path.exists():
        raise SystemExit(f"Token not found: {token_path}. Run login first.")
    return token_path.read_text(encoding="utf-8").strip()


def request(method: str, route: str, token: str | None = None, **kwargs):
    headers = kwargs.pop("headers", {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = requests.request(method, BASE_URL + route, headers=headers, verify=verify_setting(), timeout=60, **kwargs)
    if not response.ok:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        raise SystemExit(f"HTTP {response.status_code}: {detail}")
    return response


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def cmd_register(args):
    password = getpass.getpass("Password (at least 10 characters): ")
    if password != getpass.getpass("Repeat password: "):
        raise SystemExit("Passwords do not match")
    result = request("POST", "/api/auth/register", json={"username": args.username, "email": args.email, "name": args.name, "password": password})
    print_json(result.json())


def cmd_login(args):
    password = getpass.getpass("Password: ")
    result = request("POST", "/api/auth/login", json={"login": args.login, "password": password}).json()
    path = Path(args.token_file)
    path.write_text(result["access_token"], encoding="utf-8")
    print(f"Signed in. Token saved to {path}.")


def cmd_me(args):
    print_json(request("GET", "/api/users/me", token_from(args.token_file)).json())


def cmd_conversations(args):
    route = f"/api/conversations?limit={args.limit}&offset={args.offset}"
    print_json(request("GET", route, token_from(args.token_file)).json())


def cmd_create_conversation(args):
    usernames = [item.strip() for item in args.users.split(",") if item.strip()]
    body = {"title": args.title, "type": args.type, "usernames": usernames}
    print_json(request("POST", "/api/conversations", token_from(args.token_file), json=body).json())


def cmd_history(args):
    route = f"/api/conversations/{args.conversation}/messages?limit={args.limit}&offset={args.offset}"
    if args.before:
        route += "&before=" + requests.utils.quote(args.before)
    print_json(request("GET", route, token_from(args.token_file)).json())


def cmd_update_conversation(args):
    body = {"title": args.title, "expected_version": args.version}
    print_json(request("PUT", f"/api/conversations/{args.conversation}", token_from(args.token_file), json=body).json())


def cmd_delete_conversation(args):
    request("DELETE", f"/api/conversations/{args.conversation}", token_from(args.token_file))
    print(f"Deleted conversation {args.conversation}.")


def cmd_activity(args):
    route = f"/api/analytics/conversation-activity?start={requests.utils.quote(args.start)}&end={requests.utils.quote(args.end)}"
    route += f"&min_messages={args.min_messages}&limit={args.limit}&offset={args.offset}"
    print_json(request("GET", route, token_from(args.token_file)).json())


def cmd_download(args):
    token = token_from(args.token_file)
    response = requests.get(BASE_URL + f"/api/attachments/{args.attachment}/download",
                            headers={"Authorization": f"Bearer {token}"}, verify=verify_setting(), stream=True, timeout=60)
    if not response.ok:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        raise SystemExit(f"HTTP {response.status_code}: {detail}")
    path = Path(args.output)
    with path.open("wb") as target:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if chunk:
                target.write(chunk)
    print(f"Downloaded to {path}")


def cmd_send(args):
    token = token_from(args.token_file)
    if len(args.file) > 10:
        raise SystemExit("A message can have at most 10 attachments")
    message = request("POST", f"/api/conversations/{args.conversation}/messages", token, json={"content": args.text}).json()
    uploaded = []
    for file_path in args.file:
        path = Path(file_path)
        size = path.stat().st_size
        if size < 1 or size > 10 * 1024 * 1024:
            raise SystemExit(f"Attachment must be between 1 byte and 10 MiB: {path}")
        import mimetypes
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        upload = request("POST", f"/api/messages/{message['message_id']}/attachments", token,
                         json={"file_name": path.name, "mime_type": mime_type, "size_byte": size}).json()
        upload_id = upload["upload_id"]
        offset = 0
        with path.open("rb") as source:
            while True:
                chunk = source.read(upload["chunk_size"])
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                request("PUT", f"/api/attachments/uploads/{upload_id}", token, data=chunk,
                        headers={"Content-Range": f"bytes {offset}-{end}/{size}", "Content-Type": "application/octet-stream"})
                offset += len(chunk)
        uploaded.append(request("POST", f"/api/attachments/uploads/{upload_id}/complete", token, json={}).json())
    message["attachments"] = uploaded
    print_json(message)


async def listen_forever(token: str):
    address = BASE_URL.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/ws"
    verify = verify_setting()
    ssl_context = None
    if address.startswith("wss://"):
        ssl_context = ssl.create_default_context(cafile=verify if isinstance(verify, str) else None)
        if verify is False:
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
    async with websockets.connect(address, additional_headers={"Authorization": f"Bearer {token}"}, ssl=ssl_context, max_size=1024 * 1024) as socket:
        print("Connected. Waiting for messages; press Ctrl+C to exit.")
        async for event in socket:
            try:
                print_json(json.loads(event))
            except json.JSONDecodeError:
                print(event)


def cmd_listen(args):
    try:
        asyncio.run(listen_forever(token_from(args.token_file)))
    except KeyboardInterrupt:
        pass


def cmd_ws_send(args):
    token = token_from(args.token_file)
    async def send_one():
        address = BASE_URL.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/ws"
        verify = verify_setting()
        context = None
        if address.startswith("wss://"):
            context = ssl.create_default_context(cafile=verify if isinstance(verify, str) else None)
            if verify is False:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
        async with websockets.connect(address, additional_headers={"Authorization": f"Bearer {token}"}, ssl=context) as socket:
            await socket.send(json.dumps({"type": "message", "conversation_id": args.conversation, "content": args.text}, ensure_ascii=False))
            print(await socket.recv())
    asyncio.run(send_one())


def main():
    parser = argparse.ArgumentParser(description="Simple Messenger command line client")
    sub = parser.add_subparsers(required=True)

    p = sub.add_parser("register", help="Create an account")
    p.add_argument("--username", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--name", required=True)
    p.set_defaults(func=cmd_register)

    p = sub.add_parser("login", help="Sign in and save a token")
    p.add_argument("--login", required=True, help="Username or email")
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_login)

    for name, func in (("me", cmd_me), ("listen", cmd_listen)):
        p = sub.add_parser(name)
        p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
        p.set_defaults(func=func)

    p = sub.add_parser("conversations")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_conversations)

    p = sub.add_parser("create-conversation")
    p.add_argument("--title", default="")
    p.add_argument("--type", choices=("direct", "group"), required=True)
    p.add_argument("--users", default="", help="Comma-separated usernames (other participants)")
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_create_conversation)

    p = sub.add_parser("update-conversation")
    p.add_argument("--conversation", type=int, required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--version", type=int, required=True, help="Version last read from the conversation")
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_update_conversation)

    p = sub.add_parser("delete-conversation")
    p.add_argument("--conversation", type=int, required=True)
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_delete_conversation)

    p = sub.add_parser("activity")
    p.add_argument("--start", required=True, help="ISO-8601 range start")
    p.add_argument("--end", required=True, help="ISO-8601 range end")
    p.add_argument("--min-messages", type=int, default=1)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_activity)

    p = sub.add_parser("history")
    p.add_argument("--conversation", type=int, required=True)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--before", help="ISO-8601 timestamp")
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("download", help="Download an attachment")
    p.add_argument("--attachment", type=int, required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_download)

    p = sub.add_parser("send")
    p.add_argument("--conversation", type=int, required=True)
    p.add_argument("--text", default="")
    p.add_argument("--file", action="append", default=[], help="Attachment path; repeat at most 10 times")
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("ws-send", help="Send a realtime text message over WebSocket")
    p.add_argument("--conversation", type=int, required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN))
    p.set_defaults(func=cmd_ws_send)

    args = parser.parse_args()
    try:
        args.func(args)
    except requests.RequestException as exc:
        print(f"Network error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
