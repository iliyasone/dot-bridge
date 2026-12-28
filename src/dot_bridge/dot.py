"""Personal Dot transport. Only the configured DM and its two verified members."""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from .storage import BridgeError, read_object

DOT_URL = "https://chatgpt.com/dots"
MAX_TEXT = 32000


class RemoteError(BridgeError):
    def __init__(self, service: str, status: int = 0):
        self.status = status
        suffix = f" (HTTP {status})" if status else ""
        super().__init__(f"Could not reach {service}{suffix}.")


def request(
    host, path, *, headers=None, body=None, timeout=15, binary=False, limit=8 << 20, method=None
):
    """HTTPS to one fixed host. http.client never follows redirects."""
    service = "Telegram" if host == "api.telegram.org" else "ChatGPT"
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        conn.request(
            method or ("GET" if body is None else "POST"), path, body=body, headers=headers or {}
        )
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise RemoteError(service, response.status)
            data = response.read(limit + 1)
            if len(data) > limit:
                raise BridgeError(f"The {service} response exceeded the size limit.")
            if binary:
                return data
            if not data and (response.status == 204 or path.endswith("/reactions")):
                return {}
            result = json.loads(data)
            if not isinstance(result, dict):
                raise RemoteError(service)
            return result
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise RemoteError(service) from e
    finally:
        conn.close()


def check_text(text):
    if not isinstance(text, str) or not text.strip():
        raise BridgeError("Enter a message.")
    if len(text) > MAX_TEXT:
        raise BridgeError(f"Send up to {MAX_TEXT} characters at a time.")
    return text.strip()


@dataclass(frozen=True, repr=False)
class Settings:
    credential: str
    account: str
    dot: str
    room: str
    owner: str
    assistant: str
    telegram_owner: int
    bot_username: str
    bot_id: int

    def __post_init__(self):
        values = (
            self.credential,
            self.account,
            self.dot,
            self.room,
            self.owner,
            self.assistant,
            self.bot_username,
        )
        if (
            not all(isinstance(x, str) and x.strip() for x in values)
            or any(type(x) is not int or x <= 0 for x in (self.telegram_owner, self.bot_id))
            or self.owner == self.assistant
            or self.telegram_owner == self.bot_id
        ):
            raise BridgeError("Invalid personal Dot or Telegram identifiers.")

    @classmethod
    def load(cls, directory):
        try:
            return cls(**read_object(directory / "settings.json"))
        except TypeError as e:
            raise BridgeError("Invalid settings. Check the selected data directory.") from e


