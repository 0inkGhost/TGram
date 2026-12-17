"""Account-scoped Telegram event buffers and expiring dialog grants."""

import asyncio
import secrets
from collections import deque
from contextlib import asynccontextmanager
from time import monotonic, time

from telethon import errors, events, utils
from telethon import types as T

from .extended import level_for
from .policy.limits import flood_delay
from .read import ToolDenied


def configure_live(store, cid, aid, mode):
    if mode not in ("off", "events", "dialogs"):
        raise ValueError("INVALID_LIVE_MODE")
    with store.transaction(immediate=True) as db:
        key = f"live:{cid}:{aid}"
        if mode == "off":
            db.execute("DELETE FROM settings WHERE key=?", (key,))
            return
        if not eligible(store, db, cid, aid, mode):
            raise ValueError("LIVE_ACCESS_DENIED")
        db.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
            (key, mode + ":" + secrets.token_hex(12)),
        )


def eligible(store, db, cid, aid, mode):
    if mode not in ("dialogs", "events") or level_for(store, db, cid, aid) < (
        3 if mode == "dialogs" else 1
    ):
        return False
    return bool(
        db.execute(
            """SELECT 1 FROM clients c JOIN rules r ON r.client_id=c.id
        JOIN accounts a ON r.account_id=a.id WHERE c.id=? AND c.blocked=0 AND a.id=?
        AND a.status IN ('ready','online') AND r.action='read' AND r.mode='allow'
        AND NOT EXISTS(SELECT 1 FROM settings WHERE key='killswitch' AND value!='0')""",
            (cid, aid),
        ).fetchone()
    )


def binding(store, db, cid, aid):
    row = db.execute(
        "SELECT value FROM settings WHERE key=?", (f"live:{cid}:{aid}",)
    ).fetchone()
    if not row or not eligible(store, db, cid, aid, row[0].partition(":")[0]):
        return None
    return (
        row[0],
        db.execute(
            "SELECT coalesce((SELECT value FROM settings WHERE key='killswitch_generation'),'0')"
        ).fetchone()[0],
    )


class Feed:
    def __init__(self, aid, grants):
        self.aid = aid
        self.grants = grants
        self.epoch = secrets.token_hex(12)
        self.seq = 0
        self.last_seen = {}
        self.buffer = deque(maxlen=512)
        self.signal = asyncio.Event()
        self.dialogs = frozenset()
        self.expires = 0
        self.dirty = True
        self.online = False
        self.status = "starting"

    def replace(self, dialogs):
        self.dialogs = frozenset(dialogs)
        self.expires = monotonic() + 660
        self.dirty = False

    def emit(self, kind, chat=None, ids=(), **extra):
        self.seq += 1
        self.buffer.append(
            dict(
                kind=kind,
                chat_id=str(chat) if chat else None,
                message_ids=list(ids),
                received_at=int(time()),
                **extra,
            )
        )
        self.signal.set()
        if chat and chat not in self.dialogs:
            self.dirty = True

    def accept(self, u):
        if isinstance(
            u,
            (
                T.UpdateNewMessage,
                T.UpdateNewChannelMessage,
                T.UpdateEditMessage,
                T.UpdateEditChannelMessage,
            ),
        ):
            m = u.message
            if not getattr(m, "peer_id", None):
                return
            edited = isinstance(u, (T.UpdateEditMessage, T.UpdateEditChannelMessage))
            chat = utils.get_peer_id(m.peer_id)
            if not edited and chat in self.last_seen:
                self.last_seen[chat] = max(m.id, self.last_seen[chat])
            self.emit(
                "edited" if edited else "new",
                utils.get_peer_id(m.peer_id),
                [m.id],
                outgoing=bool(m.out),
                message_at=int(m.date.timestamp()) if getattr(m, "date", None) else None,
            )
        elif isinstance(u, (T.UpdateDeleteChannelMessages, T.UpdateDeleteMessages)):
            channel = getattr(u, "channel_id", None)
            self.emit(
                "deleted",
                utils.get_peer_id(T.PeerChannel(channel)) if channel else None,
                u.messages,
            )
        elif isinstance(u, T.UpdateMessageReactions):
            self.emit("reactions", utils.get_peer_id(u.peer), [u.msg_id])
        elif isinstance(u, T.UpdateChannelTooLong):
            self.emit("missed_updates", utils.get_peer_id(T.PeerChannel(u.channel_id)))
        elif isinstance(u, T.UpdatesTooLong):
            self.emit("missed_updates")
        elif isinstance(u, (T.UpdateChannel, T.UpdateChat)):
            self.dirty = True
            self.expires = 0

    def page(self, cursor, limit):
        first = self.seq - len(self.buffer)
        index = first
        missed = False
        if cursor:
            gen, sep, pos = cursor.partition(":")
            if not sep or not pos.isdecimal() or len(pos) > 18:
                raise ToolDenied("INVALID_EVENT_CURSOR")
            index = int(pos)
            if gen != self.epoch or index < first or index > self.seq:
                missed = True
                index = first
        batch = list(self.buffer)[index - first : index - first + limit]
        gaps = [r["chat_id"] for r in batch if r["kind"] == "missed_updates"]
        return {
            "events": batch,
            "recovery_chats": sorted({chat for chat in gaps if chat}),
            "unknown_gap": missed or None in gaps,
            "next_cursor": f"{self.epoch}:{index + len(batch)}",
            "missed_updates": missed
            or any(r["kind"] == "missed_updates" for r in batch),
            "status": self.status,
            "has_more": index + len(batch) < self.seq,
        }


