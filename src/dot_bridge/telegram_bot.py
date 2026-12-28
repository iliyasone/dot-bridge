"""Owner-only Telegram long polling and resumable delivery of new Dot messages."""

from __future__ import annotations

import contextlib
import html
import json
import logging
import re
import threading
import time
import uuid

from . import choices, media, speech
from . import telegram_ui as ui
from .dot import DOT_URL, BridgeError, RemoteError, epoch, reply_rows, request
from .storage import read_object, write_private

WELCOME = (
    "Send a message, photo, file, voice note or poll to your Dot. "
    "Use Reply to keep the conversation connected. Voice notes go to Dot along with the transcript.\n\n"
    "/status — check whether Dot is busy\n"
    "/last — repeat the latest reply with attachments\n"
    "/file — reply to an attachment to download the original\n"
    "/avatar — copy your Dot profile picture to this bot, or reply to a photo to use it\n"
    "/voice — read a reply aloud when configured. Use on, auto or off for automatic audio\n"
    "/sync — see or change which messages are mirrored from ChatGPT"
)

MENU = [
    ("last", "Repeat the latest answer"),
    ("status", "Check your Dot connection"),
    ("file", "Download an attachment by replying to it"),
    ("avatar", "Use the Dot avatar or a selected photo"),
    ("voice", "Read a response aloud"),
    ("sync", "Manage incoming ChatGPT messages"),
    ("help", "Show commands"),
]
UPDATES = ["message", "callback_query", "poll_answer", "message_reaction"]


def telegram_api(token, method, **payload):
    result = request(
        "api.telegram.org",
        "/bot" + token + "/" + method,
        headers={"Content-Type": "application/json"},
        body=json.dumps(payload).encode(),
        timeout=payload.get("timeout", 0) + 12,
    )
    if result.get("ok") is not True:
        raise RemoteError("Telegram")
    return result["result"]


def bot_identity(call):
    me = call("getMe")
    if not me.get("is_bot") or not me.get("username") or not me.get("id"):
        raise BridgeError("Telegram did not return a bot identity.")
    if call("getWebhookInfo").get("url"):
        raise BridgeError("This bot has a webhook. Use a dedicated bot with long polling.")
    return me


_MARKUP = re.compile(
    r"(?P<pre>```(?:[\w+.-]+)?\r?\n[\s\S]*?```)"
    r"|(?P<code>`[^`\n]+`)"
    r"|(?P<bold>\*\*[^\n*]+\*\*)"
    r"|(?P<title>^#{1,6} [^\n]+)"
    r"|\[(?P<label>[^\[\]\n]+)\]\((?P<url>https?://[^\s()<>]+)\)",
    re.MULTILINE,
)


def telegram_html(text):
    """Render common Dot markdown, never treating raw model output as Telegram HTML."""
    out, start = [], 0
    for match in _MARKUP.finditer(text):
        out.append(html.escape(text[start : match.start()]))
        start = match.end()
        raw = match[0]
        if match["pre"]:
            code = raw.split("\n", 1)[1][:-3].rstrip("\n")
            out.append(f"<pre>{html.escape(code)}</pre>")
        elif match["code"]:
            out.append(f"<code>{html.escape(raw[1:-1])}</code>")
        elif match["bold"]:
            out.append(f"<b>{html.escape(raw[2:-2])}</b>")
        elif match["title"]:
            out.append(f"<b>{html.escape(raw.split(' ', 1)[1])}</b>")
        else:
            out.append(f'<a href="{html.escape(match["url"])}">{html.escape(match["label"])}</a>')
    out.append(html.escape(text[start:]))
    return "".join(out)


