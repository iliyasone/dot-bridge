# dot-bridge

Talk to your personal ChatGPT Dot from a private Telegram chat. Run one process on a computer you trust. It uses Telegram long polling, so you don't need a public server, an inbound port or a webhook.

This is an unofficial, self-hosted bridge. It uses the same private conversation you see in [ChatGPT](https://chatgpt.com/dots). Messages and attachments you send to the bot go to that conversation. The ChatGPT endpoints are internal and can change.

## Quick start

You need Python 3.11 or newer, a personal Dot you can already message, and a dedicated bot created with [BotFather](https://t.me/BotFather). Disable group use in BotFather. Don't share the bot token or reuse a bot that handles other traffic. Setup skips pending updates and refuses an existing webhook.

1. Sign in to Codex with the ChatGPT account that owns the Dot. This bridge reads an existing [file-backed login](https://learn.chatgpt.com/docs/auth) from `CODEX_HOME/auth.json` or, by default, `~/.codex/auth.json`. It needs a ChatGPT account ID and access token. An API key or a keyring-only login won't work. Follow your organization's credential storage policy.
2. From a fresh clone, install the package in a virtual environment.

   ```sh
   python -m venv .venv
   . .venv/bin/activate
   python -m pip install .
   ```

   On Windows, activate the environment with `.venv\Scripts\Activate.ps1` in PowerShell.

3. Run `dot-bridge init`. Paste the bot token at the hidden prompt. Open the single-use link in your Telegram account, press **Start**, then confirm the pairing in the terminal. The link expires after three minutes.
4. Run `dot-bridge check` to verify the two accounts without posting. Start the bridge with `dot-bridge run`. Leave it running in the foreground or use your preferred process supervisor. Send `/status` in Telegram to check the connection. Press Ctrl+C to stop the bridge.

By default, Telegram receives replies to requests sent through the bot. Turn on `/sync on` to also mirror **all new messages** in the personal Dot conversation, including your messages from other clients. The first run starts at the latest message. It does not import older history.

## Using the bot

| In Telegram | Behavior |
| --- | --- |
| Text and replies | Use **Reply** to refer to the associated Dot message. A follow-up can arrive after the first answer, even after a restart. |
| Photos, files and albums | Send a caption with the attachment if needed. Files are limited to 20 MiB each. Adjacent album items are grouped up to 10 files and 40 MiB. |
| Audio and video | Voice notes, audio files, videos, video notes, stickers and animations are sent as attachments. Unsupported previews fall back to documents or a link to ChatGPT. |
| Voice notes | Send up to 10 minutes and 16 MiB in Ogg format. Dot receives the recording and, if available, a transcript. Reply to the transcript to correct a mistake. The original request has already been sent. |
| Choices | A native Dot picker becomes a private, non-anonymous Telegram poll or a set of buttons. A vote is tied to the original question. Supported single-field forms can allow several selections. Closed and changed questions are checked before submission. |
| Text lists and polls | A clear English or Russian request to pick items from a short list can become a poll. Selected labels go back as one reply. A poll you send goes to Dot as a question and its options. |
| Reactions | Set or remove a standard emoji reaction on a linked message. The bridge checks recent Dot reactions, short text edits and open questions periodically. |

### Commands

| Command | Action |
| --- | --- |
| `/status` | Check whether Dot is reachable and busy. |
| `/last` | Repeat the latest reply with its attachments. |
| `/file` | Reply to an attachment to retrieve the original file from Dot as a document. |
| `/avatar` | Copy your Dot picture to the Telegram bot profile. Send the command as a caption or reply to a JPEG or PNG to use that image instead. The bot picture can be visible to other Telegram users. |
| `/sync` | Show the current mode. Use `/sync on` to include other clients and `/sync off` for Telegram replies only. Messages skipped while off are not backfilled. |
| `/voice` | Read the latest or quoted response aloud when a local voice is configured. `/voice auto` speaks replies to voice notes, `/voice on` speaks final text replies, and `/voice off` makes read-aloud manual. |
| `/help` | Show the command list. |

[Live calls](https://learn.chatgpt.com/docs/dots/channels), sign-in screens, browser interactions and unsupported form types open in ChatGPT. The bot does not automatically approve actions. Editing or deleting a Telegram request does not cancel work already started by Dot.

## Configuration

The default data directory is `~/.dot-bridge`. Use `DOT_BRIDGE_HOME` or put `--data-dir PATH` before any command to change it. Use the same directory on each run. Keep it outside your checkout and shared folders. On Unix the directory must belong to the running user and have mode `0700`.

For non-interactive setup, start the dedicated bot in Telegram first. Pass the numeric ID of your own private chat as `--owner-id`. This skips link verification, so double-check the ID. The token file should contain only the bot token.

```sh
dot-bridge init --auth-file PATH_TO_LOGIN --token-file PATH_TO_TOKEN --owner-id YOUR_NUMERIC_ID
```

Use `dot-bridge init --help` for the options. If the `dot-bridge` executable is not on your path, use `python -m dot_bridge` with the same arguments.

### Optional audio

Voice notes work without a local model. By default the bridge asks ChatGPT to transcribe the recording. To transcribe locally, set `DOT_BRIDGE_TRANSCRIBER` to the absolute path of a trusted executable. It must read Ogg bytes from standard input and write UTF-8 text to standard output. If it fails, the recording goes to Dot without a transcript. Choosing a local transcriber does not keep the original audio out of ChatGPT.

For read-aloud, install [Piper](https://github.com/OHF-Voice/piper1-gpl) and [FFmpeg](https://ffmpeg.org/) on your executable path. Set `DOT_BRIDGE_VOICE` to a trusted Piper `.onnx` model with its adjacent `.onnx.json` file. Check the license of your chosen voice. The bridge pipes up to 5,000 text characters through Piper and converts the result to Ogg/Opus. No model is bundled or downloaded automatically.

## Privacy and recovery

- Only direct messages from the paired Telegram user are accepted. Groups, other users, forwarded messages, bot messages and edits to already sent requests are ignored. Telegram bot chats are cloud chats. Consider what you want copied between the two services before enabling full mirroring.
- Setup saves the bot token in `telegram.token` and the login path and pinned identities in `settings.json`. The bridge reads the access token from the original login file on each request. Your existing login client handles refresh. Keep both locations private.
- The bridge verifies the configured account, the primary personal Dot, the direct room and both members. If they change, it stops forwarding. Restore the original login, then run `dot-bridge check`. Use a fresh data directory and a separate bot for a different account.
- Local checkpoints contain delivery positions, message IDs, timestamps, preferences, question digests and choice indexes. The bridge does not intentionally save message bodies, media or transcripts to disk. The two services retain their own copies.
- After a connection failure, the bridge looks for the original request ID before reporting uncertain delivery. It will not automatically repeat an uncertain decision. Telegram can still duplicate a reply if the connection breaks between delivery and the local checkpoint.
- If a token is exposed, revoke it in BotFather and replace `telegram.token` with a new token for the same bot while the service is stopped. If ChatGPT rejects the login, sign in again with the same account using your login client.

## Development

Install from the checkout in a virtual environment with `python -m pip install -e .`. The test suite uses synthetic fixtures and requires no account, bot token or running service.

```sh
python -m unittest discover -s tests -v
```

Protocol references include the [Telegram Bot API](https://core.telegram.org/bots/api), [OpenAI Codex](https://github.com/openai/codex/tree/main/codex-rs/tui/src/dot), and [Beeper's Dot bridge](https://github.com/beeper/chatgpt-dots).
