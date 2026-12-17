"""Add existing dialogs to private Telegram folders. No arbitrary filter replacement."""
import asyncio
import copy
import json
import re
from dataclasses import dataclass
from hashlib import sha256
from time import time

from telethon import functions, types, utils
from telethon.errors import FloodWaitError

from .policy.engine import PolicyEngine, _client_denial
from .policy.limits import flood_delay
from .read import ToolDenied

LIST = "list_chat_folders"
ADD = "add_chats_to_folder"


@dataclass(frozen=True)
class FolderRequest:
    folder_id: int
    title: str
    chat_ids: tuple[str, ...]

    def __init__(self, folder_id, title, chat_ids):
        if (type(folder_id) is not int or not 0 <= folder_id < 2**31 or folder_id == 1
                or not isinstance(title, str) or not title.isprintable() or not title.strip()
                or len(title) > (12 if not folder_id else 64)
                or not isinstance(chat_ids, (list, tuple)) or not 1 <= len(chat_ids) <= 100
                or any(not isinstance(x, str) or not re.fullmatch(r"-?[1-9][0-9]{0,18}", x)
                       or abs(int(x)) >= 2**63 for x in chat_ids)):
            raise ToolDenied("INVALID_ARGUMENTS")
        object.__setattr__(self, "folder_id", folder_id)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "chat_ids", tuple(dict.fromkeys(chat_ids)))

    def digest(self, cid, aid, generation):
        batch = [cid, aid, generation, self.folder_id, self.title, sorted(self.chat_ids)]
        return sha256(json.dumps(batch).encode()).hexdigest()