def chunks(text, limit=4000):
    """Respect Telegram's text limit even with UTF-16 pairs."""
    while text:
        n, units = 0, 0
        for ch in text:
            units += 1 + (ord(ch) > 65535)
            if units > limit:
                break
            n += 1
        if n < len(text):
            cut = max(text.rfind("\n", n // 2, n), text.rfind(" ", n // 2, n))
            if cut > 0:
                n = cut + 1
        yield text[:n]
        text = text[n:]


def owner_message(update, owner):
    m = update.get("message") or {}
    chat, user = m.get("chat") or {}, m.get("from") or {}
    if (
        chat.get("type") == "private"
        and chat.get("id") == owner == user.get("id")
        and not user.get("is_bot")
        and not m.get("via_bot")
        and not m.get("sender_chat")
        and not m.get("business_connection_id")
        and not m.get("forward_origin")
        and not m.get("is_automatic_forward")
        and isinstance(m.get("message_id"), int)
    ):
        return m
    return None


def album_batch(updates, owner):
    """Only combine adjacent messages belonging to the same private media group."""
    window = []
    for update in updates:
        message = owner_message(update, owner) or {}
        group = message.get("media_group_id")
        if window and (
            not group or group != window[-1]["message"].get("media_group_id") or len(window) >= 10
        ):
            yield window
            window = []
        if group:
            window.append(update)
        else:
            yield [update]
    if window:
        yield window


def poll_text(poll):
    options = [x["text"] for x in poll["options"]]
    rule = (
        "multiple answers allowed" if poll.get("allows_multiple_answers") else "select one option"
    )
    return (
        f"Telegram poll, {rule}.\n"
        + poll["question"]
        + "\n"
        + "\n".join(f"{i}. {opt}" for i, opt in enumerate(options, 1))
    )


class Telegram:
    def __init__(self, dot, token, state):
        self.dot = dot
        self.config = dot.config
        self.owner = self.config.telegram_owner
        self.token = token
        self.file = state / "telegram.json"
        self.sync_file = state / "mirror.json"
        self.progress = read_object(self.file) if self.file.exists() else {}
        binding = choices.digest(
            [
                self.config.account,
                self.config.room,
                self.config.owner,
                self.config.assistant,
                self.owner,
                self.config.bot_username,
                self.config.bot_id,
            ]
        )
        self.state = (
            read_object(self.sync_file) if self.sync_file.exists() else {"binding": binding}
        )
        if self.state.get("binding") != binding:
            raise BridgeError(
                "Saved state belongs to another account, bot or conversation. Use a separate data directory."
            )
        self.next_refresh = 0
        self.next_typing = 0

    def save(self):
        for field, limit in (
            ("links", 512),
            ("outgoing", 256),
            ("votes", 64),
            ("delivered", 256),
            ("versions", 64),
        ):
            d = self.state.get(field, {})
            if len(d) > limit:
                self.state[field] = dict(list(d.items())[-limit:])
        write_private(self.sync_file, self.state)

    def baseline(self):
        if "cursor" in self.state:
            return
        dot = self.dot
        dot.verify()
        page = dot.api(dot.messages + "?limit=1")
        if not isinstance(page.get("items"), list):
            raise BridgeError("Could not verify the latest Dot message.")
        items = page["items"]
        self.state["cursor"] = items[0]["id"] if items else ""
        self.save()

    def link(self, mid, result, *, index=None, mine=False, editable=False):
        tmid = result.get("message_id") if isinstance(result, dict) else result
        if type(tmid) is int:
            entry = {"mid": mid}
            if index is not None:
                entry["file"] = index
            if mine:
                entry["mine"] = True
            if editable:
                entry["editable"] = True
            self.state.setdefault("links", {})[str(tmid)] = entry

    def ref(self, message):
        target = message.get("reply_to_message") or {}
        return self.state.get("links", {}).get(str(target.get("message_id")), {})

    def parent(self, mid):
        if mid:
            if origin := self.state.get("outgoing", {}).get(mid):
                return origin
            return next(
                (
                    int(k)
                    for k, v in reversed(self.state.get("links", {}).items())
                    if v["mid"] == mid
                ),
                None,
            )
        return None

    def target(self, tmid):
        args = {"chat_id": self.owner}
        if tmid:
            args["reply_parameters"] = {"message_id": tmid, "allow_sending_without_reply": True}
        return args

    def call(self, method, **payload):
        return telegram_api(self.token, method, **payload)

    def verify(self):
        me = bot_identity(self.call)
        if me["id"] != self.config.bot_id or me["username"] != self.config.bot_username:
            raise BridgeError("The Telegram bot identity changed. Check your token and settings.")

    def register_menu(self):
        self.call(
            "setMyCommands",
            scope={"type": "chat", "chat_id": self.owner},
            commands=[{"command": name, "description": description} for name, description in MENU],
        )

    def plain(self, text, tmid=None):
        return self.call(
            "sendMessage",
            text=text,
            link_preview_options={"is_disabled": True},
            **self.target(tmid),
        )

    def send(self, text, message_id, start=0, *, delivery=None, dot_id=None):
        if delivery is None:
            delivery = self.progress
        for n, chunk in enumerate(chunks(text)):
            if n < start:
                continue
            if n:
                time.sleep(1)
            args = self.target(message_id) | {"link_preview_options": {"is_disabled": True}}
            rendered = telegram_html(chunk)
            if rendered == chunk:
                result = self.call("sendMessage", text=chunk, **args)
            else:
                try:
                    result = self.call("sendMessage", text=rendered, parse_mode="HTML", **args)
                except RemoteError as e:
                    if e.status != 400:
                        raise
                    result = self.call("sendMessage", text=chunk, **args)
            delivery["parts"] = n + 1
            if dot_id:
                self.link(dot_id, result, editable=chunk == text)
            if delivery is self.progress:
                write_private(self.file, self.progress)
            else:
                self.save()

    def wake(self, parent, voice=False):
        now = int(time.time())
        self.state.update(
            hot=now + 150, waiting=now + 90, parent=parent, interactive=True, voice_input=voice
        )
        self.state.pop("reading", None)

    def post(self, text, uid, tmid, *, voice=False, **options):
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"telegram:{self.config.bot_id}:{uid}"))

        self.dot.verify()
        sent = self.progress.get("sent")
        if sent:
            if sent.get("key") != key or sent.get("room") != self.config.room:
                raise BridgeError("Previous request belongs to a different conversation.")
        else:
            if self.progress.get("posting"):
                # Never resend an uncertain POST, even after a restart.
                msg = self.dot.find_sent(key)
            else:
                self.progress["posting"] = True
                write_private(self.file, self.progress)
                msg = self.dot.send(text, key, **options)
            sent = {
                "id": msg["id"],
                "created_at": msg["created_at"],
                "key": key,
                "room": self.config.room,
            }
            self.progress["sent"] = sent
            write_private(self.file, self.progress)
        # One Telegram poll represents both the Dot question and an outbound vote.
        # Preserve the original reply mapping when recording a selection.
        self.state.setdefault("outgoing", {})[sent["id"]] = tmid
        if str(tmid) not in self.state.get("links", {}):
            self.link(sent["id"], tmid, mine=True)
        self.state.setdefault("cursor", sent["id"])
        self.state["prompt"] = sent
        self.wake(tmid, voice)
        self.save()
        return sent["id"]

    def referenced_file(self, message, *, for_avatar=False):
        ref = self.ref(message)
        reply = message.get("reply_to_message") or {}
        if ref.get("mid") and (not ref.get("mine") or not for_avatar or ref.get("external")):
            self.dot.verify()
            msg = (
                self.dot.message(ref["mid"], author=self.config.owner)
                if ref.get("mine")
                else self.dot.message(ref["mid"])
            )
            _, files, _ = ui.visible(msg)
            index = ref.get("file", 0)
            if index < len(files):
                return media.download_attachment(self.dot, files[index])
        if for_avatar:
            if "photo" in message or "document" in message:
                return media.incoming(self, message)
            if reply and owner_message({"message": reply}, self.owner):
                return media.incoming(self, reply)
        return None

    def latest_rows(self):
        self.dot.verify()
        sent = self.state.get("prompt")
        if not sent:
            return []
        return reply_rows(self.dot.after(sent["id"]), sent, self.config)

    def last(self, message, uid):
        rows = self.latest_rows()
        if not rows:
            return f"No reply yet. Open Dot at {DOT_URL}"
        for msg in rows:
            mid = msg["id"]
            replay = self.state.setdefault("replay", {"uid": uid, "jobs": {}})
            if replay["uid"] != uid:
                replay = {"uid": uid, "jobs": {}}
                self.state["replay"] = replay
            job = replay["jobs"].setdefault(mid, {})
            ui.deliver(self, msg, message["message_id"], job)
            if mid not in self.state.get("delivered", {}):
                self.state["replayed"] = (self.state.get("replayed", []) + [mid])[-32:]
            self.state.setdefault("delivered", {})[mid] = True
            self.save()
        return ""

    def voice_command(self, message, setting):
        if setting != "off" and not speech.available():
            return "Read-aloud needs a local Piper model and FFmpeg. Ask the bot operator to set DOT_BRIDGE_VOICE."
        if setting in ("on", "auto", "off"):
            self.state["voice"] = setting
            self.state.pop("reading", None)
            self.save()
            return {
                "on": "Read all final text replies aloud.",
                "auto": "Read replies to voice notes aloud.",
                "off": "Read aloud only when you send /voice.",
            }[setting]
        ref = self.ref(message)
        if ref and not ref.get("mine"):
            self.dot.verify()
            rows = [self.dot.message(ref["mid"])]
        else:
            rows = self.latest_rows()
        if not rows:
            return "There is no answer to read yet."
        for row in reversed(rows):
            text = (row.get("content") or {}).get("text")
            if text:
                result = media.send_file(self, speech.say(text), self.target(message["message_id"]))
                self.link(row["id"], result)
                self.save()
                return ""
        return "This reply has no text."

    def command(self, cmd, setting, message, uid):
        if cmd in ("/start", "/help"):
            return WELCOME
        if cmd == "/status":
            return self.dot.status()
        if cmd == "/last":
            return self.last(message, uid)
        if cmd == "/sync":
            if setting in ("off", "on"):
                self.state["external"] = setting == "on"
                self.save()
            if self.state.get("external", False):
                return "All new messages in your personal Dot conversation are mirrored here. Send /sync off for Telegram replies only."
            return "Only replies to Telegram are mirrored. Use /sync on to include all new messages in your personal Dot chat."
        if cmd == "/voice":
            return self.voice_command(message, setting)
        if cmd == "/file":
            file = self.referenced_file(message)
            if not file:
                return "Use /file in a reply to a Dot attachment."
            media.send_file(self, file, self.target(message["message_id"]), as_document=True)
            return ""
        if cmd == "/avatar":
            if self.progress.get("changing"):
                return "Check the bot picture. The previous request will not be repeated."
            self.dot.verify()
            file = self.referenced_file(message, for_avatar=True)
            if not file and (message.get("reply_to_message") or message.get("document")):
                return "Reply to a JPEG or PNG with /avatar, or send /avatar alone to use the Dot picture."
            self.progress["changing"] = True
            write_private(self.file, self.progress)
            if file:
                media.set_avatar(self, file)
                return "The selected image is now the bot picture."
            media.sync_avatar(self)
            return "The bot now uses your Dot profile picture."
        return WELCOME

    @contextlib.contextmanager
    def typing(self):
        stop = threading.Event()

        def notify():
            while not stop.is_set():
                try:
                    self.call("sendChatAction", chat_id=self.owner, action="typing")
                except BridgeError:
                    pass
                stop.wait(4.5)

        threading.Thread(target=notify, daemon=True).start()
        try:
            yield
        finally:
            stop.set()

    def answer(self, messages, uid):
        message = messages[0]
        tmid = message["message_id"]
        if self.progress.get("posting"):
            self.post(None, uid, tmid, voice="voice" in message)
            return ""
        text = "\n".join(
            dict.fromkeys(
                t for m in messages if (t := (m.get("text") or m.get("caption") or "").strip())
            )
        )
        first, *rest = text.split(maxsplit=1) or [""]
        cmd = first.split("@")[0].lower() if text else ""
        if cmd.startswith("/") and re.fullmatch(r"/[a-z_]+", cmd):
            return self.command(cmd, rest[0].strip().lower() if rest else "", message, uid)
        if message.get("poll"):
            text = poll_text(message["poll"])
        files = []
        transcript = None
        if any(any(k in m for k in media.TELEGRAM_KINDS) for m in messages):
            self.dot.verify()
            size = 0
            for item in messages:
                if not (file := media.incoming(self, item)):
                    raise BridgeError("Could not retrieve the entire album.")
                size += len(file.data)
                if size > 40 << 20:
                    raise BridgeError("Send albums of up to 40 MiB each.")
                if "voice" in item:
                    transcript = speech.recognize(self.dot, file.data)
                    if transcript:
                        text = "\n\n".join(filter(None, [text, transcript]))
                    elif not text:
                        text = "Voice note from Telegram. Ask me to repeat it if the speech is unclear."
                files.append(file)
        if not text and not files:
            return "Send text, voice notes, photos, documents, videos, audio, stickers or polls."
        reply = self.ref(message)
        ids = [media.upload(self.dot, f) for f in files]
        options = {}
        if ids:
            options["files"] = ids
        if reply:
            options["reply_to"] = reply["mid"]
        mid = self.post(text, uid, tmid, voice=transcript is not None, **options)
        for i, item in enumerate(messages[1:], 1):
            self.link(mid, item["message_id"], index=i, mine=True)
        if transcript is not None:
            notice = (
                "Transcript\n" + transcript
                if transcript
                else "No transcript was available. The recording was sent to Dot."
            )
            for chunk in chunks(notice):
                result = self.plain(chunk, tmid)
                self.link(mid, result, mine=True)
        self.save()
        return ""

    def reaction(self, event):
        chat = event.get("chat") or {}
        user = event.get("user") or {}
        if (
            chat.get("type") != "private"
            or chat.get("id") != self.owner
            or user.get("id") != self.owner
            or user.get("is_bot")
            or event.get("actor_chat")
        ):
            return
        link = self.state.get("links", {}).get(str(event.get("message_id")))
        reactions = event.get("new_reaction")
        if not link or link.get("mine") or not isinstance(reactions, list):
            return
        if reactions and reactions[-1].get("type") != "emoji":
            return
        emoji = reactions[-1].get("emoji") if reactions else None
        if reactions and (not emoji or len(emoji) > 16):
            return
        self.dot.reaction(link["mid"], emoji)

    def handle(self, update, album=None):
        uid = update["update_id"]
        if uid < self.progress.get("offset", 0):
            return
        message = owner_message(update, self.owner)
        end = uid
        if message:
            messages = [message]
            for u in album or []:
                part = owner_message(u, self.owner)
                if (
                    not part
                    or not message.get("media_group_id")
                    or part.get("media_group_id") != message["media_group_id"]
                ):
                    break
                messages.append(part)
                end = u["update_id"]
            if self.progress.get("update") != uid:
                self.progress = {"offset": uid, "update": uid}
                write_private(self.file, self.progress)
            try:
                with self.typing():
                    answer = self.answer(messages, uid)
            except BridgeError as e:
                answer = str(e)
            except Exception as e:
                logging.error("Telegram handler error (%s)", type(e).__name__)
                answer = "Could not process this message. Open Dot at " + DOT_URL
            if answer:
                self.send(answer, message["message_id"], self.progress.get("parts", 0))
        elif update.get("callback_query") or update.get("poll_answer"):
            try:
                ui.answer_vote(self, update)
            except BridgeError as e:
                self.plain(str(e))
            except Exception as e:
                logging.error("Telegram vote error (%s)", type(e).__name__)
                self.plain("Could not verify your selection. Open Dot at " + DOT_URL)
        elif event := update.get("message_reaction"):
            try:
                self.reaction(event)
            except BridgeError as e:
                logging.warning("Reaction unavailable (%s)", type(e).__name__)
        self.progress = {"offset": end + 1}
        write_private(self.file, self.progress)
        if self.state.get("replay"):
            self.state.pop("replay")
            self.save()

    def follow_up(self):
        if "cursor" not in self.state:
            return
        cursor = self.state["cursor"]
        dot = self.dot
        rows = dot.after(cursor)
        if not rows:
            return
        dot.verify()
        for row in sorted(rows, key=lambda m: epoch(m["created_at"])):
            mid = row["id"]
            if mid == cursor:
                continue
            if mid in self.state.get("delivered", {}):
                # /last may have delivered the newest row ahead of this cursor.
                if mid in self.state.get("replayed", []):
                    self.state["cursor"] = mid
                    self.state["replayed"].remove(mid)
                    self.save()
                continue
            author = row.get("account_user_id")
            if author in (self.config.owner, self.config.assistant) and not row.get("deleted_at"):
                try:
                    self.forward(row, author == self.config.owner)
                except (AttributeError, KeyError, TypeError, ValueError, IndexError) as exc:
                    # A new or malformed card must not stall the rest of the DM.
                    logging.warning("Unsupported Dot message (%s)", type(exc).__name__)
                    self.plain("Open this message in Dot at " + DOT_URL)
            self.state.setdefault("delivered", {})[mid] = True
            self.state["cursor"] = mid
            self.state.pop("delivery", None)
            self.save()

    def forward(self, row, owner):
        mid = row["id"]
        parent = (row.get("reply_to") or {}).get("message_id")
        target = self.parent(parent) or self.parent(row.get("reply_root_message_id"))
        trigger = (row.get("message_metadata") or {}).get("turn_trigger")
        if owner:
            own_id = self.state.get("outgoing", {}).get(mid) or self.parent(mid)
            if choices.picker_of(row).get("selection") is not None and parent:
                ui.close_votes(self, parent)
            if own_id or self.state.get("external", False):
                self.state["prompt"] = {
                    "id": mid,
                    "created_at": row["created_at"],
                    "room": self.config.room,
                }
            self.state["interactive"] = bool(own_id)
            self.state["parent"] = own_id
            if own_id:
                self.state.setdefault("versions", {})[mid] = self.version(row)
                self.mirror_reaction(row)
                return
            self.state.update(voice_input=False, waiting=0)
            self.state.pop("reading", None)
        external = not self.state.get("interactive") or trigger not in (None, "chatgpt_messaging")
        if external and (owner or not target) and not self.state.get("external", False):
            return
        if not target and not external:
            target = self.state.get("parent")
        job = self.state.get("delivery")
        if not job or job["mid"] != mid:
            job = {"mid": mid}
            self.state["delivery"] = job
        ui.deliver(self, row, target, job, owner=owner)
        self.state.setdefault("versions", {})[mid] = self.version(row)
        if owner:
            for link in self.state.get("links", {}).values():
                if link["mid"] == mid:
                    link.update(mine=True, external=True)
            self.state["parent"] = self.parent(mid)
        else:
            self.state["waiting"] = 0
            self.state["hot"] = int(time.time()) + 90
            self.state["latest"] = mid
            mode = self.state.get("voice", "auto")
            self.state.pop("reading", None)
            if (
                (
                    mode == "on"
                    or (mode == "auto" and self.state.get("voice_input") and not external)
                )
                and speech.available()
                and not job.get("audio")
                and not job.get("question")
                and (row.get("content") or {}).get("text")
            ):
                self.state["reading"] = {
                    "mid": mid,
                    "after": int(time.time()) + 4,
                    "expires": int(time.time()) + 600,
                }
        self.mirror_reaction(row)

    def version(self, row):
        reactions = row.get("reactions") or {}
        reaction = reactions.get(self.config.assistant) if isinstance(reactions, dict) else None
        c = row.get("content") or {}
        return [
            row.get("updated_at"),
            choices.digest(reaction),
            choices.digest(c.get("text")) if isinstance(c, dict) else None,
        ]

    def update_text(self, row):
        """Update a short, ordinary Dot answer in place. Never overwrite a forwarded prompt."""
        content = row.get("content") or {}
        text = (content.get("text") or "").strip()
        if (
            row.get("account_user_id") != self.config.assistant
            or row.get("deleted_at")
            or row.get("task_id")
            or not text
            or content.get("attachments")
            or content.get("elicitation")
            or choices.picker_of(row)
            or (row.get("message_metadata") or {}).get("browser_activity")
            or len(text.encode("utf-16-le")) > 8000
        ):
            return
        for tmid, link in self.state.get("links", {}).items():
            if link["mid"] != row["id"] or not link.get("editable") or link.get("mine"):
                continue
            args = {
                "chat_id": self.owner,
                "message_id": int(tmid),
                "link_preview_options": {"is_disabled": True},
            }
            try:
                self.call("editMessageText", text=telegram_html(text), parse_mode="HTML", **args)
            except RemoteError as exc:
                if exc.status != 400:
                    raise
                # Deleted or unchanged Telegram messages need no retry.
                with contextlib.suppress(RemoteError):
                    self.call("editMessageText", text=text, **args)

    def mirror_reaction(self, row, previous=None):
        reactions = row.get("reactions") or {}
        if not isinstance(reactions, dict):
            return
        emoji = reactions.get(self.config.assistant)
        tmid = self.parent(row["id"])
        if not tmid or (not emoji and previous in (None, choices.digest({}), choices.digest(None))):
            return
        with contextlib.suppress(BridgeError):
            self.call(
                "setMessageReaction",
                chat_id=self.owner,
                message_id=tmid,
                reaction=[{"type": "emoji", "emoji": emoji}] if emoji else [],
            )

    def refresh(self):
        # Changes to an existing question or a reaction do not move the message cursor.
        if time.monotonic() < self.next_refresh or not self.state.get("versions"):
            return
        self.next_refresh = time.monotonic() + 60
        rows = self.dot.api(self.dot.messages + "?limit=32")["items"]
        changed = [
            m
            for m in rows
            if m.get("id") in self.state["versions"]
            and m.get("account_user_id") in (self.config.assistant, self.config.owner)
            and self.version(m) != self.state["versions"][m["id"]]
        ]
        if not changed:
            return
        self.dot.verify()
        for m in changed:
            mid = m["id"]
            old = self.state["versions"][mid]
            new = self.version(m)
            if old[1] != new[1]:
                self.mirror_reaction(m, old[1])
            if len(old) > 2 and old[2] != new[2]:
                self.update_text(m)
            if old[0] != new[0]:
                entry = next(
                    (
                        v
                        for v in self.state.get("votes", {}).values()
                        if v["mid"] == mid and not v.get("closed")
                    ),
                    None,
                )
                if entry:
                    q = None if m.get("deleted_at") else choices.question(self.dot, m)
                    if not q or entry["hash"] != q.signature:
                        ui.close_votes(self, mid)
                        if q:
                            result = ui.present_vote(self, q, mid, entry["tg"])
                            self.link(mid, result)
            self.state["versions"][mid] = new
        self.save()

    def auto_voice(self):
        job = self.state.get("reading")
        if not job or time.time() < job["after"]:
            return
        if time.time() >= job["expires"]:
            self.state.pop("reading")
            self.save()
            return
        dot = self.dot
        job["after"] = int(time.time()) + 12
        root = dot.verify()
        if dot.work_state(root) == "active":
            return
        mid = job["mid"]
        text = (dot.message(mid).get("content") or {}).get("text")
        self.state.pop("reading")
        self.save()
        if text:
            try:
                result = media.send_file(self, speech.say(text), self.target(self.parent(mid)))
                self.link(mid, result)
                self.save()
            except BridgeError as e:
                self.plain(str(e), self.parent(mid))

    def poll_timeout(self):
        return 2 if self.state.get("hot", 0) > time.time() else 15

    def run(self):
        delay = 1
        verified = False
        refresh_after = 0
        failures = 0
        while True:
            try:
                if not verified:
                    self.verify()
                    self.baseline()
                    with contextlib.suppress(BridgeError):
                        self.register_menu()
                    verified = True
                    logging.info("Telegram bot ready")
                if (
                    self.state.get("waiting", 0) > time.time()
                    and self.next_typing < time.monotonic()
                ):
                    self.next_typing = time.monotonic() + 4
                    with contextlib.suppress(BridgeError):
                        self.call("sendChatAction", chat_id=self.owner, action="typing")
                args = {
                    "offset": self.progress.get("offset", 0),
                    "limit": 50,
                    "allowed_updates": UPDATES,
                }
                updates = self.call("getUpdates", timeout=self.poll_timeout(), **args)
                if updates and (owner_message(updates[-1], self.owner) or {}).get("media_group_id"):
                    # Keep the same unacknowledged offset until all album files have arrived.
                    time.sleep(0.85)
                    updates = self.call("getUpdates", timeout=0, **args) or updates
                for group in album_batch(updates, self.owner):
                    self.handle(group[0], group[1:])
                if time.monotonic() >= refresh_after:
                    try:
                        self.follow_up()
                        self.refresh()
                        self.auto_voice()
                        failures = 0
                    except Exception as e:
                        failures += 1
                        refresh_after = time.monotonic() + min(120, 2 ** min(failures, 7))
                        logging.warning(
                            "Dot delivery retry (%s, HTTP %s)",
                            type(e).__name__,
                            getattr(e, "status", 0),
                        )
                delay = 1
            except Exception as e:
                logging.warning(
                    "Telegram retry (%s, HTTP %s)", type(e).__name__, getattr(e, "status", 0)
                )
                time.sleep(delay)
                delay = min(60, delay * 2)
