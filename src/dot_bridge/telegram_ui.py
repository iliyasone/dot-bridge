"""ChatGPT message presentation and private Telegram votes."""

from __future__ import annotations

import contextlib
import logging
import re
import secrets
import time

from . import media
from .choices import CLOSED, check_open, picker_of, question
from .dot import DOT_URL, BridgeError, RemoteError, reconnect_urls


def visible(msg, owner=False):
    content = msg.get("content") or {}
    text = (content.get("text") or "").strip()
    files = []
    notices = []
    if owner and text:
        text = "You in ChatGPT\n" + text
    for a in content.get("attachments") or []:
        kind = a.get("type") if isinstance(a, dict) else None
        if kind == "file":
            files.append(a)
        elif kind == "link":
            link = a.get("url") or (a.get("link") or {}).get("url")
            if isinstance(link, str) and re.fullmatch(r"https?://[^\s<>]+", link):
                if link not in text:
                    notices.append(link)
            elif not text:
                notices.append("Link in Dot — " + DOT_URL)
        elif kind == "thread":
            notices.append("Task in Dot — " + DOT_URL)
        elif kind == "call":
            duration = int(a.get("duration_ms") or 0) // 1000
            notices.append(
                (f"Call, {duration // 60}:{duration % 60:02d}" if duration else "Call in Dot")
                + " — "
                + DOT_URL
            )
        elif kind == "widget" and (links := reconnect_urls(a)):
            notices.extend(f"[Open connection settings]({u})" for u in links if u not in text)
        else:
            notices.append("Open this card in ChatGPT — " + DOT_URL)
    if msg.get("task_id"):
        notices.append("Task in Dot — " + DOT_URL)
    if (msg.get("message_metadata") or {}).get("browser_activity"):
        notices.append("Open the browser in Dot — " + DOT_URL)
    return text, files, list(dict.fromkeys(notices))


def button(label, nonce, value):
    return {"text": label, "callback_data": f"q:{nonce}:{value}"}


def keyboard(q, nonce, selected):
    rows = []
    for i, label in enumerate(q.options):
        prefix = ("☑ " if i in selected else "☐ ") if q.multi else ""
        caption = label if len(label) <= 48 and "\n" not in label else str(i + 1)
        rows.append([button(prefix + caption, nonce, i)])
    if q.multi:
        rows.append([button("Submit selection", nonce, "done")])
    return {"inline_keyboard": rows}


def present_vote(tg, q, mid, parent):
    """Telegram sends poll_answer only for a bot's own non-anonymous poll."""
    nonce = secrets.token_hex(12)
    info = {"mid": mid, "hash": q.signature, "when": int(time.time())}
    args = tg.target(parent) | {"protect_content": True}
    result = None
    if q.pollable:
        try:
            result = tg.call(
                "sendPoll",
                question=q.text,
                options=[{"text": s} for s in q.options],
                is_anonymous=False,
                allows_multiple_answers=q.multi,
                allows_revoting=False,
                shuffle_options=False,
                allow_adding_options=False,
                **args,
            )
        except RemoteError as e:
            if e.status != 400:
                raise
        if result is not None:
            info["poll"] = result["poll"]["id"]
    if result is None:
        title = q.text
        if any(len(label) > 48 or "\n" in label for label in q.options):
            title += "\n\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(q.options, 1))
        if q.multi and (q.minimum != 1 or q.maximum != len(q.options)):
            title += f"\n\nSelect between {q.minimum} and {q.maximum}."
        if len(title.encode("utf-16-le")) > 8000:
            return tg.plain("Open the full question in ChatGPT — " + DOT_URL, parent)
        result = tg.call(
            "sendMessage",
            text=title,
            reply_markup=keyboard(q, nonce, []),
            link_preview_options={"is_disabled": True},
            **args,
        )
    info["tg"] = result["message_id"]
    tg.state.setdefault("votes", {})[nonce] = info
    return result


def clear_vote(tg, info):
    with contextlib.suppress(BridgeError):
        if info.get("poll"):
            tg.call("stopPoll", chat_id=tg.owner, message_id=info["tg"])
        else:
            tg.call(
                "editMessageReplyMarkup",
                chat_id=tg.owner,
                message_id=info["tg"],
                reply_markup={"inline_keyboard": []},
            )


def close_votes(tg, mid):
    for info in tg.state.get("votes", {}).values():
        if info["mid"] == mid and not info.get("closed"):
            info["closed"] = True
            clear_vote(tg, info)


