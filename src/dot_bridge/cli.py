"""Interactive setup and foreground commands for the Telegram bridge."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import re
import secrets
import sys
import time
from dataclasses import asdict
from functools import partial
from pathlib import Path

from . import speech
from .dot import BridgeError, Dot, Settings, discover, read_login
from .storage import instance_lock, write_private
from .telegram_bot import UPDATES, Telegram, bot_identity, owner_message, telegram_api


def home():
    return Path(os.environ.get("DOT_BRIDGE_HOME") or Path.home() / ".dot-bridge").expanduser()


def login_path():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser() / "auth.json"


def validate_token(value):
    value = value.strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", value):
        raise BridgeError("Expected a Telegram bot token from BotFather.")
    return value


def read_token(path):
    try:
        return validate_token(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError) as e:
        raise BridgeError("Could not read the Telegram token file.") from e


def private_chat(call, owner):
    if type(owner) is not int or owner <= 0:
        raise BridgeError("Use a positive Telegram user ID.")
    chat = call("getChat", chat_id=owner)
    if chat.get("id") != owner or chat.get("type") != "private":
        raise BridgeError("Start a private chat with your bot and check your Telegram user ID.")


def pair(call, bot, owner=None):
    """Bind an explicit private chat or an unguessable, short-lived deep link."""
    if owner is not None:
        private_chat(call, owner)
        # A dedicated bot may have pending messages from before installation.
        pending = call("getUpdates", offset=-1, limit=1, timeout=0, allowed_updates=UPDATES)
        return owner, pending[-1]["update_id"] + 1 if pending else 0
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise BridgeError(
            "Use a terminal for pairing or supply --owner-id for an existing private chat."
        )
    challenge = secrets.token_urlsafe(24)
    print("Open this private link in your Telegram account and press Start within three minutes.")
    print(f"https://t.me/{bot['username']}?start={challenge}", flush=True)
    expires = time.monotonic() + 180
    offset = 0
    while time.monotonic() < expires:
        rows = call(
            "getUpdates",
            offset=offset,
            timeout=min(20, max(1, int(expires - time.monotonic()))),
            allowed_updates=UPDATES,
        )
        for update in rows:
            offset = update["update_id"] + 1
            sender = ((update.get("message") or {}).get("from") or {}).get("id")
            if type(sender) is not int or sender <= 0 or sender == bot["id"]:
                continue
            message = owner_message(update, sender)
            if not message or not secrets.compare_digest(
                (message.get("text") or "").encode(), f"/start {challenge}".encode()
            ):
                continue
            if time.monotonic() >= expires:
                break
            private_chat(call, sender)
            print(f"Pairing request from Telegram user {sender}.")
            if input("Did you just open the link on this account? [y/N] ").strip().lower() not in (
                "y",
                "yes",
            ):
                raise BridgeError("Pairing cancelled.")
            return sender, offset
    raise BridgeError("Pairing link expired. Run init again for a fresh link.")


def initialize(directory, args):
    if any(
        (directory / name).exists() for name in ("settings.json", "mirror.json", "telegram.json")
    ):
        raise BridgeError(
            "This directory already contains bridge data. Use check or choose a fresh data directory."
        )
    credential = args.auth_file.expanduser().absolute()
    account, _ = read_login(credential)
    destination = directory / "telegram.token"
    if args.token_file:
        token = read_token(args.token_file.expanduser())
    elif destination.exists():
        token = read_token(destination)
    elif sys.stdin.isatty():
        token = validate_token(getpass.getpass("BotFather token (hidden): "))
    else:
        raise BridgeError("Use an interactive terminal or supply --token-file.")
    if destination.exists() and read_token(destination) != token:
        raise BridgeError("The existing token belongs to a different setup. Use a fresh directory.")
    call = partial(telegram_api, token)
    me = bot_identity(call)
    print(f"Verified Telegram bot @{me['username']}.")
    owner, offset = pair(call, me, args.owner_id)
    cfg = discover(credential, owner, me["username"], me["id"])
    if cfg.account != account:
        raise BridgeError("The ChatGPT account changed during setup. Pair again.")
    # No server responses, bearer credentials or message text are stored here.
    write_private(destination, token + "\n")
    write_private(directory / "telegram.json", {"offset": offset})
    write_private(directory / "settings.json", asdict(cfg))
    print("Paired a private chat with your personal Dot. Start polling with dot-bridge run.")
    print("Use /sync on in Telegram to include new messages from other Dot clients.")


def load_bridge(directory):
    cfg = Settings.load(directory)
    token = read_token(directory / "telegram.token")
    tg = Telegram(Dot(cfg), token, directory)
    tg.verify()
    private_chat(tg.call, tg.owner)
    tg.dot.verify()
    return tg


def parser():
    p = argparse.ArgumentParser(
        prog="dot-bridge",
        description="Connect a personal ChatGPT Dot to one private Telegram chat.",
    )
    p.add_argument(
        "--data-dir",
        type=Path,
        default=home(),
        help="Private directory for settings and state (default DOT_BRIDGE_HOME or ~/.dot-bridge)",
    )
    subs = p.add_subparsers(dest="command", required=True)
    setup = subs.add_parser(
        "init", help="Verify a local ChatGPT login and pair a dedicated Telegram bot"
    )
    setup.add_argument(
        "--auth-file",
        type=Path,
        default=login_path(),
        help="Existing ChatGPT login JSON (default CODEX_HOME/auth.json)",
    )
    setup.add_argument(
        "--token-file",
        type=Path,
        help="Import a BotFather token from a private file instead of a prompt",
    )
    setup.add_argument(
        "--owner-id",
        type=int,
        help="Skip the link if this Telegram user already pressed Start in a private chat",
    )
    subs.add_parser("check", help="Verify both connections without posting or polling")
    subs.add_parser("run", help="Start long polling in the foreground")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    directory = args.data_dir.expanduser().absolute()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.command == "check":
            load_bridge(directory)
            print("Telegram and the personal Dot conversation are verified.")
            print("Local read-aloud is " + ("configured." if speech.available() else "disabled."))
            return 0
        with instance_lock(directory):
            if args.command == "init":
                initialize(directory, args)
            else:
                load_bridge(directory).run()
        return 0
    except (KeyboardInterrupt, EOFError):
        return 130
    except BridgeError as exc:
        print(str(exc), file=sys.stderr)
    except OSError as exc:
        print(
            f"Local file or network operation failed ({type(exc).__name__}). Check permissions.",
            file=sys.stderr,
        )
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        print(
            "Unexpected response or configuration format. Check your login and bot settings.",
            file=sys.stderr,
        )
    return 1
