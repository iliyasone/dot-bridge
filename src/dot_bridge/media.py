"""Multipart files for the private Dot room and Telegram. No URLs from model text."""

from __future__ import annotations

import io
import json
import re
import uuid
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlsplit

from PIL import Image, ImageOps

from .dot import BridgeError, RemoteError, request

MAX_FILE = 20 << 20


@dataclass(frozen=True, repr=False)
class File:
    name: str
    mime: str
    data: bytes

    def __post_init__(self):
        if not self.data or len(self.data) > MAX_FILE:
            raise BridgeError("Send a non-empty file up to 20 MiB.")
        if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", self.mime, re.ASCII):
            raise BridgeError("Unsupported file type.")


def filename(name):
    base = re.split(r"[/\\]", str(name or "file"))[-1]
    return re.sub(r"[^\w. ()+-]", "_", base).strip(" .")[-120:] or "file"


def multipart(values, field, file):
    boundary = "Dot" + uuid.uuid4().hex
    parts = []
    for name, value in values.items():
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
            f'filename="{filename(file.name)}"\r\nContent-Type: {file.mime}\r\n\r\n'
        ).encode()
    )
    parts.extend([file.data, f"\r\n--{boundary}--\r\n".encode()])
    return {"Content-Type": "multipart/form-data; boundary=" + boundary}, b"".join(parts)


def tg_file(tg, method, values, field, file):
    headers, body = multipart(values, field, file)
    result = request(
        "api.telegram.org", "/bot" + tg.token + "/" + method, headers=headers, body=body, timeout=65
    )
    if not result.get("ok"):
        raise RemoteError("Telegram")
    return result["result"]