def answer_vote(tg, update):
    poll = update.get("poll_answer") or {}
    cb = update.get("callback_query") or {}
    user = poll.get("user") or cb.get("from") or {}
    if user.get("id") != tg.owner or user.get("is_bot") or poll.get("voter_chat"):
        return
    votes = tg.state.get("votes", {})
    if poll:
        nonce = next(
            (k for k, v in votes.items() if v.get("poll") and v["poll"] == poll.get("poll_id")),
            None,
        )
        if not nonce or not poll.get("option_ids"):
            return
    else:
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        match = re.fullmatch(r"q:([a-f0-9]{24}):(\d{1,2}|done)", cb.get("data") or "")
        if (
            not match
            or chat.get("type") != "private"
            or chat.get("id") != tg.owner
            or cb.get("inline_message_id")
            or msg.get("business_connection_id")
            or not cb.get("id")
        ):
            return
        nonce, value = match.groups()
        if (
            nonce not in votes
            or votes[nonce].get("poll")
            or votes[nonce]["tg"] != msg.get("message_id")
        ):
            return
        with contextlib.suppress(BridgeError):
            tg.call("answerCallbackQuery", callback_query_id=cb["id"])
    info = votes[nonce]
    if info.get("closed"):
        return
    if info["when"] + 7 * 86400 < time.time() or info.get("reserved"):
        raise BridgeError(CLOSED)
    mid = info["mid"]
    dot = tg.dot
    dot.verify()
    msg = dot.message(mid)
    q = question(dot, msg)
    if not q or q.signature != info["hash"]:
        close_votes(tg, mid)
        tg.save()
        raise BridgeError(CLOSED)
    if poll:
        selected = poll["option_ids"]
    elif value == "done":
        if not q.multi:
            raise BridgeError(CLOSED)
        selected = info.get("chosen", [])
    elif q.multi:
        i = int(value)
        if not 0 <= i < len(q.options):
            raise BridgeError(CLOSED)
        if info.get("toggle") != update["update_id"]:
            chosen = set(info.get("chosen", []))
            chosen.symmetric_difference_update({i})
            if len(chosen) > q.maximum:
                raise BridgeError(f"Select up to {q.maximum} options.")
            info.update(chosen=sorted(chosen), toggle=update["update_id"])
            tg.save()
        tg.call(
            "editMessageReplyMarkup",
            chat_id=tg.owner,
            message_id=info["tg"],
            reply_markup=keyboard(q, nonce, info["chosen"]),
        )
        return
    else:
        selected = [int(value)]
    q.validate(selected)
    if q.kind == "picker":
        check_open(dot, msg)
    if q.kind == "text":
        # Plain-text lists do not have server-side status. Do not resurrect an old question.
        if any(
            m.get("account_user_id") == tg.config.owner and not m.get("deleted_at")
            for m in dot.after(mid)
        ):
            close_votes(tg, mid)
            tg.save()
            raise BridgeError(CLOSED)
    # Reserve all copies, including a repeat requested via /last, before posting.
    for v in votes.values():
        if v["mid"] == mid:
            v["reserved"] = True
    tg.save()
    if q.kind in ("form", "confirm"):
        q.submit_form(dot, mid, selected)
        tg.wake(info["tg"])
    else:
        text = "\n".join(q.options[i] for i in selected)
        tg.post(
            text,
            update["update_id"],
            info["tg"],
            reply_to=mid,
            selection=selected[0] if q.kind == "picker" else None,
        )
    close_votes(tg, mid)
    tg.save()
    if not poll:
        tg.plain("You chose “" + "”, “".join(q.options[i] for i in selected) + "”.", info["tg"])


def deliver(tg, msg, parent, job, *, owner=False):
    """Checkpoint independent text chunks, votes and file parts after every accepted send."""
    mid = msg["id"]
    text, files, notices = visible(msg, owner)
    content = msg.get("content") or {}
    q = None
    if not owner:
        try:
            q = question(tg.dot, msg)
        except BridgeError:
            # Never submit an uninspected form.
            pass
        if q:
            if any(
                v["mid"] == mid and v.get("reserved") for v in tg.state.get("votes", {}).values()
            ):
                q = None
                notices.append("This answer was already submitted. Check ChatGPT — " + DOT_URL)
            else:
                text = ""
        elif content.get("elicitation"):
            if content["elicitation"].get("status") in (None, "", "pending"):
                notices.append("Dot needs your input in ChatGPT — " + DOT_URL)
        elif picker_of(msg).get("options"):
            p = picker_of(msg)
            if type(p.get("selected")) is int and 0 <= p["selected"] < len(p["options"]):
                notices.append("You chose “" + p["options"][p["selected"]] + "”.")
            elif p.get("selected") is None:
                notices.append("See the choices in ChatGPT — " + DOT_URL)
    if not any([text, files, q, notices]):
        text = "Message in Dot — " + DOT_URL
    if text and len(files) == 1 and len(text.encode("utf-16-le")) <= 2000 and not notices:
        caption, text = text, ""
    else:
        caption = None
    output = "\n\n".join(filter(None, [text, *notices]))
    if output and not job.get("text_done"):
        tg.send(output, parent, job.get("parts", 0), delivery=job, dot_id=mid)
        job["text_done"] = True
        tg.save()
    for i, attachment in enumerate(files):
        if i < job.get("files", 0):
            continue
        args = tg.target(parent)
        if caption:
            args["caption"] = caption
        try:
            f = media.download_attachment(tg.dot, attachment)
        except BridgeError as e:
            job["tries"] = job.get("tries", 0) + 1
            tg.save()
            if isinstance(e, RemoteError) and e.status not in (400, 404, 410) and job["tries"] < 4:
                raise
            logging.warning(
                "Dot media unavailable (%s, HTTP %s)", type(e).__name__, getattr(e, "status", 0)
            )
            fallback = "File unavailable. Open in Dot — " + DOT_URL
            result = tg.plain((caption + "\n\n" if caption else "") + fallback, parent)
        else:
            try:
                result = media.send_file(tg, f, args)
            except RemoteError as e:
                if e.status != 400:
                    raise
                result = tg.plain(
                    (caption + "\n\n" if caption else "")
                    + "Telegram rejected this file. Open in Dot — "
                    + DOT_URL,
                    parent,
                )
            if media.media_kind(f) in ("Voice", "Audio"):
                job["audio"] = True
        tg.link(mid, result, index=i)
        job.update(files=i + 1, tries=0)
        tg.save()
    if q and not job.get("question"):
        result = present_vote(tg, q, mid, parent)
        tg.link(mid, result)
        job["question"] = True
        tg.save()
