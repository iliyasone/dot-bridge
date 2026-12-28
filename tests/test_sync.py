import copy
import json
from unittest.mock import Mock, patch

from test_bridge import Base, msg, update

from dot_bridge import choices, media, speech
from dot_bridge import telegram_ui as ui
from dot_bridge.dot import BridgeError, RemoteError
from dot_bridge.telegram_bot import Telegram, album_batch


def picker(options=None):
    return msg(
        3,
        text="Which season?",
        message_metadata={"option_picker": {"options": options or ["Spring", "Summer", "Winter"]}},
    )


def form(prop=None, *, meta=None):
    schema = {"type": "object", "properties": {}, "required": []}
    if prop:
        schema.update(properties={"choice": prop}, required=["choice"])
    e = {
        "thread_id": "thread",
        "request_id": "request",
        "turn_id": "turn",
        "status": "pending",
        "params": {
            "threadId": "thread",
            "turnId": "turn",
            "mode": "form",
            "serverName": "local",
            "message": "Which option?",
            "requestedSchema": schema,
            "_meta": meta or {},
        },
    }
    row = msg(3, text="")
    row["content"]["elicitation"] = e
    return row, {
        "elicitation": copy.deepcopy(e),
        "request_fingerprint": "fingerprint",
        "can_respond": True,
        "runtime_status": "pending",
    }


def file_row(n=3, text=""):
    row = msg(n, text=text)
    row["content"]["attachments"] = [
        {"type": "file", "file_id": "file-abc", "file": {"id": "file-abc"}}
    ]
    return row


def vote(uid=101, ids=None, user=42):
    return {
        "update_id": uid,
        "poll_answer": {
            "user": {"id": user, "is_bot": False},
            "option_ids": ids if ids is not None else [1],
            "poll_id": "private",
        },
    }


