import json
import re
from collections import Counter

from .policy.engine import PolicyEngine

_WORDS = re.compile(r"[^\W\d_]+", re.UNICODE)
_EMOJI = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


def _observe(counts, text):
    words = _WORDS.findall(text.lower())
    counts["messages"] += 1
    counts["words"] += len(words)
    counts["emoji"] += bool(_EMOJI.search(text))
    counts["lowercase"] += bool(re.match(r"[^\W\d_]", text) and text[0].islower())
    counts["questions"] += "?" in text
    counts["informal"] += bool({"ты", "тебе", "тебя"} & set(words))
    counts["formal"] += bool({"вы", "вам", "вас"} & set(words))


def _describe(counts):
    total = counts.get("messages", 0)
    if total < 5:
        return ""
    words = counts["words"] / total
    hints = ["Пиши очень коротко." if words <= 8 else
             "Пиши короткими предложениями." if words <= 22 else
             "Допустимы развёрнутые сообщения."]
    informal, formal = counts["informal"], counts["formal"]
    if informal >= 2 and informal > 2 * formal:
        hints.append("Обращайся на «ты».")
    if formal >= 2 and formal > 2 * informal:
        hints.append("Обращайся на «вы».")
    if counts["lowercase"] / total >= .65:
        hints.append("Допустима строчная буква в начале сообщения.")
    if counts["emoji"] / total >= .25:
        hints.append("Иногда уместен эмодзи.")
    elif counts["emoji"] / total < .05:
        hints.append("Обычно без эмодзи.")
    if counts["questions"] / total >= .4:
        hints.append("Если нужно уточнение, задай прямой короткий вопрос.")
    return " ".join(hints)


class StyleProfiles:
    def __init__(self, cipher):
        self.cipher = cipher
        self.store = cipher.store

    async def learn(self, account_label, samples, *, limit=None, progress=None):
        account = self.store.account(account_label)
        if account is None:
            raise ValueError("STYLE_ACCOUNT_NOT_FOUND")
        if limit is not None and limit < 1:
            raise ValueError("STYLE_SAMPLE_LIMIT_INVALID")
        policy = PolicyEngine(self.store)
        if policy.killswitch_active():
            raise ValueError("STYLE_IMPORT_STOPPED")
        peers = {}
        baseline = Counter()
        async for chat_id, title, username, text in samples(account, limit):
            peer = peers.get(str(chat_id))
            if peer is None:
                if policy.killswitch_active():
                    raise ValueError("STYLE_IMPORT_STOPPED")
                peer = peers[str(chat_id)] = {"title": title, "username": username, "counts": Counter()}
            _observe(peer["counts"], text)
            _observe(baseline, text)
            if progress is not None and baseline["messages"] % 1000 == 0:
                progress(len(peers), baseline["messages"])
        if not baseline:
            raise ValueError("STYLE_NO_OUTGOING_TEXT")
        for peer in peers.values():
            peer["style"] = _describe(peer.pop("counts"))
        payload = json.dumps({"baseline": _describe(baseline), "peers": peers}, ensure_ascii=False)
        encrypted = self.cipher.encrypt(payload).decode("ascii")
        if policy.killswitch_active():
            raise ValueError("STYLE_IMPORT_STOPPED")
        with self.store.transaction(immediate=True) as db:
            db.execute(
                """INSERT INTO settings(key, value) VALUES (?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (f"style-profile:{account.id}", encrypted),
            )
        return len(peers), baseline["messages"]

    def describe(self, account_id, selector, *, default=False):
        with self.store.transaction() as db:
            row = db.execute("SELECT value FROM settings WHERE key = ?", (f"style-profile:{account_id}",)).fetchone()
        if row is None:
            raise ValueError("STYLE_PROFILE_NOT_READY")
        profile = json.loads(self.cipher.decrypt(row["value"].encode("ascii")))
        peers = profile["peers"]
        if selector is None:
            return profile["baseline"]
        if selector in peers:
            peer = peers[selector]
        else:
            field = "username" if selector.startswith("@") else "title"
            key = selector.removeprefix("@").casefold()
            matches = [item for item in peers.values() if (item[field] or "").casefold() == key]
            if not matches:
                if default:
                    return profile["baseline"]
                raise ValueError("STYLE_CHAT_NOT_FOUND")
            if len(matches) > 1:
                raise ValueError("STYLE_CHAT_AMBIGUOUS")
            peer = matches[0]
        return peer["style"] or profile["baseline"] or "Ориентируйся на тон поручения владельца."
