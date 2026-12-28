import copy
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from dot_bridge.dot import BridgeError, Dot, RemoteError, Settings, read_work_state, reply_rows
from dot_bridge.storage import write_private
from dot_bridge.telegram_bot import Telegram, chunks, owner_message, telegram_html
from dot_bridge.telegram_ui import visible

CFG = Settings("auth.json", "account", "agent", "room", "owner", "bot", 42, "dot_test_bot", 123)
PRIMARY = {
    "profile": dict(
        id="agent",
        scope="personal",
        messaging_room_id="room",
        owner_account_user_id="owner",
        status="active",
        is_paused=False,
        is_admin_paused=False,
    ),
    "selection": dict(aeon_id="agent", messaging_room_id="room", available=True),
}
ROOM = dict(
    id="room",
    type="DM",
    aeon_id="agent",
    creator_account_user_id="owner",
    membership_status="active",
    app_source="chatgpt:messaging",
    members=[
        dict(account_user_id="owner", can_message=True),
        dict(account_user_id="bot", aeon_id="agent", can_message=True),
    ],
)


def msg(n, who="bot", text="ok", **extra):
    return dict(
        id=str(n),
        created_at=f"2000-01-01T00:00:{n:02d}Z",
        account_user_id=who,
        content={"text": text},
        **extra,
    )


def update(uid=100, text="test"):
    return {
        "update_id": uid,
        "message": {
            "message_id": uid,
            "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "is_bot": False},
            "text": text,
        },
    }


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.dot = Dot(CFG)


