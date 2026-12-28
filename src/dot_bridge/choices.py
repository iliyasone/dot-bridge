"""Bind a Telegram vote to the exact Dot question. Never store prompt text or labels."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from .dot import DOT_URL, BridgeError

CLOSED = f"This question changed or was closed. Check it at {DOT_URL}"


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def picker_of(msg):
    return (msg.get("message_metadata") or {}).get("option_picker") or {}


def definition(e):
    return {k: e.get(k) for k in ("request_id", "thread_id", "turn_id", "params")}


@dataclass(frozen=True, repr=False)
class Question:
    kind: str
    text: str
    options: list
    signature: str
    multi: bool = False
    minimum: int = 1
    maximum: int = 1
    field: str = ""
    values: tuple = ()
    fingerprint: str = ""

    @property
    def pollable(self):
        return (
            self.kind != "confirm"
            and len(self.options) >= 2
            and self.minimum == 1
            and (not self.multi or self.maximum == len(self.options))
            and len(self.text.encode("utf-16-le")) <= 600
            and all(len(s.encode("utf-16-le")) <= 200 and "\n" not in s for s in self.options)
        )

    def validate(self, selected):
        if not isinstance(selected, list) or not all(
            type(i) is int and 0 <= i < len(self.options) for i in selected
        ):
            raise BridgeError(CLOSED)
        if len(set(selected)) != len(selected) or not self.minimum <= len(selected) <= self.maximum:
            raise BridgeError(f"Select between {self.minimum} and {self.maximum} options.")

    def submit_form(self, dot, mid, selected):
        self.validate(selected)
        action = "accept"
        if self.kind == "confirm":
            if selected == [1]:
                action = "decline"
                content = None
            else:
                content = {self.field: True} if self.field else {}
        else:
            values = [self.values[i] for i in selected]
            content = {self.field: values if self.multi else values[0]}
        path = dot.messages + "/" + quote(mid, safe="") + "/elicitation/response"
        result = dot.api(
            path,
            {
                "request_fingerprint": self.fingerprint,
                "result": {"action": action, "content": content, "_meta": None},
            },
        )
        if result.get("status") != "applied":
            raise BridgeError(f"Dot did not confirm the selection. Check it at {DOT_URL}")


def valid(options):
    return (
        isinstance(options, list)
        and 1 <= len(options) <= 12
        and all(
            isinstance(o, str)
            and o.strip()
            and len(o) <= 500
            and not re.search(r"[\x00-\x08\x0b-\x1f\u202a-\u202e\u2066-\u2069]", o)
            for o in options
        )
        and len({o.strip() for o in options}) == len(options)
    )


def plain_question(text):
    """Only treat an explicit choice followed by a short list as a text poll."""
    if "\x60" in text or len(text) > 2400:
        return None
    head, options = [], []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.fullmatch(r"(?:\d{1,2}[.)]|[^\W\d_][.)]|[-•*☐□])\s+(.*)", line)
        if match:
            options.append(match[1].strip().strip("*"))
        elif options:
            return None
        else:
            head.append(line)
    title = "\n".join(head)
    if not valid(options) or len(options) < 2 or not re.search(r"[?:]\s*$", title):
        return None
    # Native pickers and form schemas work in every language. This fallback is conservative.
    if not re.search(
        r"\b(?:choose|pick|select|which|выбер(?:ите|и)|выбрать|отметьте|как(?:ой|ие|ую))\b",
        title,
        re.IGNORECASE,
    ):
        return None
    multi = bool(
        re.search(
            r"несколько|множествен|все подходящие|multiple|several|all that|one or more|☐|□",
            text,
            re.IGNORECASE,
        )
    )
    return Question("text", title, options, digest(text), multi, 1, len(options) if multi else 1)


def enums(prop):
    if set(prop) - {
        "type",
        "enum",
        "enumNames",
        "title",
        "description",
        "oneOf",
        "anyOf",
        "default",
    }:
        return None, None
    modes = set(prop) & {"enum", "oneOf", "anyOf"}
    if not modes and prop.get("type") == "boolean":
        return ["Yes", "No"], (True, False)
    if len(modes) != 1:
        return None, None
    mode = modes.pop()
    entries = prop[mode]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 12:
        return None, None
    if mode == "enum":
        values = entries
        names = prop.get("enumNames", [str(v) for v in values])
    else:
        if not all(
            isinstance(item, dict)
            and "const" in item
            and not set(item) - {"const", "type", "title"}
            for item in entries
        ):
            return None, None
        values = [item["const"] for item in entries]
        names = [item.get("title", str(item["const"])) for item in entries]
    if (
        not valid(names)
        or len(values) != len(names)
        or not all(type(x) in (str, int, bool) for x in values)
        or len(set(values)) != len(values)
    ):
        return None, None
    return names, tuple(values)


def form_question(dot, msg, e):
    if not isinstance(e, dict) or e.get("status") not in (None, "", "pending"):
        return None
    params = e.get("params") or {}
    schema = params.get("requestedSchema") or {}
    properties = schema.get("properties")
    required = schema.get("required", [])
    meta = params.get("_meta") or {}
    if (
        not e.get("request_id")
        or not e.get("thread_id")
        or params.get("threadId") != e["thread_id"]
        or params.get("turnId")
        and params["turnId"] != e.get("turn_id")
        or params.get("mode") not in ("form", None, "")
        or params.get("serverName") in ("browser", "browser-use")
        or not isinstance(properties, dict)
        or not isinstance(meta, dict)
        or schema.get("type") != "object"
        or len(properties) > 1
        or set(schema)
        - {
            "type",
            "title",
            "description",
            "properties",
            "required",
            "additionalProperties",
            "$schema",
        }
        or not isinstance(required, list)
        or any(field not in properties for field in required)
    ):
        return None
    lines = []

    def add(s):
        if isinstance(s, str) and s.strip() and not any(s.strip() in line for line in lines):
            lines.append(s.strip())

    add((msg.get("content") or {}).get("text"))
    add(params.get("message"))
    if not params.get("message"):
        return None
    add(meta.get("reason"))
    add(schema.get("description"))
    field = next(iter(properties), "")
    prop = properties.get(field, {})
    if not isinstance(prop, dict):
        return None
    add(prop.get("title"))
    add(prop.get("description"))
    special = meta.get("openai/confirmation")
    tool = meta.get("codex_approval_kind") == "mcp_tool_call"
    if tool:
        # Only single-use approvals with the parameters displayed in full.
        if (
            properties
            or meta.get("codex_requires_user_input")
            or not isinstance(meta.get("tool_params"), dict)
        ):
            return None
        add(params.get("serverName"))
        add(meta.get("tool_name"))
        args = meta["tool_params"]
        if re.search(
            r"password|cookie|secret|token|authorization|api[_-]?key",
            json.dumps(args),
            re.IGNORECASE,
        ):
            return None
        add(json.dumps(args, ensure_ascii=False, indent=2))
    elif set(meta) - {"reason", "openai/confirmation"}:
        return None
    elif special is not None:
        if (
            not isinstance(special, dict)
            or special.get("version") != 1
            or not field
            or special.get("field") != field
            or prop.get("type") != "boolean"
            or required != [field]
        ):
            return None
        p = special.get("presentation") or {}
        add(p.get("title"))
        for item in p.get("fields", []):
            if not isinstance(item.get("value"), str):
                return None
            add((item.get("label") or "") + " " + item["value"])
    if len("\n\n".join(lines)) > 3300:
        return None
    kind = "form"
    values = ()
    multi = prop.get("type") == "array"
    if not properties or special is not None:
        kind = "confirm"
        labels = ["Allow once", "Decline"]
    else:
        if not field or re.search(r"password|secret|token|pin_code", field, re.IGNORECASE):
            return None
        if multi and (
            set(prop)
            - {
                "type",
                "title",
                "description",
                "items",
                "minItems",
                "maxItems",
                "uniqueItems",
                "default",
            }
            or not isinstance(prop.get("items"), dict)
        ):
            return None
        labels, values = enums(prop["items"] if multi else prop)
        if not labels:
            return None
    low = prop.get("minItems", 1) if multi else 1
    high = prop.get("maxItems", len(labels)) if multi else 1
    if not (type(low) is type(high) is int and 0 <= low <= high <= len(labels)):
        return None
    path = dot.messages + "/" + quote(msg["id"], safe="") + "/elicitation?inspect=true"
    check = dot.api(path)
    live = check.get("elicitation") or {}
    fingerprint = check.get("request_fingerprint")
    if not (
        check.get("can_respond") is True
        and check.get("runtime_status") == "pending"
        and fingerprint
        and live.get("status") in (None, "", "pending")
        and definition(live) == definition(e)
    ):
        return None
    return Question(
        kind,
        "\n\n".join(lines),
        labels,
        digest([definition(e), lines, fingerprint]),
        multi,
        low,
        high,
        field,
        values,
        fingerprint,
    )


def question(dot, msg):
    content = msg.get("content") or {}
    text = str(content.get("text") or "").strip()
    if content.get("elicitation") is not None:
        try:
            return form_question(dot, msg, content["elicitation"])
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
    picker = picker_of(msg)
    if picker:
        labels = picker.get("options")
        if not valid(labels) or picker.get("selected") is not None:
            return None
        if any(
            picker.get(k)
            for k in ("multiple", "allow_multiple", "allows_multiple_answers", "multi_select")
        ):
            return Question(
                "text",
                text or "Choose an option",
                labels,
                digest([text, picker]),
                True,
                1,
                len(labels),
            )
        return Question("picker", text or "Choose an option", labels, digest([text, labels]))
    if not content.get("attachments"):
        return plain_question(text)
    return None


def check_open(dot, msg):
    """An older ChatGPT client can answer without updating the original 'selected' field."""
    root = msg.get("reply_root_message_id") or msg["id"]
    cursor = ""
    for _ in range(8):
        params = {"limit": 32, "reply_root_message_id": root}
        if cursor:
            params["before"] = cursor
        page = dot.api(dot.messages + "?" + urlencode(params))
        if not isinstance(page.get("items"), list):
            raise BridgeError(CLOSED)
        for reply in page["items"]:
            if (
                reply.get("account_user_id") == dot.config.owner
                and not reply.get("deleted_at")
                and (reply.get("reply_to") or {}).get("message_id") == msg["id"]
                and picker_of(reply).get("selection") is not None
            ):
                raise BridgeError(CLOSED)
        cursor = page.get("prev_cursor")
        if not cursor:
            return
    raise BridgeError(CLOSED)