def authorize_once(store, cid, aid, request):
    """Trusted local operator only. Never expose this function through MCP."""
    with store.transaction(immediate=True) as db:
        reason = _client_denial(db, cid)
        if reason:
            raise ToolDenied(reason)
        digest = request.digest(cid, aid, PolicyEngine.killswitch_generation(db))
        db.execute("INSERT INTO settings(key,value) VALUES (?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (f"folder_batch:{cid}:{aid}", f"{int(time()) + 300}:{digest}"))


def _check_batch(policy, cid, account, request, *, consume):
    aid = account.id
    with policy.store.transaction(immediate=True) as db:
        reason = _client_denial(db, cid)
        profile = db.execute("SELECT status, read_only, session_enc FROM accounts WHERE id=?", (aid,)).fetchone()
        if not reason and any(getattr(policy.store, scope)(db, cid) is not None
                              for scope in ("_public_scope", "_owner_scope", "_search_account", "_bound_history_scope")
                              if hasattr(policy.store, scope)):
            reason = "FOLDER_SCOPE_INVALID"
        if not reason and (not profile or profile["session_enc"] != account.session_enc):
            reason = "ACCOUNT_CHANGED"
        if not reason and profile["read_only"]:
            reason = "ACCOUNT_READ_ONLY"
        if not reason and flood_delay(db, aid):
            reason = "TELEGRAM_FLOOD_WAIT"
        if not reason:
            mode, denial = policy._decide(db, cid, aid, "read", None, profile, check_rate=False)
            if mode != "allow":
                reason = denial or "RULE_DENIED"
        # An existing general management restriction remains binding, even with owner consent.
        if not reason and db.execute("SELECT 1 FROM rules WHERE client_id=? AND account_id=? "
                                     "AND action='manage'", (cid, aid)).fetchone():
            for peer in request.chat_ids:
                mode, denial = policy._decide(db, cid, aid, "manage", int(peer), profile)
                if mode == "deny":
                    reason = denial or "RULE_DENIED"
                    break
        key = f"folder_batch:{cid}:{aid}"
        ticket = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        expiry, _, digest = (ticket[0] if ticket else "").partition(":")
        if not reason and (not expiry.isdecimal() or int(expiry) <= time()
                           or digest != request.digest(cid, aid, policy.killswitch_generation(db))):
            reason = "FOLDER_APPROVAL_REQUIRED"
        if reason or consume:
            if not reason:
                db.execute("DELETE FROM settings WHERE key=?", (key,))
            decision = policy._record(db, "deny" if reason else "allow", reason, client_id=cid,
                                      account_id=aid if profile else None, action="manage", tool=ADD)
    if reason:
        raise ToolDenied(reason)
    if consume:
        return decision.record_id


def _ids(peers):
    return [str(utils.get_peer_id(peer)) for peer in peers]


async def _filters(client):
    return [f for f in (await client(functions.messages.GetDialogFiltersRequest())).filters
            if not isinstance(f, types.DialogFilterDefault)]


def _target(filters, req):
    if not req.folder_id:
        def normalized(s):
            return s.strip().casefold().replace("ё", "е")
        if any(normalized(f.title.text) == normalized(req.title) for f in filters):
            raise ToolDenied("FOLDER_ALREADY_EXISTS")
        free = next((i for i in range(2, 256) if all(f.id != i for f in filters)), None)
        if not free:
            raise ToolDenied("FOLDER_LIMIT")
        return types.DialogFilter(free, types.TextWithEntities(req.title, []), [], [], [])
    f = next((f for f in filters if f.id == req.folder_id), None)
    if not isinstance(f, types.DialogFilter) or f.title.text != req.title:
        raise ToolDenied("FOLDER_NOT_PRIVATE_OR_CHANGED")
    return f


class FolderGateway:
    def __init__(self, gateway):
        self.store = gateway.store
        self.policy = gateway.policy
        self.telegram = gateway.telegram
        self.lock = asyncio.Lock()

    async def list(self, cid, selector):
        return await self._call(cid, selector, None)

    async def add(self, cid, selector, request):
        async with self.lock:
            return await self._call(cid, selector, request)

    async def _call(self, cid, selector, req):
        account = self.store.account(selector) if selector else None
        check = self.policy.check(cid, account.id if account else None, "read", LIST)
        if check.kind != "allow" or not account:
            raise ToolDenied(check.reason or "RULE_DENIED")
        audit = check.record_id
        error = "FOLDER_READ_FAILED"
        sent = False
        try:
            if req:
                _check_batch(self.policy, cid, account, req, consume=False)
            async with asyncio.timeout(60):
                client = await self.telegram._client(account)
                filters = await _filters(client)
                if not req:
                    result = {"folders": [
                        {"id": f.id, "title": f.title.text, "private": isinstance(f, types.DialogFilter),
                         "included": _ids(f.include_peers), "pinned": _ids(f.pinned_peers),
                         "excluded": _ids(getattr(f, "exclude_peers", []))} for f in filters]}
                else:
                    original = _target(filters, req)
                    existing = set(_ids(original.pinned_peers + original.include_peers))
                    missing = [x for x in req.chat_ids if x not in existing]
                    if set(req.chat_ids).intersection(_ids(original.exclude_peers)):
                        raise ToolDenied("CHAT_EXCLUDED")
                    peers = {}
                    if missing:
                        async for d in client.iter_dialogs(limit=2000):
                            if str(d.id) in missing and utils.get_peer_id(d.input_entity) == d.id:
                                peers[str(d.id)] = d.input_entity
                                if len(peers) == len(missing):
                                    break
                        if set(missing) != peers.keys():
                            raise ToolDenied("DIALOG_NOT_FOUND")
                        if _target(await _filters(client), req).to_dict() != original.to_dict():
                            raise ToolDenied("FOLDER_CHANGED")
                    self.store.finish_audit(audit, ok=True)
                    audit = None
                    audit = _check_batch(self.policy, cid, account, req, consume=True)
                    if missing:
                        updated = copy.deepcopy(original)
                        updated.include_peers.extend(peers[x] for x in missing)
                        sent = True
                        error = "FOLDER_UPDATE_UNCONFIRMED"
                        await client(functions.messages.UpdateDialogFilterRequest(id=updated.id, filter=updated))
                        saved = next((f for f in await _filters(client) if f.id == updated.id), None)
                        if not isinstance(saved, types.DialogFilter) or saved.title.text != updated.title.text or (
                            set(_ids(saved.include_peers)) != set(_ids(updated.include_peers))
                            or _ids(saved.pinned_peers) != _ids(updated.pinned_peers)
                            or set(_ids(saved.exclude_peers)) != set(_ids(updated.exclude_peers))
                        ):
                            raise ToolDenied(error)
                    result = {"folder_id": original.id, "title": req.title, "added": missing,
                              "total_explicit": len(existing) + len(missing)}
            error = None
            return result
        except FloodWaitError as exc:
            self.policy.retain_flood_wait(account.id, exc.seconds)
            if not sent:
                error = "TELEGRAM_FLOOD_WAIT"
            raise ToolDenied(error) from None
        except ToolDenied as exc:
            error = str(exc)
            raise
        except Exception:
            raise ToolDenied(error) from None
        finally:
            if audit is not None:
                self.store.finish_audit(audit, ok=None if sent and error else not error, reason=error)