class MediaTest(Base):
    def test_send_attachment_and_reply_with_no_text(self):
        self.dot.api = Mock(return_value=msg(2, "owner", request_id="key"))
        self.dot.send("", "key", files=["file-abc", "file-def"], reply_to="12")
        data = self.dot.api.call_args.args[1]
        self.assertEqual(
            data["content"],
            {
                "text": "",
                "attachments": [
                    {"type": "file", "file_id": "file-abc"},
                    {"type": "file", "file_id": "file-def"},
                ],
            },
        )
        self.assertEqual(data["reply_to"], {"message_id": "12"})
        for bad in [["../f"], ["id"] * 11, ["id?"]]:
            with self.assertRaises(BridgeError):
                self.dot.send("no", "key", files=bad)
        self.dot.api.assert_called_once()

    def test_native_picker_payload(self):
        self.dot.api = Mock(return_value=msg(2, "owner", request_id="key"))
        self.dot.send("Spring", "key", reply_to="3", selection=0)
        data = self.dot.api.call_args.args[1]
        self.assertEqual(data["message_metadata"]["option_picker"]["selection"], 0)
        self.assertEqual(data["reply_to"], {"message_id": "3"})
        self.assertEqual(choices.picker_of(picker())["options"][0], "Spring")
        with self.assertRaises(BridgeError):
            self.dot.send("Spring", "key", selection=0)
        with self.assertRaises(BridgeError):
            self.dot.send("Spring", "key", selection=-1, reply_to="3")

    def test_storage_credentials(self):
        self.dot.headers = Mock(return_value={"Authorization": "SENSITIVE"})
        with patch("dot_bridge.media.request", return_value=b"data") as request:
            media.load_url(self.dot, "https://files.oaiusercontent.com/path?sig=secret")
            self.assertIsNone(request.call_args.kwargs["headers"])
            self.dot.headers.assert_not_called()
            media.load_url(self.dot, "/backend-api/estuary/content?id=1")
            self.assertEqual(request.call_args.kwargs["headers"], self.dot.headers())
            for bad in (
                "http://chatgpt.com/estuary/content",
                "https://untrusted.invalid/",
                "https://chatgpt.com/api/me",
                # A trusted hostname in the userinfo component does not identify the server.
                *(
                    f"https://{host}@untrusted.invalid/file"
                    for host in ("chatgpt.com", "files.oaiusercontent.com")
                ),
                "https://chatgpt.com.untrusted.invalid/estuary/content",
                "//untrusted.invalid/x",
                "https://192.0.2.1/x",
                "https://files.oaiusercontent.com:8080/a",
                "/backend-api/estuary/content/../../session",
            ):
                with self.assertRaises(BridgeError, msg=bad):
                    media.load_url(self.dot, bad)
            self.assertEqual(request.call_count, 2)

    def test_upload_and_download_metadata(self):
        self.dot.headers = Mock(return_value={"Authorization": "fixed"})
        with patch("dot_bridge.media.request", return_value={"id": "file-1"}) as request:
            f = media.File('..\\Report"\nBad.png', "image/png", b"hello321")
            self.assertEqual(media.upload(self.dot, f), "file-1")
            self.assertEqual(
                request.call_args.args, ("chatgpt.com", "/backend-api/messaging/rooms/room/files")
            )
            body = request.call_args.kwargs["body"]
            self.assertIn(f.data, body)
            self.assertNotIn(b'"\nBad', body)
            self.assertNotIn(b"..", body)
        self.dot.api = Mock(
            return_value={"id": "file-2", "download_url": "https://files.oaiusercontent.com/f"}
        )
        with self.assertRaises(BridgeError):
            media.download(self.dot, "file-1")
        self.dot.api.return_value = {}
        with self.assertRaises(RemoteError) as caught:
            media.download(self.dot, "file-1")
        self.assertEqual(caught.exception.status, 202)
        for mime, data in [("text/foo\r\nbad", b"anything"), ("image/png", b"")]:
            with self.assertRaises(BridgeError):
                media.File("file", mime, data)

    def test_telegram_media_routing(self):
        for kind, mime, data in [
            ("Voice", "application/octet-stream", b"OggS"),
            ("Photo", "image/png", b"png"),
            ("Video", "video/mp4", b"v"),
            ("Audio", "audio/mpeg", b"audio"),
            ("Animation", "image/gif", b"gif"),
            ("Document", "application/pdf", b"pdf"),
        ]:
            with patch("dot_bridge.media.tg_file") as f:
                media.send_file(Mock(), media.File("x", mime, data), {"chat_id": 42})
                self.assertEqual(f.call_args.args[1], "send" + kind)
                self.assertEqual(f.call_args.args[3], kind.lower())
        photo = media.File("photo.png", "image/png", b"png")
        with patch(
            "dot_bridge.media.tg_file", side_effect=[RemoteError("Telegram", 400), True]
        ) as f:
            media.send_file(Mock(), photo, {})
            self.assertEqual(f.call_args.args[1], "sendDocument")
        with (
            patch("dot_bridge.media.tg_file", side_effect=RemoteError("Telegram", 502)) as f,
            self.assertRaises(RemoteError),
        ):
            media.send_file(Mock(), photo, {})
        self.assertEqual(f.call_count, 1)

    def test_telegram_download_safety(self):
        bot = Mock(token="secret")
        item = {"voice": {"file_id": "abc"}}
        with patch("dot_bridge.media.request", return_value=b"OggS123") as read:
            for path in (
                "../voice/file.ogg",
                "voice/../file.ogg",
                "untrusted.invalid/test",
                "voice/AAA?token=abc",
                "voice//data",
            ):
                bot.call.return_value = {"file_path": path}
                with self.assertRaises(BridgeError):
                    media.incoming(bot, item)
            with self.assertRaises(BridgeError):
                media.incoming(bot, {"voice": {"file_size": 100 << 20}})
            with self.assertRaises(BridgeError):
                media.incoming(bot, {"document": {"file_size": 21 << 20}})
            read.assert_not_called()
            bot.call.return_value = {"file_path": "voice/file_23.oga"}
            self.assertEqual(media.incoming(bot, item).mime, "audio/ogg")
            read.assert_called_once()
            bot.call.return_value = {"file_path": "photos/file_1.jpg"}
            media.incoming(
                bot,
                {
                    "photo": [
                        {"width": 2, "height": 2, "file_id": "big"},
                        {"width": 1, "height": 1, "file_id": "small"},
                    ]
                },
            )
            bot.call.assert_called_with("getFile", file_id="big")

    def test_voice_recognition_uses_selected_transcriber(self):
        self.dot.transcribe = Mock(return_value="hello")
        with patch.dict("os.environ", {"DOT_BRIDGE_TRANSCRIBER": ""}):
            self.assertEqual(speech.recognize(self.dot, b"OggS"), "hello")
        self.dot.transcribe.reset_mock()
        with (
            patch.dict("os.environ", {"DOT_BRIDGE_TRANSCRIBER": __file__}),
            patch("dot_bridge.speech.pipe", return_value=b"local") as transcriber,
        ):
            self.assertEqual(speech.recognize(self.dot, b"OggS"), "local")
            transcriber.side_effect = OSError()
            self.assertEqual(speech.recognize(self.dot, b"OggS"), "")
        self.dot.transcribe.assert_not_called()

    def test_voice_uses_binary_pipes_without_urls_or_code_in_arguments(self):
        with (
            patch.dict("os.environ", {"DOT_BRIDGE_VOICE": "model.onnx"}),
            patch("dot_bridge.speech.available", return_value=True),
            patch("dot_bridge.speech.pipe", side_effect=[b"wav", b"OggSabc"]) as pipe,
        ):
            self.assertEqual(
                speech.say(
                    "Hello [site](https://example.org) \x60\x60\x60py\n1+1\x60\x60\x60"
                ).mime,
                "audio/ogg",
            )
            argv, data, _ = pipe.call_args_list[0].args
            self.assertNotIn("Hello", " ".join(argv))
            self.assertEqual(data, b"Hello site")


