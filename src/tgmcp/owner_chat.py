from .read import ToolDenied


class OwnerChatReplies:
    def __init__(self, store, writer, username):
        self.store = store
        self.writer = writer
        self.username = username

    def route(self, chat_id, topic_id):
        return self.store.owner_chat(chat_id, topic_id)

    async def submit(self, chat_id, topic_id, original_id, text):
        route = self.route(chat_id, topic_id)
        if route is None:
            return "Этот чат больше не разрешён для ответов."
        try:
            result = await self.writer.send_owner_reply(route[0], chat_id, topic_id, original_id, text)
        except ToolDenied as error:
            return f"Ответ в чат не отправлен ({error})."
        if result["status"] == "rate_limited":
            return f"Telegram ограничил отправку. Следующая попытка через {result['retry_after']} с."
        return "Ответ отправлен в чат от твоего аккаунта."
