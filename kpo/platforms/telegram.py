"""Telegram through the official MTProto API (Telethon) with the user's own account.

- Needs TG_API_ID / TG_API_HASH (free, from my.telegram.org) and a one-time login:
  `python -m kpo.telegram_login` (the user types the code Telegram sends).
- Never joins groups and never touches captchas: posting needs the account to already be a member.
- FloodWait -> RateLimited; PeerFlood / bans -> SecurityWarning (platform stops).
"""
from __future__ import annotations

import asyncio
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .base import (Candidate, Engagement, GroupDetails, NotAllowed, NotMember, PlatformAdapter,
                   PublishResult, RateLimited, SecurityWarning)

_lock = threading.Lock()


class Telegram(PlatformAdapter):
    name = "telegram"
    supports_discovery = True
    supports_auto_post = True
    supports_engagement = True

    def __init__(self, data_dir: str | Path):
        self.session_path = str(Path(data_dir) / "telegram")
        self.api_id = os.environ.get("TG_API_ID")
        self.api_hash = os.environ.get("TG_API_HASH")

    def is_configured(self) -> bool:
        return bool(self.api_id and self.api_hash and Path(self.session_path + ".session").exists())

    # ---- plumbing ----
    def _run(self, coro_fn):
        if not self.is_configured():
            raise NotAllowed("Telegram bağlı değil: TG_API_ID/TG_API_HASH ve `python -m kpo.telegram_login` gerekli.")
        from telethon import TelegramClient, errors

        async def runner():
            client = TelegramClient(self.session_path, int(self.api_id), self.api_hash)
            await client.connect()
            try:
                if not await client.is_user_authorized():
                    raise NotAllowed("Telegram oturumu kapanmış: yeniden giriş yapın.")
                return await coro_fn(client)
            except errors.FloodWaitError as e:
                raise RateLimited(int(e.seconds)) from e
            except (errors.PeerFloodError, errors.UserBannedInChannelError, errors.AuthKeyUnregisteredError,
                    errors.UserDeactivatedBanError) as e:
                raise SecurityWarning(f"Telegram güvenlik/spam uyarısı: {type(e).__name__}") from e
            finally:
                await client.disconnect()

        with _lock:
            return asyncio.run(runner())

    # ---- discovery ----
    def discover(self, query: str, limit: int = 20) -> list[Candidate]:
        from telethon import functions

        async def go(client):
            res = await client(functions.contacts.SearchRequest(q=query, limit=limit))
            out = []
            for chat in res.chats:
                username = getattr(chat, "username", None)
                if not username:
                    continue
                kind = "channel" if getattr(chat, "broadcast", False) else ("forum" if getattr(chat, "forum", False) else "group")
                out.append(Candidate(platform="telegram", external_id=username.lower(), name=chat.title,
                                     url=f"https://t.me/{username}", members=getattr(chat, "participants_count", None),
                                     kind=kind))
            return out

        return self._run(go)

    def fetch_details(self, group: dict) -> GroupDetails:
        from telethon import errors, functions

        async def go(client):
            entity = await client.get_entity(group["external_id"])
            full = await client(functions.channels.GetFullChannelRequest(entity))
            fc = full.full_chat
            det = GroupDetails(description=fc.about, members=fc.participants_count,
                               kind="channel" if getattr(entity, "broadcast", False) else
                               ("forum" if getattr(entity, "forum", False) else "group"))
            rules = []
            if getattr(fc, "pinned_msg_id", None):
                pinned = await client.get_messages(entity, ids=fc.pinned_msg_id)
                if pinned and pinned.message:
                    rules.append(pinned.message)
            week_ago = datetime.now(timezone.utc) - timedelta(days=7)
            count = 0
            async for msg in client.iter_messages(entity, limit=150):
                if msg.date < week_ago:
                    break
                count += 1
                if msg.message and len(det.recent_texts) < 40:
                    det.recent_texts.append(msg.message[:500])
            det.activity_per_week = float(count)
            det.rules_text = "\n---\n".join(rules) or None
            try:
                await client(functions.channels.GetParticipantRequest(entity, "me"))
                det.is_member = True
            except errors.UserNotParticipantError:
                det.is_member = False
            banned = getattr(entity, "default_banned_rights", None)
            if det.kind == "channel":
                det.can_send_messages = False
            elif banned is not None:
                det.can_send_messages = not banned.send_messages
                det.can_send_links = not banned.embed_links
                det.can_send_media = not banned.send_media
            return det

        return self._run(go)

    # ---- posting ----
    def publish(self, group: dict, text: str, media_path: str | None) -> PublishResult:
        from telethon import errors, functions

        async def go(client):
            entity = await client.get_entity(group["external_id"])
            try:
                await client(functions.channels.GetParticipantRequest(entity, "me"))
            except errors.UserNotParticipantError as e:
                raise NotMember("Hesap grupta değil: gruba katılıp doğrulamayı kullanıcı yapmalı.") from e
            try:
                msg = await client.send_message(entity, text, file=media_path or None, supports_streaming=True,
                                                reply_to=group.get("topic_id") or None, link_preview=True)
            except (errors.ChatWriteForbiddenError, errors.ChatSendMediaForbiddenError) as e:
                raise NotAllowed(f"Grup bu hesabın yazmasına izin vermiyor: {type(e).__name__}") from e
            return PublishResult(message_id=str(msg.id), url=f"https://t.me/{group['external_id']}/{msg.id}")

        return self._run(go)

    def fetch_engagement(self, group: dict, post: dict) -> Engagement:
        async def go(client):
            entity = await client.get_entity(group["external_id"])
            msg = await client.get_messages(entity, ids=int(post["platform_message_id"]))
            if msg is None:
                return Engagement(None, None, None)
            reactions = sum(r.count for r in msg.reactions.results) if msg.reactions else 0
            replies = msg.replies.replies if msg.replies else None
            return Engagement(views=msg.views, reactions=reactions, replies=replies)

        return self._run(go)
