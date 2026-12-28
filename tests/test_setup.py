"""Integration tests use synthetic logins, users and network responses only."""

import contextlib
import copy
import io
import json
import os
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from test_bridge import CFG, PRIMARY, ROOM, Base, msg, update

from dot_bridge import cli, media
from dot_bridge.dot import BridgeError, Dot, Settings, discover
from dot_bridge.storage import instance_lock, write_private
from dot_bridge.telegram_bot import Telegram

BOT = {"id": 123, "is_bot": True, "username": "dot_test_bot"}
PRIVATE = {"type": "private", "id": 42}


class StartupTest(Base):
    def setUp(self):
        super().setUp()
        self.data = self.path / "data"
        self.auth = self.path / "login"
        self.token = self.path / "bot"
        self.token.write_text("123:dummy")
        write_private(
            self.auth,
            {
                "tokens": {
                    "account_id": "account",
                    "access_token": "test-access",
                    "refresh_token": "test-refresh",
                }
            },
        )
        self.args = [
            "--data-dir",
            str(self.data),
            "init",
            "--auth-file",
            str(self.auth),
            "--token-file",
            str(self.token),
            "--owner-id",
            "42",
        ]

    def invoke(self, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = cli.main(args)
        for value in ("123:dummy", "test-access", "test-refresh", str(self.auth)):
            self.assertNotIn(value, out.getvalue())
        return result, out.getvalue()

    def test_init_and_check_against_fake_services(self):
        methods = []

        def api(host, path, **kwargs):
            if host == "api.telegram.org":
                method = path.split("/")[-1]
                methods.append(method)
                result = {
                    "getMe": BOT,
                    "getWebhookInfo": {},
                    "getChat": PRIVATE,
                    "getUpdates": [update(20)],
                }[method]
                return {"ok": True, "result": result}
            self.assertEqual(host, "chatgpt.com")
            self.assertIsNone(kwargs["body"])
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-access")
            return {"/backend-api/tbo/primary": PRIMARY, "/backend-api/messaging/rooms/room": ROOM}[
                path
            ]

        with (
            patch("dot_bridge.dot.request", side_effect=api),
            patch("dot_bridge.telegram_bot.request", side_effect=api),
        ):
            code, output = self.invoke(self.args)
            self.assertEqual(code, 0, output)
            self.assertEqual(methods, ["getMe", "getWebhookInfo", "getChat", "getUpdates"])
            methods.clear()
            code, output = self.invoke(["--data-dir", str(self.data), "check"])
            self.assertEqual(code, 0, output)
            self.assertEqual(methods, ["getMe", "getWebhookInfo", "getChat"])
            self.assertEqual(self.invoke(self.args)[0], 1)
        cfg = Settings.load(self.data)
        self.assertEqual(
            (cfg.account, cfg.dot, cfg.room, cfg.owner, cfg.assistant),
            ("account", "agent", "room", "owner", "bot"),
        )
        self.assertEqual((cfg.telegram_owner, cfg.bot_id), (42, 123))
        self.assertEqual(json.loads((self.data / "telegram.json").read_text()), {"offset": 21})
        self.assertEqual((self.data / "telegram.token").read_text().strip(), "123:dummy")
        self.assertNotIn(str(self.auth), repr(cfg))
        for p in self.data.iterdir():
            if os.name == "posix":
                self.assertEqual(p.stat().st_mode & 0o077, 0)
            if p.suffix == ".json":
                for value in ("123:dummy", "test-access", "test-refresh"):
                    self.assertNotIn(value, p.read_text())

    def test_discovery_rejects_group_changed_primary_and_unknown_members(self):
        for change in ("group", "owner", "pending", "extra", "paused", "unrelated", "missing"):
            p, r = copy.deepcopy(PRIMARY), copy.deepcopy(ROOM)
            if change == "group":
                r["type"] = "group"
            if change == "owner":
                p["profile"]["owner_account_user_id"] = "elsewhere"
            if change == "pending":
                r["has_pending_other_members"] = True
            if change == "extra":
                r["members"].append({"account_user_id": "guest"})
            if change == "paused":
                p["profile"]["is_paused"] = True
            if change == "unrelated":
                p["selection"]["messaging_room_id"] = "another"
            if change == "missing":
                r["members"].pop()
            with self.subTest(case=change), patch("dot_bridge.dot.request", side_effect=[p, r]):
                with self.assertRaises(BridgeError):
                    discover(self.auth, 42, BOT["username"], BOT["id"])

    def test_bad_login_never_contacts_telegram(self):
        for auth in (
            {"disabled": True, "access_token": "x", "account_id": "a"},
            {"tokens": {}},
            {"access_token": "x\nheader", "account_id": "a"},
        ):
            write_private(self.auth, auth)
            with patch("dot_bridge.cli.telegram_api") as call:
                self.assertEqual(self.invoke(self.args)[0], 1)
                call.assert_not_called()
                self.assertFalse((self.data / "settings.json").exists())

    def test_pair_requires_exact_secret_and_private_sender(self):
        other = update(1, "/start")
        forwarded = update(2, "/start example")
        forwarded["message"]["forward_origin"] = {"type": "user"}
        group = update(3, "/start example")
        group["message"]["chat"]["type"] = "group"
        right = update(4, "/start example")
        call = Mock(side_effect=[[other, forwarded, group, right], PRIVATE])
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            patch.object(out, "isatty", return_value=True),
            patch("sys.stdin.isatty", return_value=True),
            patch("secrets.token_urlsafe", return_value="example"),
            patch("builtins.input", return_value="yes"),
        ):
            self.assertEqual(cli.pair(call, BOT), (42, 5))
            call.assert_called_with("getChat", chat_id=42)

    def test_pair_expiration(self):
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            patch.object(out, "isatty", return_value=True),
            patch("sys.stdin.isatty", return_value=True),
            patch("time.monotonic", side_effect=[10, 191]),
        ):
            with self.assertRaisesRegex(BridgeError, "expired"):
                cli.pair(Mock(), BOT)

    def test_reject_mismatched_bot_identity_and_existing_webhook(self):
        bot = Telegram(self.dot, "dummy", self.path)
        for me, webhook in (
            (BOT | {"id": 88}, {}),
            (BOT | {"username": "another_bot"}, {}),
            (BOT, {"url": "https://example.org/"}),
        ):
            bot.call = Mock(side_effect=[me, webhook])
            with self.assertRaises(BridgeError):
                bot.verify()

    def test_lock_blocks_second_process_and_allows_restart(self):
        with instance_lock(self.data):
            with self.assertRaises(BridgeError), instance_lock(self.data):
                self.fail("Lock conflict was ignored")
        with instance_lock(self.data):
            self.assertTrue((self.data / "bridge.lock").exists())

    @unittest.skipUnless(os.name == "posix", "Unix permissions")
    def test_directory_must_be_private(self):
        self.data.mkdir()
        self.data.chmod(0o755)
        with self.assertRaises(BridgeError), instance_lock(self.data):
            self.fail("Expected a private data directory")

    def test_sync_is_opt_in_and_does_not_play_back_the_gap(self):
        dot = Dot(CFG)
        dot.verify = Mock()
        dot.api = Mock(return_value={"items": [msg(1, text="before")]})
        dot.after = Mock(
            side_effect=[
                [msg(2, "owner", "a"), msg(3, text="b")],
                [msg(4, "owner", "c"), msg(5, text="d")],
            ]
        )
        tg = Telegram(dot, "dummy", self.data)
        tg.call = Mock(return_value={"message_id": 88})
        tg.baseline()
        tg.follow_up()
        tg.call.assert_not_called()
        tg.handle(update(text="/sync on"))
        tg.call.reset_mock()
        tg.follow_up()
        self.assertEqual(
            [c.kwargs["text"] for c in tg.call.call_args_list], ["You in ChatGPT\nc", "d"]
        )
        self.assertEqual([c.args[0] for c in dot.after.call_args_list], ["1", "3"])

    def test_avatar_is_generated_in_memory_and_metadata_removed(self):
        with io.BytesIO() as src:
            Image.new("RGBA", (60, 80), (60, 20, 10, 255)).save(src, format="PNG")
            data = media.avatar_convert(src.getvalue(), "png")
        with Image.open(io.BytesIO(data.data)) as result:
            self.assertEqual(result.size, (640, 640))
            self.assertEqual(result.format, "JPEG")
            self.assertFalse(result.getexif())
        with self.assertRaises(BridgeError):
            media.avatar_convert(b"not an image", "png")
