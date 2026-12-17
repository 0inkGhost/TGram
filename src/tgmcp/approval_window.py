import asyncio
import json
import os
import sys
import threading
from pathlib import Path


def _visible(text):
    return "".join(
        "\\\\" if char == "\\" else (
            char if char.isprintable() or char == "\n" else f"\\u{{{ord(char):04X}}}"
        )
        for char in text
    )


def _single_line(text):
    return _visible(text).replace("\n", "\\n")


def create_window(detail, closed):
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("tgmcp — подтверждение отправки")
    root.geometry("600x414")
    root.minsize(460, 335)
    root.attributes("-topmost", True)
    root.configure(bg="#141210")
    root.columnconfigure(0, weight=1)
    root.rowconfigure(0, weight=1)
    body = tk.Frame(root, bg="#141210", padx=22, pady=19)
    body.grid(sticky="nsew")
    body.columnconfigure(0, weight=1)
    body.rowconfigure(3, weight=1)

    def title(text, size, color, row):
        label = tk.Label(
            body, text=text, anchor="w", justify="left",
            bg="#141210", fg=color, font=("Segoe UI", size),
        )
        label.grid(row=row, column=0, sticky="ew", pady=(0, 6))
        body.bind("<Configure>", lambda event: label.configure(wraplength=max(280, event.width - 44)), add="+")

    action = {"send_message": "Отправить сообщение", "reply_public_comment": "Ответить на публичный комментарий",
              "send_reaction": "Поставить реакцию", "send_saved_post": "Пост в Избранное",
              "edit_saved_post": "Изменить подпись в Избранном"}.get(detail["tool"], "Подтвердить действие · " + detail["tool"])
    title(action, 21, "#e8e2d9", 0)
    title(
        f"Отправитель: {_single_line(detail['account_label'])} · {detail['account_id']}\n"
        f"Получатель: {_single_line(detail['chat_title'])} · {detail['chat_id']}",
        11, "#b3aa9e", 1,
    )
    if detail.get("post_id") is not None:
        title(f"Пост {detail['post_id']} · Комментарий {detail['message_id']}", 11, "#b3aa9e", 2)
    elif detail.get("owner_topic"):
        title(f"Тема {detail['owner_topic']} · Сообщение {detail['message_id']}", 11, "#b3aa9e", 2)
    elif detail["message_id"] is not None:
        title(f"Исходное сообщение: {detail['message_id']}", 11, "#b3aa9e", 2)

    text_box = tk.Frame(body, bg="#181513")
    text_box.grid(row=3, column=0, sticky="nsew", pady=(6, 15))
    text_box.columnconfigure(0, weight=1)
    text_box.rowconfigure(0, weight=1)
    message = tk.Text(
        text_box, height=6, wrap="word", bg="#181513", fg="#e8e2d9",
        borderwidth=0, padx=13, pady=12, font=("Segoe UI", 13),
    )
    scrollbar = ttk.Scrollbar(text_box, command=message.yview)
    message.configure(yscrollcommand=scrollbar.set)
    message.grid(row=0, column=0, sticky="nsew")
    scrollbar.grid(row=0, column=1, sticky="ns")
    visible = _visible(detail["value"])
    message.insert("1.0", visible)
    message.configure(state="disabled")
    if visible != detail["value"]:
        title("Экранирование: \\u{…} — непечатаемый символ, \\\\ — обратная черта.", 10, "#b3aa9e", 4)

    answer = []
    timer = None

    def finish(approved=False):
        if not answer:
            answer.append(approved is True and not closed.is_set())
            if timer is not None:
                root.after_cancel(timer)
            root.destroy()

    def watch():
        nonlocal timer
        timer = None
        if closed.is_set():
            finish()
        else:
            timer = root.after(125, watch)

    actions = tk.Frame(body, bg="#141210")
    actions.grid(row=5, column=0, sticky="e")
    cancel = ttk.Button(actions, text="Отмена", command=finish)
    button_text = {"send_reaction": "Поставить реакцию", "edit_saved_post": "Изменить"}.get(detail["tool"], "Подтвердить")
    submit = ttk.Button(actions, text=button_text, command=lambda: finish(True))
    cancel.pack(side="left", padx=(0, 8))
    submit.pack(side="left")
    cancel.focus_set()
    root.protocol("WM_DELETE_WINDOW", finish)
    root.bind("<Escape>", lambda _event: finish())
    timer = root.after(125, watch)
    return root, answer


def window_worker():
    detail = json.loads(sys.stdin.buffer.readline(60000))
    closed = threading.Event()

    def observe_close():
        os.read(sys.stdin.fileno(), 1)
        closed.set()

    threading.Thread(target=observe_close, daemon=True).start()
    root, answer = create_window(detail, closed)
    root.wait_visibility()
    print("READY", flush=True)
    root.mainloop()
    sys.stdout.write("YES\n" if answer == [True] else "NO\n")
    sys.stdout.flush()


class DesktopApproval:
    async def __call__(self, intent, respond, pending):
        if not pending():
            return
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-I", str(Path(__file__).resolve()),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        detail = {
            field: getattr(intent, field) for field in
            ("tool", "account_label", "account_id", "chat_id", "chat_title", "value", "message_id", "post_id",
             "owner_topic")
        }
        try:
            process.stdin.write(json.dumps(detail, ensure_ascii=True).encode("ascii") + b"\n")
            await process.stdin.drain()
            answer = asyncio.create_task(process.stdout.readline())
            try:
                ready = False
                while pending():
                    done, _ = await asyncio.wait({answer}, timeout=0.2)
                    if done:
                        verdict = answer.result()
                        if not ready and verdict.rstrip(b"\r\n") == b"READY":
                            ready = True
                            answer = asyncio.create_task(process.stdout.readline())
                            continue
                        if not ready or verdict.rstrip(b"\r\n") not in {b"YES", b"NO"}:
                            raise RuntimeError("WINDOWS_APPROVAL_UNAVAILABLE")
                        respond(verdict.strip() == b"YES")
                        return
            finally:
                if not answer.done():
                    answer.cancel()
        finally:
            process.stdin.close()
            await asyncio.wait_for(process.wait(), timeout=4)


WindowsApproval = DesktopApproval


if __name__ == "__main__":
    window_worker()