def upload(dot, file):
    fields, body = multipart({}, "file", file)
    data = request(
        "chatgpt.com",
        "/backend-api" + dot.room + "/files",
        headers=dot.headers() | fields,
        body=body,
        timeout=95,
    )
    fid = data.get("id")
    if not isinstance(fid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", fid):
        raise BridgeError("ChatGPT did not confirm the file upload.")
    return fid


def load_url(dot, link):
    if not isinstance(link, str) or not link or link.startswith("//") or "\\" in link:
        raise BridgeError("Missing Dot file link.")
    try:
        url = urlsplit(urljoin("https://chatgpt.com/backend-api/", link))
    except ValueError as e:
        raise BridgeError("Invalid Dot file link.") from e
    if url.scheme != "https" or url.netloc != url.hostname or url.fragment:
        raise BridgeError("Unrecognized Dot file host.")
    path = url.path
    headers = None
    if url.hostname == "chatgpt.com":
        path = path.removeprefix("/backend-api").removeprefix("/__codex-api")
        if not re.fullmatch(
            r"/estuary/(?:content/?|decryption_proxy|public_content/enc/[\w-]+)", path
        ):
            raise BridgeError("Unrecognized Dot file path.")
        path = "/backend-api" + path
        headers = dot.headers()
    elif not url.hostname.endswith((".oaiusercontent.com", ".blob.core.windows.net")):
        raise BridgeError("Unrecognized Dot file host.")
    # A signed storage URL must never receive the bearer credential.
    return request(
        url.hostname,
        path + ("?" + url.query if url.query else ""),
        headers=headers,
        binary=True,
        timeout=55,
        limit=MAX_FILE,
    )


def download(dot, fid):
    if not isinstance(fid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", fid):
        raise BridgeError("Invalid file ID.")
    meta = dot.api(dot.room + "/files/" + quote(fid, safe=""))
    if any(meta.get(k) and meta[k] != fid for k in ("id", "file_id")):
        raise BridgeError("The returned file does not match the request.")
    if not meta.get("download_url"):
        raise RemoteError("ChatGPT", 202)
    data = load_url(dot, meta["download_url"])
    mime = (meta.get("mime_type") or "application/octet-stream").split(";")[0].strip().lower()
    return File(filename(meta.get("name")), mime, data)


def avatar_jpeg(dot):
    dot.verify()
    profile = dot.api("/tbo/primary").get("profile") or {}
    if (
        profile.get("id") != dot.config.dot
        or profile.get("scope") != "personal"
        or profile.get("owner_account_user_id") != dot.config.owner
        or profile.get("messaging_room_id") != dot.config.room
    ):
        raise BridgeError("The personal Dot profile could not be verified.")
    u = urlsplit(profile.get("avatar_url") or "")
    if u.scheme != "https" or u.netloc != "persistent.oaistatic.com" or not u.path.endswith(".png"):
        raise BridgeError("This Dot does not have a supported static avatar.")
    png = request(u.netloc, u.path + ("?" + u.query if u.query else ""), binary=True, limit=4 << 20)
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise BridgeError("The Dot avatar is not a PNG.")
    return avatar_convert(png, "png")


# Telegram may put a voice note in documents/ and a round video in videos/.
TELEGRAM_KINDS = {
    "photo": ("photo.jpg", "image/jpeg"),
    "voice": ("voice.ogg", "audio/ogg"),
    "audio": ("audio.mp3", "audio/mpeg"),
    "video_note": ("video.mp4", "video/mp4"),
    "animation": ("animation.mp4", "video/mp4"),
    "video": ("video.mp4", "video/mp4"),
    "sticker": ("sticker.webp", "image/webp"),
    "document": ("document", "application/octet-stream"),
}


def incoming(tg, message):
    for kind, (name, mime) in TELEGRAM_KINDS.items():
        if not (item := message.get(kind)):
            continue
        if kind == "photo":
            item = max(item, key=lambda v: v["width"] * v["height"])
        if kind == "sticker":
            if item.get("is_video"):
                name, mime = "sticker.webm", "video/webm"
            elif item.get("is_animated"):
                name, mime = "sticker.tgs", "application/x-tgsticker"
        if kind == "voice" and (
            item.get("file_size", 0) > 16 << 20 or item.get("duration", 0) > 600
        ):
            raise BridgeError("Keep each voice note under 10 minutes and 16 MiB.")
        if item.get("file_size", 0) > MAX_FILE:
            raise BridgeError("Send files up to 20 MiB.")
        info = tg.call("getFile", file_id=item["file_id"])
        path = info.get("file_path", "")
        if (
            not re.fullmatch(r"[a-z_]+/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", path)
            or info.get("file_size", 0) > MAX_FILE
        ):
            raise BridgeError("Telegram did not return a valid file under 20 MiB.")
        data = request(
            "api.telegram.org",
            "/file/bot" + tg.token + "/" + quote(path),
            binary=True,
            limit=MAX_FILE,
            timeout=45,
        )
        if kind == "voice" and (not data.startswith(b"OggS") or len(data) > 16 << 20):
            raise BridgeError("Send an Ogg voice note up to 16 MiB.")
        name = filename(item.get("file_name") or name)
        mime = (item.get("mime_type") or mime).split(";")[0].strip().lower()
        return File(name, mime, data)
    return None


def media_kind(file):
    mime = file.mime
    if file.data.startswith(b"OggS") and not mime.startswith("video/"):
        return "Voice"
    if (
        mime in ("image/jpeg", "image/png") or file.data.startswith((b"\xff\xd8\xff", b"\x89PNG"))
    ) and len(file.data) <= 10 << 20:
        return "Photo"
    if mime == "image/gif":
        return "Animation"
    if mime in ("audio/mpeg", "audio/mp4", "audio/x-m4a"):
        return "Audio"
    if mime == "video/mp4":
        return "Video"
    return "Document"


def send_file(tg, file, values, *, as_document=False):
    kind = "Document" if as_document else media_kind(file)
    if kind == "Voice" and file.mime != "audio/ogg":
        file = File("voice.ogg", "audio/ogg", file.data)
    try:
        return tg_file(tg, "send" + kind, values, kind.lower(), file)
    except RemoteError as e:
        if e.status != 400 or kind == "Document":
            raise
        # Rejected dimensions, codec or GIF. Never retry an ambiguous upload.
        return tg_file(tg, "sendDocument", values, "document", file)


def download_attachment(dot, attachment):
    file = attachment.get("file") or {}
    fid = attachment.get("file_id") or file.get("file_id") or file.get("id")
    if any(file.get(k) and file[k] != fid for k in ("id", "file_id")):
        raise BridgeError("Could not verify the Dot file.")
    return download(dot, fid)


def set_avatar(tg, file):
    """Only for an explicit owner request on a static Telegram or Dot picture."""
    if file.data.startswith(b"\x89PNG\r\n\x1a\n"):
        source = "png"
    elif file.data.startswith(b"\xff\xd8\xff"):
        source = "jpeg"
    else:
        raise BridgeError("Use a JPEG or PNG for the bot picture.")
    return publish_avatar(tg, avatar_convert(file.data, source))


def avatar_convert(data, source):
    """Strip metadata and preserve a margin for the circular crop."""
    try:
        with Image.open(io.BytesIO(data), formats=[source.upper()]) as image:
            if image.width * image.height > 20_000_000 or getattr(image, "is_animated", False):
                raise ValueError
            image = ImageOps.exif_transpose(image)
            image = ImageOps.contain(image.convert("RGBA"), (512, 512), Image.Resampling.LANCZOS)
            target = Image.new("RGB", (640, 640), "black")
            target.paste(image, ((640 - image.width) // 2, (640 - image.height) // 2), image)
            out = io.BytesIO()
            target.save(out, format="JPEG", quality=95)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise BridgeError("Choose a static JPEG or PNG up to 20 megapixels.") from exc
    return File("avatar.jpg", "image/jpeg", out.getvalue())


def publish_avatar(tg, file):
    tg.verify()
    result = tg_file(
        tg,
        "setMyProfilePhoto",
        {"photo": {"type": "static", "photo": "attach://avatar"}},
        "avatar",
        file,
    )
    if result is not True:
        raise BridgeError("Telegram did not confirm the profile change.")
    return result


def sync_avatar(tg):
    return publish_avatar(tg, avatar_jpeg(tg.dot))