class LiveHub:
    def __init__(self, reader):
        self.reader = reader
        self.store = reader.store
        self.store.live_hub = self
        self.feeds = {}
        self.jobs = {}

    def refresh(self):
        desired = {}
        with self.store.transaction() as db:
            for row in db.execute("SELECT key FROM settings WHERE key GLOB 'live:*'"):
                _, cid, aid = row[0].split(":")
                cid, aid = int(cid), int(aid)
                grant = binding(self.store, db, cid, aid)
                if grant:
                    desired.setdefault(aid, {})[cid] = grant
        for aid, feed in list(self.feeds.items()):
            if feed.grants != desired.get(aid):
                feed.signal.set()
                del self.feeds[aid]
        for aid, grants in desired.items():
            if aid not in self.feeds:
                self.feeds[aid] = Feed(aid, grants)
        return self.feeds

    def permits(self, db, cid, aid, chat):
        feed = self.feeds.get(aid)
        if not feed or chat not in feed.dialogs or feed.expires <= monotonic():
            return False
        active = feed.grants.get(cid)
        return bool(
            active
            and active[0].startswith("dialogs:")
            and active == binding(self.store, db, cid, aid)
        )

    async def events(self, s, cursor, limit, timeout):
        deadline = monotonic() + timeout
        while True:
            s.guard()
            feed = self.feeds.get(s.aid)
            with self.store.transaction() as db:
                if (
                    not feed
                    or s.cid not in feed.grants
                    or feed.grants[s.cid] != binding(self.store, db, s.cid, s.aid)
                ):
                    raise ToolDenied("LIVE_NOT_ENABLED")
            feed.signal.clear()
            result = feed.page(cursor, limit)
            wait = deadline - monotonic()
            if result["events"] or result["missed_updates"] or wait <= 0:
                return result
            try:
                await asyncio.wait_for(feed.signal.wait(), min(1, wait))
            except TimeoutError:
                pass

    def authorized(self, feed, selected=None):
        with self.store.transaction() as db:
            return not flood_delay(db, feed.aid) and any(
                binding(self.store, db, cid, feed.aid) == grant
                for cid, grant in feed.grants.items()
                if selected is None or cid == selected
            )

    async def sync(self, feed, client):
        cid = next(c for c, v in feed.grants.items() if v[0].startswith("dialogs:"))
        dec = self.reader.policy.check(cid, feed.aid, "read", "sync_live_dialogs")
        if dec.kind != "allow":
            raise ToolDenied(dec.reason)
        try:
            peers = set()
            tops = {}
            async with asyncio.timeout(180):
                async for dialog in client.iter_dialogs(
                    limit=None, ignore_migrated=True
                ):
                    if len(peers) % 100 == 0 and not self.authorized(feed, cid):
                        raise ToolDenied("LIVE_ACCESS_DENIED")
                    if (
                        dialog.id == utils.get_peer_id(dialog.entity)
                        and not getattr(dialog.entity, "left", False)
                        and not getattr(dialog.entity, "deleted", False)
                    ):
                        peers.add(dialog.id)
                        top = getattr(getattr(dialog, "message", None), "id", None)
                        if isinstance(top, int):
                            tops[dialog.id] = top
            if not self.authorized(feed, cid):
                raise ToolDenied("LIVE_ACCESS_DENIED")
            feed.replace(peers)
            for chat, top in tops.items():
                previous = feed.last_seen.get(chat)
                if previous is not None and top > previous:
                    feed.emit("missed_updates", chat, after_id=previous, through_id=top)
            feed.last_seen = {chat: max(tops.get(chat, 0), feed.last_seen.get(chat, 0))
                              for chat in peers if chat in tops or chat in feed.last_seen}
        except (Exception, asyncio.CancelledError):
            self.store.finish_audit(dec.record_id, ok=False, reason="SYNC_INTERRUPTED")
            raise
        self.store.finish_audit(dec.record_id, ok=True)

    async def listen(self, feed):
        telegram = self.reader.telegram

        async def receive(update):
            feed.accept(update)

        while True:
            try:
                if not self.authorized(feed):
                    feed.status = "paused"
                    await asyncio.sleep(5)
                    continue
                with self.store.transaction() as db:
                    label = db.execute(
                        "SELECT label FROM accounts WHERE id=?", (feed.aid,)
                    ).fetchone()[0]
                profile = self.store.account(label)
                if not profile or profile.id != feed.aid:
                    raise ToolDenied("ACCOUNT_CHANGED")
                async with asyncio.timeout(35):
                    client = await telegram._client(profile)
                client.add_event_handler(receive, events.Raw())
                try:
                    async with telegram.receiving(client):
                        feed.online = True
                        feed.status = "connected"
                        last = -1000
                        auto = any(
                            g[0].startswith("dialogs:") for g in feed.grants.values()
                        )
                        while client.is_connected() and self.authorized(feed):
                            if auto and monotonic() - last >= (
                                30 if feed.dirty else 300
                            ):
                                await self.sync(feed, client)
                                last = monotonic()
                            await asyncio.sleep(3)
                finally:
                    client.remove_event_handler(receive)
            except errors.FloodWaitError as exc:
                self.reader.policy.retain_flood_wait(feed.aid, max(1, exc.seconds))
            except Exception:  # noqa: BLE001 - never log session data or Telegram content
                feed.status = "retrying"
            finally:
                feed.expires = 0
                if feed.online:
                    feed.emit("missed_updates")
                    feed.online = False
                    feed.status = "reconnecting"
            await asyncio.sleep(15)

    async def run(self):
        try:
            while True:
                self.refresh()
                for aid, (feed, job) in list(self.jobs.items()):
                    if self.feeds.get(aid) is not feed or job.done():
                        job.cancel()
                        await asyncio.gather(job, return_exceptions=True)
                        del self.jobs[aid]
                for aid, feed in self.feeds.items():
                    if aid not in self.jobs:
                        self.jobs[aid] = (feed, asyncio.create_task(self.listen(feed)))
                await asyncio.sleep(4)
        finally:
            self.feeds.clear()
            for _, job in self.jobs.values():
                job.cancel()
            await asyncio.gather(
                *(j for _, j in self.jobs.values()), return_exceptions=True
            )
            self.jobs.clear()


@asynccontextmanager
async def running(reader):
    hub = LiveHub(reader)
    task = asyncio.create_task(hub.run())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
