import asyncio
import re
from io import BytesIO

import qrcode
from qrcode.image.svg import SvgPathImage

from ..telegram import create_client, enroll


class Enrollment:
    def __init__(self, store, cipher, *, connect=create_client):
        self.store = store
        self.cipher = cipher
        self.connect = connect
        self.owner = None
        self.task = None
        self.state = None
        self.image = None
        self.answer = None

    def start(self, owner, label, method, phone):
        if self.task and not self.task.done():
            raise RuntimeError("ENROLLMENT_IN_PROGRESS")
        if method not in {"qr", "phone"}:
            raise ValueError("LOGIN_METHOD_INVALID")
        if method == "phone" and not re.fullmatch(r"\+[1-9][0-9]{5,14}", phone):
            raise ValueError("TELEGRAM_PHONE_INVALID")
        self.store.check_enrollment(label)
        credentials = self.cipher.api_credentials()
        self.owner, self.state, self.image, self.answer = owner, "connecting", None, None
        self.task = asyncio.create_task(
            self._run(credentials, label, phone if method == "phone" else None),
        )

    async def _run(self, credentials, label, phone):
        try:
            client = self.connect(None, credentials, login=True)
            async with asyncio.timeout(180):
                await enroll(client, self.store, self.cipher, label=label, phone=phone,
                             read_code=lambda: self._ask("code"), read_password=lambda: self._ask("password"),
                             show_qr=self._qr)
            self.state = "ready"
        except asyncio.CancelledError:
            self.state = "cancelled"
            raise
        except TimeoutError:
            self.state = "expired"
        # Telegram exceptions may include user input.
        except Exception:  # noqa: BLE001
            self.state = "failed"
        finally:
            self.image = self.answer = None

    async def _ask(self, name):
        self.image = None
        self.answer = asyncio.get_running_loop().create_future()
        self.state = name
        return await self.answer

    def _qr(self, url):
        data = BytesIO()
        qrcode.make(url, image_factory=SvgPathImage).save(data)
        self.image = data.getvalue()
        self.state = "qr"

    def submit(self, owner, stage, value):
        if owner != self.owner or stage != self.state or stage not in {"code", "password"}:
            return False
        if not value or len(value) > 256 or self.answer is None or self.answer.done():
            return False
        self.state = "connecting"
        self.answer.set_result(value)
        return True

    async def cancel(self, owner=None):
        if self.task and not self.task.done() and (owner is None or owner == self.owner):
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.state, self.image, self.answer = "cancelled", None, None