def read_login(path):
    """Read the current ChatGPT login in place. Its original client owns token refresh."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        tokens = doc.get("tokens", doc)
        account = tokens["account_id"]
        token = tokens["access_token"]
        if doc.get("disabled") or not all(
            isinstance(v, str) and v.strip() and v.isascii() and not re.search(r"\s", v)
            for v in (account, token)
        ):
            raise ValueError
        return account, token
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise BridgeError(
            "A file-backed ChatGPT login with an account ID and access token is required."
        ) from exc


class ChatGPT:
    def __init__(self, credential, account):
        self.credential = credential
        self.account = account

    def headers(self):
        account, token = read_login(self.credential)
        if account != self.account:
            raise BridgeError("The signed-in ChatGPT account changed. Restore the original login.")
        return {
            "Authorization": "Bearer " + token,
            "ChatGPT-Account-Id": account,
            "OAI-App-Brand": "chatgpt",
            "User-Agent": "DotBridge/0.1",
            "Accept": "application/json",
        }

    def api(self, path, data=None):
        headers = self.headers()
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data, ensure_ascii=False).encode()
        return request("chatgpt.com", "/backend-api" + path, headers=headers, body=body)


def discover(credential, telegram_owner, bot_username, bot_id):
    """Pin both sides only after verifying the same private room used at runtime."""
    account, _ = read_login(credential)
    client = ChatGPT(credential, account)
    primary = client.api("/tbo/primary")
    profile = primary.get("profile") or {}
    if not isinstance(profile, dict) or profile.get("scope") != "personal":
        raise BridgeError("Open a personal Dot in ChatGPT before setup.")
    room_id = profile.get("messaging_room_id")
    dot_id = profile.get("id")
    if not all(isinstance(i, str) and i for i in (room_id, dot_id)):
        raise BridgeError("This ChatGPT login has no personal Dot conversation.")
    room = client.api("/messaging/rooms/" + quote(room_id, safe=""))
    members = room.get("members") or []
    bots = [
        m.get("account_user_id")
        for m in members
        if isinstance(m, dict) and m.get("aeon_id") == dot_id
    ]
    if len(bots) != 1:
        raise BridgeError("Expected one Dot in a personal conversation.")
    cfg = Settings(
        str(credential),
        account,
        dot_id,
        room_id,
        profile.get("owner_account_user_id"),
        bots[0],
        telegram_owner,
        bot_username,
        bot_id,
    )
    validate_primary(primary, cfg)
    validate_room(room, cfg)
    return cfg


def validate_primary(primary, c):
    selection, profile = primary.get("selection") or {}, primary.get("profile") or {}
    if not (
        profile.get("scope") == "personal"
        and selection.get("aeon_id") == profile.get("id") == c.dot
        and selection.get("messaging_room_id") == profile.get("messaging_room_id") == c.room
        and profile.get("owner_account_user_id") == c.owner
    ):
        raise BridgeError("Your primary personal Dot changed. No message was sent.")
    if (
        selection.get("available") is not True
        or profile.get("status") != "active"
        or profile.get("is_paused") is not False
        or profile.get("is_admin_paused") is not False
    ):
        raise BridgeError(f"Dot is unavailable. Check ChatGPT at {DOT_URL}")

    root = selection.get("thread_id")
    if isinstance(root, str) and root and root == profile.get("active_root_thread_id"):
        return root
    return None


def validate_room(room, c):
    members = room.get("members") or []
    if not (
        room.get("id") == c.room
        and room.get("aeon_id") == c.dot
        and room.get("app_source") == "chatgpt:messaging"
        and room.get("type") == "DM"
        and room.get("creator_account_user_id") == c.owner
        and room.get("membership_status") == "active"
        and not room.get("has_pending_other_members")
        and len(members) == 2
        and all(
            isinstance(m, dict) and m.get("can_message") is True and not m.get("is_blocked")
            for m in members
        )
        and {(m.get("account_user_id"), m.get("aeon_id")) for m in members}
        == {(c.owner, None), (c.assistant, c.dot)}
    ):
        raise BridgeError("Could not verify both participants in the private Dot conversation.")


class Dot(ChatGPT):
    def __init__(self, config: Settings):
        super().__init__(config.credential, config.account)
        self.config = config
        self.room = "/messaging/rooms/" + quote(config.room, safe="")
        self.messages = self.room + "/messages"

    def verify(self):
        root = validate_primary(self.api("/tbo/primary"), self.config)
        validate_room(self.api(self.room), self.config)
        return root

    def work_state(self, root):
        """Read just the active Dot's state. Never start, resume or subscribe to a task."""
        if not isinstance(root, str) or not root:
            return "unknown"
        try:
            import websocket
        except ImportError:
            return "unknown"
        try:
            with contextlib.closing(
                websocket.create_connection(
                    "wss://codex-cloud-backend.chatgpt.com/",
                    origin="https://chatgpt.com",
                    redirect_limit=0,
                    timeout=5,
                    subprotocols=[
                        "codex-app-server",
                        "codex-client.browser",
                        "openai-bearer." + self.headers()["Authorization"][7:],
                    ],
                )
            ) as ws:
                if ws.status != 101:
                    return "unknown"
                return read_work_state(ws, root)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            websocket.WebSocketException,
            BridgeError,
        ):
            return "unknown"

    def status(self):
        state = self.work_state(self.verify())
        return {
            "idle": "Dot is idle.",
            "active": "Dot is working.",
            "systemError": "ChatGPT reported a Dot error.",
        }.get(state, "Dot is connected. Activity status is unavailable.")

    def send(self, text, key, *, files=(), reply_to=None, selection=None):
        content = {"text": check_text(text) if text or not files else ""}
        if files:
            if len(files) > 10 or any(
                not re.fullmatch(r"[\w-]{1,200}", f, re.ASCII) for f in files
            ):
                raise BridgeError("Invalid attachment list.")
            content["attachments"] = [{"type": "file", "file_id": f} for f in files]
        data = {"request_id": key, "idempotency_token": key, "content": content}
        if reply_to:
            data["reply_to"] = {"message_id": reply_to}
        if selection is not None:
            if not reply_to or type(selection) is not int or selection < 0:
                raise BridgeError("Invalid selection.")
            data["message_metadata"] = {"option_picker": {"selection": selection}}
        try:
            msg = self.api(self.messages, data)
        except RemoteError as e:
            if 400 <= e.status < 500 and e.status != 408:
                raise BridgeError(f"ChatGPT rejected the message (HTTP {e.status}).") from e
        else:
            if (
                msg.get("id")
                and msg.get("request_id") == key
                and msg.get("account_user_id") == self.config.owner
            ):
                return msg
        # An uncertain POST is never repeated. Reconcile by the exact request ID.
        return self.find_sent(key)

    def find_sent(self, key):
        try:
            for item in self.api(self.messages + "?limit=32").get("items", []):
                if (
                    item.get("id")
                    and item.get("account_user_id") == self.config.owner
                    and item.get("request_id") == key
                ):
                    return item
        except BridgeError:
            pass
        raise BridgeError(f"Delivery is uncertain. Before retrying, check {DOT_URL}")

    def after(self, message_id):
        query = urlencode({"after": message_id, "limit": 32} if message_id else {"limit": 32})
        page = self.api(self.messages + "?" + query)
        if not isinstance(page.get("items"), list):
            raise BridgeError("Unexpected ChatGPT response.")
        return page["items"]

    def message(self, mid, *, author=None):
        page = self.api(self.messages + "?" + urlencode({"around": mid, "limit": 32}))
        for item in page.get("items", []):
            if (
                item.get("id") == mid
                and not item.get("deleted_at")
                and item.get("account_user_id") == (author or self.config.assistant)
            ):
                return item
        raise BridgeError(f"Message unavailable. Open Dot at {DOT_URL}")

    def reaction(self, mid, emoji):
        self.verify()
        self.message(mid)
        path = self.messages + "/" + quote(mid, safe="") + "/reactions"
        if emoji:
            self.api(path, {"reaction": emoji})
        else:
            request("chatgpt.com", "/backend-api" + path, headers=self.headers(), method="DELETE")

    def transcribe(self, audio):
        boundary = uuid.uuid4().hex
        body = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.ogg"\r\n'
                "Content-Type: audio/ogg\r\n\r\n"
            ).encode()
            + audio
            + f"\r\n--{boundary}--\r\n".encode()
        )
        headers = self.headers() | {
            "Origin": "https://chatgpt.com",
            "Content-Type": "multipart/form-data; boundary=" + boundary,
        }
        result = request(
            "chatgpt.com", "/backend-api/transcribe", headers=headers, body=body, timeout=60
        )
        if not str(result.get("text") or "").strip():
            raise BridgeError("No transcript is available for this voice note.")
        return check_text(result["text"])