class TransportTest(Base):
    def test_pair(self):
        self.dot.api = Mock(side_effect=[PRIMARY, ROOM])
        self.dot.verify()
        self.assertEqual(
            [c.args[0] for c in self.dot.api.call_args_list],
            ["/tbo/primary", "/messaging/rooms/room"],
        )

    def test_refuses_unverified_recipients_and_paused_dot(self):
        for obj, changes in [
            ("profile", {"scope": "work"}),
            ("selection", {"available": False}),
            ("profile", {"id": "different"}),
            ("selection", {"messaging_room_id": "old"}),
            ("profile", {"is_paused": True}),
            ("profile", {"is_admin_paused": True}),
            ("room", {"type": "Group"}),
            ("room", {"membership_status": "inactive"}),
            ("room", {"members": ROOM["members"] + [{"account_user_id": "guest"}]}),
            ("room", {"members": [ROOM["members"][0], ROOM["members"][1] | {"aeon_id": "other"}]}),
            ("room", {"has_pending_other_members": True}),
        ]:
            with self.subTest(changes=changes):
                p, r = copy.deepcopy(PRIMARY), copy.deepcopy(ROOM)
                (r if obj == "room" else p[obj]).update(changes)
                self.dot.api = Mock(side_effect=[p, r])
                with self.assertRaises(BridgeError):
                    self.dot.verify()
                self.assertTrue(all(len(c.args) == 1 for c in self.dot.api.call_args_list))

    def test_auth_rotates_but_never_switches_account(self):
        auth = self.path / "mock"
        self.dot = Dot(
            Settings(str(auth), "account", "agent", "room", "owner", "bot", 42, "bot", 123)
        )
        for token in ("one", "two"):
            auth.write_text(json.dumps(dict(account_id="account", access_token=token)))
            self.assertEqual(self.dot.headers()["Authorization"], "Bearer " + token)
        auth.write_text(json.dumps(dict(account_id="another", access_token="other")))
        with self.assertRaises(BridgeError):
            self.dot.headers()

    def test_uncertain_post_gets_reconciled_without_repost(self):
        key = str(uuid.uuid4())
        sent = msg(2, "owner", request_id=key)
        self.dot.api = Mock(side_effect=[RemoteError("test"), {"items": [sent]}])
        self.assertEqual(self.dot.send("hello", key), sent)
        payload = self.dot.api.call_args_list[0].args[1]
        self.assertEqual(payload["idempotency_token"], payload["request_id"])
        self.assertEqual(self.dot.api.call_count, 2)
        self.assertEqual(len(self.dot.api.call_args_list[1].args), 1)

    def test_unconfirmed_post_does_not_replay(self):
        self.dot.api = Mock(side_effect=[RemoteError("test"), {"items": [msg(2, "owner")]}])
        with self.assertRaisesRegex(BridgeError, "uncertain"):
            self.dot.send("hi", str(uuid.uuid4()))
        self.assertEqual(self.dot.api.call_count, 2)

    def test_newest_first_page_ignores_old_messages_and_other_questions(self):
        rows = [
            msg(7, text="irrelevant"),
            msg(6, "owner"),
            msg(5, "bot", "two"),
            msg(3, "bot", "one"),
            msg(4, deleted_at="now"),
            msg(2, "owner"),
            msg(1, text="previous"),
        ]
        self.assertEqual([m["id"] for m in reply_rows(rows, msg(2, "owner"), CFG)], ["3", "5"])

    def test_only_known_direct_replies_after_interruption(self):
        rows = [
            msg(8, reply_to={"message_id": "5"}),
            msg(7, "unknown"),
            msg(6, reply_to={"message_id": "2"}),
            msg(5, "owner"),
        ]
        self.assertEqual([m["id"] for m in reply_rows(rows, msg(2, "owner"), CFG)], ["6"])

    def test_excludes_unrelated_background_update(self):
        sent = msg(2, "owner")
        rows = [
            msg(3, text="real", message_metadata={"turn_trigger": "chatgpt_messaging"}),
            msg(4, text="other", message_metadata={"turn_trigger": "scheduled"}),
        ]
        self.assertEqual([m["id"] for m in reply_rows(rows, sent, CFG)], ["3"])

    def test_work_state_uses_only_metadata(self):
        for expected, root in [("active", "A"), ("idle", "A"), ("unknown", "B")]:
            ws = Mock()
            ws.recv.side_effect = [
                '{"id":1,"result":{}}',
                '{"method":"notice"}',
                json.dumps(
                    {"id": 2, "result": {"thread": {"id": root, "status": {"type": expected}}}}
                ),
            ]
            self.assertEqual(read_work_state(ws, "A"), expected)
            calls = [json.loads(call.args[0]) for call in ws.send.call_args_list]
            self.assertEqual(
                [x["method"] for x in calls], ["initialize", "initialized", "thread/read"]
            )
            self.assertEqual(calls[-1]["params"], {"threadId": "A", "includeTurns": False})

    def test_connector_widget_to_reconnect_link(self):
        item = msg(3, text="Login required")
        req = {
            "connector_id": "asdk_app_" + "b" * 32,
            "link_id": "link_" + "d" * 32,
            "action": "reauthenticate",
            "icon_url": "https://untrusted.example/link",
        }

        def card():
            return {
                "type": "widget",
                "product_sku": "aeon",
                "messages": [
                    {
                        "recipient": "all",
                        "content": {
                            "text": json.dumps({"kind": "connector_auth", "requests": [req]})
                        },
                    }
                ],
            }

        item["content"]["attachments"] = [card()]
        url = (
            "https://chatgpt.com/#settings/Connectors?connector=asdk_app_"
            + "b" * 32
            + "&selectedLinkId=link_"
            + "d" * 32
            + "&product-sku=AEON"
        )

        def content_text(row):
            text, _, notices = visible(row)
            return "\n".join([text, *notices])

        rendered = content_text(item)
        self.assertIn(url, rendered)
        self.assertNotIn("untrusted", rendered)
        self.assertIn("selectedLinkId", telegram_html(rendered))
        item["content"]["text"] = f"[Login]({url})"
        self.assertEqual(content_text(item).count("https://"), 1)
        req["link_id"] = "link_abc&redirect=example.com"
        item["content"] = {"text": "", "attachments": [card()]}
        self.assertNotIn("settings/Connectors", content_text(item))
        self.assertIn("chatgpt.com/dots", content_text(item))