class LiveLike(Base):
    def setUp(self):
        super().setUp()
        self.dot.verify = Mock(return_value="thread")
        self.dot.after = Mock(return_value=[])
        self.dot.send = Mock(return_value=msg(5, "owner"))
        self.bot = Telegram(self.dot, "dummy", self.path)
        self.bot.call = Mock(return_value={"message_id": 14, "poll": {"id": "private"}})
        self.bot.state.update(cursor="2", external=True)

    def present(self, row):
        self.dot.message = Mock(return_value=row)
        self.dot.after.return_value = [row]
        self.bot.follow_up()
        self.dot.after.return_value = []
        return next(iter(self.bot.state.get("votes", {})), None)

    def callback(self, nonce, action, uid=101):
        return {
            "update_id": uid,
            "callback_query": {
                "id": "cb",
                "data": f"q:{nonce}:{action}",
                "from": {"id": 42},
                "message": {"chat": {"type": "private", "id": 42}, "message_id": 14},
            },
        }


class VotingTest(LiveLike):
    def test_native_single_and_restart(self):
        self.present(picker())
        self.bot.call.assert_called_once()
        self.assertEqual(self.bot.call.call_args.args[0], "sendPoll")
        data = self.bot.call.call_args.kwargs
        self.assertFalse(data["is_anonymous"])
        self.assertFalse(data["allows_multiple_answers"])
        self.assertTrue(data["protect_content"])
        self.dot.api = Mock(return_value={"items": []})
        restarted = Telegram(self.dot, "dummy", self.path)
        restarted.call = Mock()
        restarted.handle(vote())
        self.dot.send.assert_called_once()
        self.assertEqual(self.dot.send.call_args.args[0], "Summer")
        self.assertEqual(self.dot.send.call_args.kwargs, {"selection": 1, "reply_to": "3"})
        restarted.handle(vote(102))
        self.dot.send.assert_called_once()
        self.assertNotIn("Summer", self.bot.sync_file.read_text())

    def test_non_owner_or_fake_vote_never_reaches_dot(self):
        self.present(picker())
        self.dot.verify.reset_mock()
        inputs = [vote(user=999), vote(ids=[]), vote(), vote()]
        inputs[2]["poll_answer"]["voter_chat"] = {"id": 42}
        inputs[3]["poll_answer"]["poll_id"] = "another"
        for i, event in enumerate(inputs, 120):
            event["update_id"] = i
            self.bot.handle(event)
        self.dot.verify.assert_not_called()
        self.dot.send.assert_not_called()

    def test_changed_closed_or_invalid_vote(self):
        for n, (row, ids) in enumerate(
            [
                (picker(["one", "two"]), [1]),
                (picker(), [99]),
                (picker(), [1, 2]),
                (picker(), [False]),
                (picker(), [-1]),
            ]
        ):
            self.bot.state.pop("votes", None)
            self.bot.state.pop("delivered", None)
            self.bot.state["cursor"] = "2"
            self.present(picker())
            self.dot.message.return_value = row
            self.bot.handle(vote(100 + n, ids))
        self.dot.send.assert_not_called()

    def test_answered_on_other_device(self):
        p = picker()
        self.present(p)
        self.dot.api = Mock(
            return_value={
                "items": [
                    msg(
                        5,
                        "owner",
                        "Spring",
                        reply_to={"message_id": "3"},
                        message_metadata={"option_picker": {"selection": 0}},
                    )
                ]
            }
        )
        self.bot.handle(vote())
        self.dot.send.assert_not_called()
        self.assertIn("closed", self.bot.call.call_args.kwargs["text"])

    def test_multiselect_plain_text_is_one_threaded_reply(self):
        row = msg(3, text="Pick several colors:\n1. Red\n2. Blue\n3. White")
        self.present(row)
        self.assertTrue(self.bot.call.call_args.kwargs["allows_multiple_answers"])
        self.bot.handle(vote(ids=[0, 2]))
        self.dot.send.assert_called_once()
        self.assertEqual(self.dot.send.call_args.args[0], "Red\nWhite")
        self.assertEqual(self.dot.send.call_args.kwargs["reply_to"], "3")
        self.assertIsNone(self.dot.send.call_args.kwargs["selection"])
        self.assertIsNone(choices.plain_question("Done:\n1. First\n2. Second"))
        self.assertIsNone(
            choices.plain_question("Which steps are complete:\n1. First\n2. Second\nAll done.")
        )

    def test_choice_values_and_inspection(self):
        row, inspect = form(
            {
                "type": "array",
                "items": {
                    "anyOf": [
                        {"const": "A", "title": "Alpha"},
                        {"const": "B", "title": "Beta"},
                        {"const": "Z", "title": "Gamma"},
                    ]
                },
            }
        )
        self.dot.api = Mock(side_effect=[inspect, inspect, {"status": "applied"}])
        self.present(row)
        self.assertTrue(self.bot.call.call_args.kwargs["allows_multiple_answers"])
        self.bot.handle(vote(ids=[0, 2]))
        self.assertEqual(self.dot.api.call_count, 3)
        self.assertTrue(self.dot.api.call_args.args[0].endswith("/3/elicitation/response"))
        self.assertEqual(
            self.dot.api.call_args.args[1],
            {
                "request_fingerprint": "fingerprint",
                "result": {"action": "accept", "content": {"choice": ["A", "Z"]}, "_meta": None},
            },
        )
        self.assertNotIn("fingerprint", self.bot.sync_file.read_text())
        self.dot.send.assert_not_called()

    def test_changed_fingerprint_and_refused_inspection(self):
        row, inspect = form({"type": "string", "enum": ["a", "b"]})
        self.dot.api = Mock(side_effect=[inspect, inspect | {"request_fingerprint": "updated"}])
        self.present(row)
        self.bot.handle(vote())
        self.assertTrue(all(len(call.args) == 1 for call in self.dot.api.call_args_list))
        for changes in (
            {"can_respond": False},
            {"runtime_status": "accepted"},
            {"request_fingerprint": ""},
            {"elicitation": inspect["elicitation"] | {"request_id": "other"}},
        ):
            self.dot.api = Mock(return_value=inspect | changes)
            self.assertIsNone(choices.question(self.dot, row))

    def test_decline_not_automatic_and_callback_bound_to_message(self):
        row, inspect = form(
            {"type": "boolean"}, meta={"openai/confirmation": {"version": 1, "field": "choice"}}
        )
        self.dot.api = Mock(side_effect=[inspect, inspect, {"status": "applied"}])
        nonce = self.present(row)
        self.dot.api.assert_called_once()
        self.assertIn("reply_markup", self.bot.call.call_args.kwargs)
        for i, mutation in enumerate(
            [
                {"from": {"id": 9}},
                {"inline_message_id": "other"},
                {"message": {"chat": {"type": "private", "id": 42}, "message_id": 999}},
                {"message": {"chat": {"type": "group", "id": 42}, "message_id": 14}},
            ]
        ):
            e = self.callback(nonce, 0, uid=101 + i)
            e["callback_query"].update(mutation)
            self.bot.handle(e)
        self.dot.api.assert_called_once()
        self.bot.handle(self.callback(nonce, 1, uid=110))
        self.assertEqual(
            self.dot.api.call_args.args[1]["result"],
            {"action": "decline", "content": None, "_meta": None},
        )
        self.bot.handle(self.callback(nonce, 0, uid=111))
        self.assertEqual(self.dot.api.call_count, 3)

    def test_inline_many_and_toggle_idempotence(self):
        row, inspect = form(
            {"type": "array", "items": {"enum": ["a", "b", "c"]}, "minItems": 2, "maxItems": 2}
        )
        self.dot.api = Mock(
            side_effect=lambda path, *body: {"status": "applied"} if body else inspect
        )
        nonce = self.present(row)
        self.assertEqual(self.bot.call.call_args.args[0], "sendMessage")
        e = self.callback(nonce, 1)
        ui.answer_vote(self.bot, e)
        ui.answer_vote(self.bot, e)
        self.assertEqual(self.bot.state["votes"][nonce]["chosen"], [1])
        self.bot.handle(self.callback(nonce, "done", 102))
        self.assertFalse(any(len(c.args) > 1 for c in self.dot.api.call_args_list))
        self.bot.handle(self.callback(nonce, 2, 103))
        self.bot.handle(self.callback(nonce, "done", 104))
        self.assertEqual(
            self.dot.api.call_args.args[1]["result"]["content"], {"choice": ["b", "c"]}
        )

    def test_no_replay_after_unknown_decision(self):
        row, inspect = form()
        self.dot.api = Mock(side_effect=[inspect, inspect, RemoteError("ChatGPT")])
        nonce = self.present(row)
        self.bot.handle(self.callback(nonce, 0))
        self.assertTrue(self.bot.state["votes"][nonce]["reserved"])
        restored = Telegram(self.dot, "dummy", self.path)
        restored.call = Mock()
        restored.handle(self.callback(nonce, 0, 102))
        self.assertEqual(self.dot.api.call_count, 3)

    def test_unknown_and_sensitive_form_handoff_only(self):
        self.dot.api = Mock()
        for prop in (
            {"type": "string"},
            {"type": "object"},
            {"type": "array"},
            {"type": "string", "enum": ["a", "a"]},
        ):
            row, _ = form(prop)
            self.assertIsNone(choices.question(self.dot, row))
        for key, val in [
            ("serverName", "browser-use"),
            ("mode", "url"),
            ("threadId", "other"),
            ("_meta", {"unhandled": True}),
        ]:
            row, _ = form()
            row["content"]["elicitation"]["params"][key] = val
            self.assertIsNone(choices.question(self.dot, row))
        self.dot.api.assert_not_called()
        self.present(row)
        self.assertIn("chatgpt.com", self.bot.call.call_args.kwargs["text"])
        self.dot.send.assert_not_called()