def read_work_state(ws, root):
    def call(number, method, params):
        ws.send(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}))
        for _ in range(12):
            data = json.loads(ws.recv())
            if data.get("id") == number and "method" not in data:
                return data["result"]
        raise TimeoutError

    call(
        1,
        "initialize",
        {
            "clientInfo": {"name": "dot-bridge", "title": "Dot Bridge", "version": "1.0"},
            "capabilities": {"experimentalApi": True},
        },
    )
    ws.send(json.dumps({"jsonrpc": "2.0", "method": "initialized"}))
    thread = call(2, "thread/read", {"threadId": root, "includeTurns": False})["thread"]
    if thread.get("id") != root:
        return "unknown"
    state = thread.get("status")
    return state.get("type", "unknown") if isinstance(state, dict) else "unknown"


def reconnect_urls(attachment):
    """Render only known, user-visible connector cards. Never forward arbitrary widget URLs."""
    if attachment.get("type") != "widget" or attachment.get("product_sku") != "aeon":
        return []
    urls = []
    for item in attachment.get("messages") or []:
        if not isinstance(item, dict) or item.get("recipient") != "all":
            continue
        try:
            card = json.loads(item["content"]["text"])
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(card, dict) or card.get("kind") != "connector_auth":
            continue
        for req in card.get("requests") or []:
            if not isinstance(req, dict) or req.get("action") != "reauthenticate":
                continue
            app, link = req.get("connector_id"), req.get("link_id")
            if not (
                isinstance(app, str)
                and re.fullmatch(r"asdk_app_[a-f0-9]{32}", app)
                and isinstance(link, str)
                and re.fullmatch(r"link_[a-f0-9]{32}", link)
            ):
                continue
            urls.append(
                "https://chatgpt.com/#settings/Connectors?"
                + urlencode({"connector": app, "selectedLinkId": link, "product-sku": "AEON"})
            )
    return urls


def epoch(value):
    return datetime.fromisoformat(value).timestamp()


def reply_rows(items, sent, cfg):
    """Stop at the next user prompt unless a reply explicitly belongs to this turn."""
    matched = {}
    interrupted = False
    for msg in sorted(items, key=lambda m: epoch(m["created_at"])):
        if msg["id"] == sent["id"] or epoch(msg["created_at"]) < epoch(sent["created_at"]):
            continue
        author = msg.get("account_user_id")
        if author == cfg.owner:
            interrupted = True
            continue
        if author != cfg.assistant or msg.get("deleted_at"):
            continue
        parent = (msg.get("reply_to") or {}).get("message_id")
        root = msg.get("reply_root_message_id")
        direct = parent == sent["id"] or root == sent["id"] or parent in matched
        trigger = (msg.get("message_metadata") or {}).get("turn_trigger")
        if not direct and (
            interrupted or parent or root or trigger not in (None, "chatgpt_messaging")
        ):
            continue
        matched[msg["id"]] = msg
    return list(matched.values())
