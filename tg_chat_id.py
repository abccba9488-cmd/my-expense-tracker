"""Print the chat id(s) that have messaged your Telegram bot, so you can
`setx TELEGRAM_CHAT_ID <id>`. Reads TELEGRAM_BOT_TOKEN from the environment
(never pass the token on the command line). Usage: send any message to the
bot in Telegram first, then run:  python tg_chat_id.py"""
import os
import sys

import requests

token = (os.environ.get('TELEGRAM_BOT_TOKEN') or '').strip()
if not token:
    sys.exit('TELEGRAM_BOT_TOKEN not set in this shell')
r = requests.get(f'https://api.telegram.org/bot{token}/getUpdates', timeout=20).json()
if not r.get('ok'):
    sys.exit(f"Telegram error: {r.get('description')}")
seen = {}
for u in r.get('result', []):
    chat = (u.get('message') or u.get('channel_post') or {}).get('chat')
    if chat:
        seen[chat['id']] = chat.get('username') or chat.get('title') or chat.get('first_name')
if not seen:
    print('No messages yet: open the bot in Telegram, send it any text, then rerun.')
for cid, name in seen.items():
    print(cid, name)