class FlowTest(LiveLike):
    def test_baseline_excludes_history_and_keeps_later_client_messages(self):
        self.bot.state.pop("cursor")
        self.dot.api = Mock(return_value={"items": [msg(1, text="old message")]})
        self.bot.baseline()
        self.bot.baseline()
        self.dot.api.assert_called_once()
        self.dot.after.return_value = [msg(3, text="answer"), msg(2, "owner", "client message")]
        self.bot.follow_up()
        self.dot.after.assert_called_once_with("1")
        self.assertEqual(
            [c.kwargs["text"] for c in self.bot.call.call_args_list],
            ["You in ChatGPT\nclient message", "answer"],
        )
        restored = Telegram(self.dot, "dummy", self.path)
        restored.call = Mock()
        restored.follow_up()
        restored.call.assert_not_called()
        self.assertEqual(restored.state["cursor"], "3")
        self.assertNotIn("client message", self.bot.sync_file.read_text())

    def test_crossing_prompts_have_no_echo(self):
        self.dot.send = Mock(side_effect=[msg(3, "owner"), msg(4, "owner")])
        self.bot.handle(update(30, "first"))
        self.bot.handle(update(31, "second"))
        self.bot.call.reset_mock()
        self.dot.after.return_value = [
            msg(3, "owner"),
            msg(4, "owner"),
            msg(5, text="second"),
            msg(6, text="first", reply_to={"message_id": "3"}),
        ]
        self.bot.follow_up()
        self.assertEqual(
            [c.kwargs["reply_parameters"]["message_id"] for c in self.bot.call.call_args_list],
            [31, 30],
        )
        self.assertEqual(self.dot.send.call_count, 2)

    def test_rejected_destination_keeps_cursor(self):
        self.dot.after.return_value = [msg(3)]
        self.dot.verify.side_effect = BridgeError("not verified")
        with self.assertRaises(BridgeError):
            self.bot.follow_up()
        self.bot.call.assert_not_called()
        self.assertEqual(self.bot.state["cursor"], "2")

    def test_skip_deleted_and_outsiders(self):
        self.dot.after.return_value = [msg(3, who="stranger"), msg(4, deleted_at="2000"), msg(5)]
        self.bot.follow_up()
        self.bot.call.assert_called_once()
        self.assertEqual(self.bot.state["cursor"], "5")

    def test_sender_telegram_poll(self):
        u = update(text="")
        u["message"]["poll"] = {
            "question": "Which route?",
            "allows_multiple_answers": True,
            "options": [{"text": "North"}, {"text": "West"}],
        }
        self.bot.handle(u)
        self.assertIn("multiple", self.dot.send.call_args.args[0])
        self.assertIn("2. West", self.dot.send.call_args.args[0])

    def test_voice_kept_when_transcription_fails(self):
        u = update(text="")
        u["message"]["voice"] = {"file_id": "abc"}
        with (
            patch(
                "dot_bridge.media.incoming",
                return_value=media.File("voice.ogg", "audio/ogg", b"OggS1"),
            ),
            patch("dot_bridge.speech.recognize", return_value=""),
            patch("dot_bridge.media.upload", return_value="file-audio"),
        ):
            self.bot.handle(u)
        self.assertEqual(self.dot.send.call_args.kwargs["files"], ["file-audio"])
        self.assertTrue(self.bot.state["voice_input"])
        self.assertIn("sent to Dot", self.bot.call.call_args.kwargs["text"])
        corrected = update(105, "Correction")
        corrected["message"]["reply_to_message"] = {"message_id": 14}
        self.bot.handle(corrected)
        self.assertEqual(self.dot.send.call_args.kwargs["reply_to"], "5")

    def test_album_and_send_without_caption(self):
        album = [update(200, ""), update(201, "")]
        for u in album:
            u["message"].update(media_group_id="same", photo=[{"file_id": "x"}])
        rest = update(202, "Next")
        self.assertEqual([len(g) for g in album_batch([*album, rest], 42)], [2, 1])
        with (
            patch(
                "dot_bridge.media.incoming", return_value=media.File("a.jpg", "image/jpeg", b"x")
            ),
            patch("dot_bridge.media.upload", side_effect=["file-a", "file-b"]),
        ):
            self.bot.handle(album[0], album[1:])
        self.dot.send.assert_called_once()
        self.assertEqual(self.dot.send.call_args.args[0], "")
        self.assertEqual(self.dot.send.call_args.kwargs["files"], ["file-a", "file-b"])
        self.assertEqual(self.bot.progress["offset"], 202)
        self.assertEqual(self.bot.state["links"]["201"]["mid"], "5")

    def test_photo_caption_and_download_as_document(self):
        file = media.File("a.png", "image/png", b"raw")
        row = file_row(text="Image")
        with (
            patch("dot_bridge.media.download_attachment", return_value=file),
            patch("dot_bridge.media.send_file", return_value={"message_id": 15}) as send,
        ):
            self.present(row)
            self.assertEqual(send.call_args.args[2]["caption"], "Image")
            u = update(200, "/file")
            u["message"]["reply_to_message"] = {"message_id": 15}
            self.bot.handle(u)
            self.assertTrue(send.call_args.kwargs["as_document"])
            self.assertEqual(send.call_args.args[1], file)

    def test_media_failure_does_not_repeat_previous_parts(self):
        row = file_row(text="two files")
        row["content"]["attachments"].append({"type": "file", "file_id": "file-b"})
        self.dot.after.return_value = [row]
        f = media.File("file", "text/plain", b"ok")
        with (
            patch(
                "dot_bridge.media.download_attachment",
                side_effect=[f, RemoteError("ChatGPT", 202), f],
            ) as download,
            patch("dot_bridge.media.send_file") as send,
        ):
            with self.assertRaises(RemoteError):
                self.bot.follow_up()
            restored = Telegram(self.dot, "dummy", self.path)
            restored.call = Mock()
            restored.follow_up()
            self.assertEqual(send.call_count, 2)
            self.assertEqual(download.call_args_list[2].args[1]["file_id"], "file-b")
            self.bot.call.assert_called_once()
            restored.call.assert_not_called()
            self.assertEqual(restored.state["cursor"], "3")

    @patch("dot_bridge.speech.available", return_value=True)
    def test_voice_final_only_or_original(self, _):
        self.bot.state.update(voice_input=True, interactive=True)
        self.dot.after.return_value = [msg(3, text="checking"), msg(4, text="done")]
        self.bot.follow_up()
        self.dot.message = Mock(return_value=msg(4, text="done"))
        self.bot.state["reading"]["after"] = 0
        self.dot.work_state = Mock(return_value="active")
        with patch("dot_bridge.speech.say") as say, patch("dot_bridge.media.send_file") as send:
            self.bot.auto_voice()
            say.assert_not_called()
            self.dot.work_state.return_value = "idle"
            self.bot.state["reading"]["after"] = 0
            self.bot.auto_voice()
            self.bot.auto_voice()
            say.assert_called_once_with("done")
            send.assert_called_once()
        self.dot.after.return_value = [file_row(5, "Audio")]
        with (
            patch(
                "dot_bridge.media.download_attachment",
                return_value=media.File("a.ogg", "audio/ogg", b"OggS"),
            ),
            patch("dot_bridge.media.send_file"),
        ):
            self.bot.follow_up()
        self.assertNotIn("reading", self.bot.state)

    def test_profile_picture_changes_only_for_owner_request(self):
        with (
            patch("dot_bridge.media.sync_avatar") as avatar,
            patch("dot_bridge.media.set_avatar") as custom,
            patch(
                "dot_bridge.media.incoming", return_value=media.File("a.jpg", "image/jpeg", b"x")
            ),
        ):
            u = update(130, "/avatar")
            u["message"]["from"] = {"id": 7}
            self.bot.handle(u)
            avatar.assert_not_called()
            self.bot.handle(update(131, "Can you describe this image?"))
            avatar.assert_not_called()
            self.bot.handle(update(132, "/avatar"))
            avatar.assert_called_once()
            p = update(133, "/avatar")
            p["message"]["reply_to_message"] = update(112, "")["message"] | {
                "photo": [{"file_id": "x"}]
            }
            self.bot.handle(p)
            custom.assert_called_once()
            self.dot.send.assert_called_once()

    def test_media_file_not_in_state_or_credentials(self):
        f = media.File("my-secret-name", "application/pdf", b"classified")
        row = file_row()
        row["content"]["attachments"][0]["file"]["download_url"] = "https://secret.example/signed"
        with (
            patch("dot_bridge.media.download_attachment", return_value=f),
            patch("dot_bridge.media.send_file", return_value={"message_id": 50}),
        ):
            self.present(row)
        stored = self.bot.sync_file.read_text()
        for s in ("classified", "dummy", "my-secret-name", "signed", "download_url"):
            self.assertNotIn(s, stored)
        self.assertEqual(json.loads(stored)["links"]["50"]["mid"], "3")
        self.bot.state["binding"] = "old-account"
        self.bot.save()
        with self.assertRaises(BridgeError):
            Telegram(self.dot, "dummy", self.path)

    def test_reaction_to_mapped_message(self):
        self.dot.reaction = Mock()
        self.bot.link("3", 21)
        event = {
            "user": {"id": 42},
            "chat": {"id": 42, "type": "private"},
            "message_id": 21,
            "new_reaction": [{"type": "emoji", "emoji": "👍"}],
        }
        self.bot.reaction(event | {"user": {"id": 9}})
        self.bot.reaction(event | {"message_id": 15})
        self.dot.reaction.assert_not_called()
        self.bot.reaction(event)
        self.dot.reaction.assert_called_once_with("3", "👍")
        self.bot.reaction(event | {"new_reaction": []})
        self.dot.reaction.assert_called_with("3", None)

    def test_new_telegram_format_does_not_expose_raw_widget(self):
        row = msg(3, text="")
        row["content"]["attachments"] = [
            {"type": "widget", "body": "secret"},
            {"type": "call", "duration_ms": 65000},
            {"type": "thread", "thread_id": "xyz"},
            {"type": "link", "url": "https://example.com/"},
        ]
        self.present(row)
        text = self.bot.call.call_args.kwargs["text"]
        self.assertIn("1:05", text)
        self.assertIn("example.com", text)
        self.assertNotIn("secret", text)
        self.assertIn("Task", text)

    def test_edits_and_reactions_synchronize_only_authorized_targets(self):
        row = msg(3, text="original reply", updated_at="t1")
        self.present(row)
        self.bot.call.reset_mock()
        other = msg(4, text="other", updated_at="t2")
        self.dot.api = Mock(
            return_value={
                "items": [
                    other,
                    msg(3, text="revised reply", updated_at="t2", reactions={"bot": "👍"}),
                ]
            }
        )
        self.bot.refresh()
        self.assertEqual(
            [c.args[0] for c in self.bot.call.call_args_list],
            ["setMessageReaction", "editMessageText"],
        )
        self.assertEqual(self.bot.call.call_args.kwargs["message_id"], 14)
        self.assertEqual(self.bot.call.call_args.kwargs["text"], "revised reply")
        self.bot.next_refresh = 0
        self.bot.refresh()
        self.assertEqual(self.bot.call.call_count, 2)
        self.assertNotIn("revised reply", self.bot.sync_file.read_text())

    def test_owner_telegram_message_receives_dot_reaction(self):
        self.bot.handle(update(123, "question"))
        self.dot.after.return_value = [msg(5, "owner")]
        self.bot.follow_up()
        self.dot.api = Mock(return_value={"items": [msg(5, "owner", reactions={"bot": "👍"})]})
        self.bot.call.reset_mock()
        self.bot.refresh()
        self.bot.call.assert_called_once_with(
            "setMessageReaction",
            chat_id=42,
            message_id=123,
            reaction=[{"type": "emoji", "emoji": "👍"}],
        )

    def test_unknown_format_does_not_block_later_messages(self):
        row = msg(3)
        row["content"] = {"text": ["new-format"]}
        self.dot.after.return_value = [row, msg(4, text="continued")]
        with self.assertLogs(level="WARNING"):
            self.bot.follow_up()
        self.assertEqual(self.bot.state["cursor"], "4")
        self.assertEqual(self.bot.call.call_args.kwargs["text"], "continued")

    def test_poll_maps_both_question_and_vote_without_losing_parent(self):
        self.present(picker())
        self.dot.api = Mock(return_value={"items": []})
        self.bot.handle(vote())
        self.assertEqual(self.bot.parent("5"), 14)
        self.assertEqual(self.bot.parent("3"), 14)
        self.assertEqual(self.bot.ref({"reply_to_message": {"message_id": 14}})["mid"], "3")

    def test_explicit_latest_advances_delivery_cursor(self):
        self.bot.handle(update(130, "contents"))
        self.dot.after.return_value = [msg(6, text="one"), msg(7, text="two")]
        self.bot.handle(update(131, "/last"))
        self.bot.call.reset_mock()
        self.bot.follow_up()
        self.assertEqual(self.bot.state["cursor"], "7")
        self.bot.call.assert_not_called()