class TelegramTest(Base):
    def setUp(self):
        super().setUp()
        self.bot = Telegram(self.dot, "dummy", self.path)
        self.bot.call = Mock(return_value=True)
        self.dot.verify = Mock()
        self.dot.send = Mock(return_value=msg(2, "owner"))
        self.dot.after = Mock(return_value=[msg(3, text="answer")])

    def test_owner_only(self):
        self.assertIsNotNone(owner_message(update(), 42))
        for patch_data in [
            {"from": {"id": 7}},
            {"chat": {"id": 7, "type": "private"}},
            {"chat": {"id": 42, "type": "group"}},
            {"from": {"id": 42, "is_bot": True}},
            {"via_bot": {"id": 7}},
            {"forward_origin": {"type": "hidden_user"}},
            {"sender_chat": {"id": 42}},
            {"business_connection_id": "test"},
        ]:
            u = update()
            u["message"].update(patch_data)
            self.assertIsNone(owner_message(u, 42))
        self.bot.handle({"update_id": 22, "edited_message": update()["message"]})
        self.bot.call.assert_not_called()
        self.dot.send.assert_not_called()

    def test_commands_do_not_touch_chat_history(self):
        for n, command in enumerate(("/start", "/status", "/last", "/help", "/unknown"), 1):
            self.bot.handle(update(n, command))
        self.dot.send.assert_not_called()
        self.dot.after.assert_not_called()

    def test_redelivery_across_restart(self):
        self.bot.handle(update())
        self.bot.follow_up()
        restarted = Telegram(self.dot, "dummy", self.path)
        restarted.call = Mock()
        restarted.handle(update())
        restarted.call.assert_not_called()
        self.dot.send.assert_called_once()
        out = [c for c in self.bot.call.call_args_list if c.args[0] == "sendMessage"]
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].kwargs["text"], "answer")
        self.assertEqual(out[0].kwargs["chat_id"], 42)
        self.assertEqual(out[0].kwargs["reply_parameters"]["message_id"], 100)

    def test_voice_transcribed_only_for_owner(self):
        u = update(text="")
        u["message"]["voice"] = {"file_id": "audio"}
        from dot_bridge.media import File

        voice = File("v.ogg", "audio/ogg", b"OggS")
        with (
            patch("dot_bridge.media.incoming", return_value=voice) as incoming,
            patch("dot_bridge.speech.recognize", return_value="recognized") as speech,
            patch("dot_bridge.media.upload", return_value="file-voice") as upload,
        ):
            self.bot.handle(u)
            self.assertEqual(self.dot.send.call_args.args[0], "recognized")
            self.assertEqual(self.dot.send.call_args.kwargs["files"], ["file-voice"])
            u["update_id"] += 1
            u["message"]["from"]["id"] = 99
            self.bot.handle(u)
            incoming.assert_called_once()
            speech.assert_called_once_with(self.dot, voice.data)
            upload.assert_called_once_with(self.dot, voice)

    def test_posted_but_telegram_was_unreachable(self):
        def fail_send(method, **kw):
            if method == "sendMessage":
                raise RemoteError("Telegram")

        self.bot.call = fail_send
        self.bot.handle(update())
        with self.assertRaises(RemoteError):
            self.bot.follow_up()
        restarted = Telegram(self.dot, "dummy", self.path)
        restarted.call = Mock()
        restarted.handle(update())
        restarted.follow_up()
        self.dot.send.assert_called_once()
        self.assertTrue(
            any(c.kwargs.get("text") == "answer" for c in restarted.call.call_args_list)
        )

    def test_ambiguous_send_cannot_repeat_on_restart(self):
        write_private(self.bot.file, {"offset": 100, "update": 100, "posting": True})
        self.dot.api = Mock(return_value={"items": []})
        restarted = Telegram(self.dot, "dummy", self.path)
        restarted.call = Mock()
        restarted.handle(update())
        self.dot.send.assert_not_called()
        self.assertTrue(
            any(
                "Delivery is uncertain" in c.kwargs.get("text", "")
                for c in restarted.call.call_args_list
            )
        )

    def test_recover_after_post_before_checkpoint(self):
        write_private(self.bot.file, {"offset": 100, "update": 100, "posting": True})
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, "telegram:123:100"))
        self.dot.api = Mock(return_value={"items": [msg(2, "owner", request_id=key)]})
        restarted = Telegram(self.dot, "dummy", self.path)
        restarted.call = Mock()
        restarted.handle(update())
        restarted.follow_up()
        self.dot.send.assert_not_called()
        self.assertTrue(
            any(c.kwargs.get("text") == "answer" for c in restarted.call.call_args_list)
        )
        self.assertEqual(restarted.state["prompt"]["key"], key)

    def test_markup(self):
        text = (
            "## Report\n**Summary** [site](https://example.org/?a=1&b=2) `x<3`\n```py\n1 < 2\n```"
        )
        self.assertEqual(
            telegram_html(text),
            '<b>Report</b>\n<b>Summary</b> <a href="https://example.org/?a=1&amp;b=2">site</a> <code>x&lt;3</code>\n<pre>1 &lt; 2</pre>',
        )
        self.assertNotIn("<a", telegram_html("<a>unsafe</a> [x](tg://special)"))

    def test_plain_fallback_only_on_definitive_rejection(self):
        self.bot.call.side_effect = [RemoteError("Telegram", 400), True]
        self.bot.send("**ok**", 1)
        self.assertEqual(self.bot.call.call_args_list[0].kwargs["text"], "<b>ok</b>")
        self.assertEqual(self.bot.call.call_args_list[1].kwargs["text"], "**ok**")
        self.bot.call.reset_mock()
        self.bot.call.side_effect = RemoteError("Telegram", 503)
        with self.assertRaises(RemoteError):
            self.bot.send("**ok**", 1)
        self.bot.call.assert_called_once()

    def test_long_answer_restart_skips_delivered_part(self):
        self.dot.after = Mock(return_value=[msg(3, text="x" * 4000 + "finished")])

        def fail_second(method, **kw):
            if method == "sendMessage" and kw["text"] == "finished":
                raise RemoteError("Telegram")

        self.bot.call = fail_second
        with patch("dot_bridge.telegram_bot.time.sleep", lambda _: None):
            self.bot.handle(update())
            with self.assertRaises(RemoteError):
                self.bot.follow_up()
            restarted = Telegram(self.dot, "dummy", self.path)
            restarted.call = Mock()
            restarted.handle(update())
            restarted.follow_up()
        delivered = [
            c.kwargs["text"] for c in restarted.call.call_args_list if c.args[0] == "sendMessage"
        ]
        self.assertEqual(delivered, ["finished"])
        self.dot.send.assert_called_once()

    def test_long_unicode(self):
        text = "📎" * 3021 + "\n" + "abc " * 3000 + "end"
        parts = list(chunks(text))
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(len(p.encode("utf-16-le")) <= 8000 for p in parts))

    def test_late_delivery_after_restart(self):
        for delay in (1, 60, 3600):
            with (
                self.subTest(delay=delay),
                patch("dot_bridge.telegram_bot.time.time", return_value=1000) as now,
            ):
                isolated = self.path / str(delay)
                self.bot = Telegram(self.dot, "dummy", isolated)
                self.bot.call = Mock(return_value=True)
                uid = 100 + delay
                self.dot.after.return_value = [msg(3, text="Working")]
                self.bot.handle(update(uid))
                self.bot.follow_up()
                self.assertLess(self.bot.poll_timeout(), 10)
                now.return_value += delay
                restarted = Telegram(self.dot, "dummy", isolated)
                restarted.call = Mock()
                self.dot.after.return_value = [
                    msg(4, text="Login required"),
                    msg(3, text="Working"),
                ]
                restarted.follow_up()
                restarted.follow_up()
                restored = Telegram(self.dot, "dummy", isolated)
                restored.call = Mock()
                restored.follow_up()
                restored.call.assert_not_called()
                restarted.call.assert_called_once()
                delivered = restarted.call.call_args.kwargs
                self.assertEqual(delivered["chat_id"], 42)
                self.assertEqual(delivered["reply_parameters"]["message_id"], uid)
                self.assertEqual(delivered["text"], "Login required")
                saved = self.bot.file.read_text() + self.bot.sync_file.read_text()
                self.assertNotIn("Login required", saved)
                self.assertNotIn("Working", saved)

    def test_opt_out_stops_after_other_user_turn(self):
        self.bot.state["external"] = False
        self.bot.handle(update())
        self.bot.follow_up()
        self.bot.call.reset_mock()
        self.dot.after.return_value = [
            msg(3, text="answer"),
            msg(4, "owner"),
            msg(5, text="another topic"),
        ]
        self.bot.follow_up()
        self.assertFalse(self.bot.state["interactive"])
        self.bot.call.assert_not_called()

    def test_late_reply_rechecks_destination_and_survives_other_updates(self):
        self.bot.handle(update())
        stranger = update(101)
        stranger["message"]["from"]["id"] = 9
        self.bot.handle(stranger)
        self.bot.handle(update(102, "/status"))
        self.bot.call.reset_mock()
        self.dot.after.return_value = [msg(4, text="Done")]
        self.dot.verify.side_effect = BridgeError("Different chat")
        with self.assertRaises(BridgeError):
            self.bot.follow_up()
        self.bot.call.assert_not_called()
        self.dot.verify.side_effect = None
        self.bot.follow_up()
        self.bot.call.assert_called_once()
        self.assertEqual(self.bot.call.call_args.kwargs["reply_parameters"]["message_id"], 100)
        self.dot.send.assert_called_once()

    def test_root_must_match_before_status_request(self):
        dot = Dot(CFG)
        dot.work_state = Mock(return_value="unknown")
        for identifier in ("other", "root"):
            dot.api = Mock(
                side_effect=[
                    {
                        "profile": PRIMARY["profile"] | {"active_root_thread_id": "root"},
                        "selection": PRIMARY["selection"] | {"thread_id": identifier},
                    },
                    ROOM,
                ]
            )
            dot.status()
            dot.work_state.assert_called_with(identifier if identifier == "root" else None)

    def test_scheduled_messages_respect_sync_setting(self):
        self.bot.state["external"] = True
        self.bot.handle(update())
        self.bot.call.reset_mock()
        self.dot.after.return_value = [msg(5, message_metadata={"turn_trigger": "scheduled"})]
        self.bot.follow_up()
        self.bot.call.assert_called_once()
        self.assertNotIn("reply_parameters", self.bot.call.call_args.kwargs)
        self.bot.state["external"] = False
        self.bot.call.reset_mock()
        self.dot.after.return_value = [msg(6, message_metadata={"turn_trigger": "scheduled"})]
        self.bot.follow_up()
        self.bot.call.assert_not_called()

    def test_follow_up_does_not_resend_after_last(self):
        self.bot.handle(update())
        self.dot.after.return_value = [msg(3, text="first"), msg(4, text="second")]
        self.bot.handle(update(101, "/last"))
        self.bot.call.reset_mock()
        self.bot.follow_up()
        self.bot.call.assert_not_called()

    def test_follow_up_partial_delivery(self):
        self.bot.handle(update())
        self.bot.follow_up()
        self.dot.after.return_value = [msg(3), msg(4, text="x" * 4000 + "tail")]
        self.bot.call.side_effect = [True, RemoteError("Telegram")]
        with patch("dot_bridge.telegram_bot.time.sleep", lambda _: None):
            with self.assertRaises(RemoteError):
                self.bot.follow_up()
            restored = Telegram(self.dot, "dummy", self.path)
            restored.call = Mock()
            restored.follow_up()
        restored.call.assert_called_once()
        self.assertEqual(restored.call.call_args.kwargs["text"], "tail")
