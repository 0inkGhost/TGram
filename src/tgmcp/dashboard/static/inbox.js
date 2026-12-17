"use strict";

const form = document.getElementById("inbox-watch");
const accountField = document.getElementById("inbox-account");
const chatField = document.getElementById("inbox-chat");
const tokenField = document.getElementById("inbox-token");
const startButton = document.getElementById("inbox-start");
const stopButton = document.getElementById("inbox-stop");
const status = document.getElementById("inbox-status");
const cursorLabel = document.getElementById("inbox-cursor");
const notice = document.getElementById("inbox-notice");
const messages = document.getElementById("inbox-messages");
const intervalMs = 1000;
const limit = 20;
let active = null;

function setRunning(running) {
    for (const field of [accountField, chatField, tokenField, startButton]) field.disabled = running;
    stopButton.disabled = !running;
}

function clearMessages() {
    messages.replaceChildren();
    cursorLabel.textContent = "";
    notice.textContent = "Новых входящих в этой сессии: 0";
    document.title = "Inbox · tgmcp";
}

function stop(text) {
    const session = active;
    active = null;
    if (session) {
        clearTimeout(session.timer);
        session.controller.abort();
        session.token = "";
    }
    tokenField.value = "";
    setRunning(false);
    clearMessages();
    status.textContent = text;
}

async function post(session, request, protocol) {
    if (active !== session) throw new Error("STOPPED");
    const response = await fetch("/mcp", {
        method: "POST",
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.any([session.controller.signal, AbortSignal.timeout(45000)]),
        headers: {
            "Authorization": "Bearer " + session.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            ...(protocol ? {"MCP-Protocol-Version": protocol} : {})
        },
        body: JSON.stringify({jsonrpc: "2.0", ...request})
    });
    if (!response.ok) throw new Error("CONNECTION_REJECTED");
    return response.status === 202 ? null : await response.json();
}

async function call(session, name, args) {
    const id = ++session.requestId;
    const body = await post(session, {id, method: "tools/call", params: {name, arguments: args}}, session.protocol);
    const result = body?.result;
    const data = result?.structuredContent;
    if (body?.id !== id || result?.isError || !data ||
        !Array.isArray(data.messages) || data.messages.length > limit ||
        data.chat_id !== session.chat || !/^[1-9][0-9]{0,18}$/.test(data.account_id) ||
        (session.accountId && data.account_id !== session.accountId) ||
        !Number.isInteger(data.next_after_id) || data.next_after_id < 0 || data.next_after_id > 2147483647 ||
        data.messages.some(m => !Number.isInteger(m.id) || m.id <= 0 || m.id > data.next_after_id ||
            m.chat_id !== session.chat)) {
        throw new Error("READ_REJECTED");
    }
    if (active !== session) throw new Error("STOPPED");
    return data;
}

function appendMessages(data) {
    for (const msg of data.messages) {
        const row = document.createElement("li");
        const heading = document.createElement("p");
        heading.className = "mono";
        heading.textContent = ({"incoming":"Входящее","outgoing":"Исходящее","unknown":"Направление неизвестно"}[msg.direction] || "Сообщение")
            + " · " + String(msg.date || "") + " · #" + msg.id;
        const content = document.createElement("p");
        content.className = "draft-text";
        content.textContent = String(msg.text || "") + (msg.text_truncated ? " [обрезано]" : "")
            + (msg.media ? " [вложение]" : "");
        row.append(heading, content);
        messages.append(row);
    }
    while (messages.children.length > 50) messages.firstElementChild.remove();
}

function schedule(session) {
    if (active === session) session.timer = setTimeout(() => poll(session), intervalMs);
}

async function poll(session) {
    if (active !== session) return;
    status.textContent = "Ожидаем событие Telegram…";
    try {
        const data = await call(session, "wait_for_incoming_updates", {
            account: session.account, chat: session.chat, after_id: session.cursor, limit, timeout: 20, expected_account_id: session.accountId
        });
        if (data.next_after_id < session.cursor ||
            data.messages.some(m => m.id <= session.cursor || m.direction !== "incoming")) {
            throw new Error("CURSOR_INVALID");
        }
        session.cursor = data.next_after_id;
        appendMessages(data);
        session.count += data.messages.length;
        cursorLabel.textContent = "Последний обработанный ID: " + session.cursor;
        notice.textContent = "Новых входящих в этой сессии: " + session.count;
        document.title = session.count ? "(" + session.count + ") Inbox · tgmcp" : "Inbox · tgmcp";
        status.textContent = data.has_more
            ? "Есть ещё сообщения. Продолжим чтение."
            : "Наблюдение активно. Ожидаем новые события.";
        schedule(session);
    } catch {
        if (active === session) stop("Наблюдение остановлено: ошибка чтения или доступа. Проверьте аккаунт, токен и Rules.");
    }
}

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (active) return;
    const token = tokenField.value;
    const account = accountField.value.trim();
    const chat = chatField.value;
    tokenField.value = "";
    if (!account || !/^[A-Za-z0-9_-]{43}$/.test(token) ||
        !/^[1-9][0-9]{0,18}$/.test(chat) || BigInt(chat) >= 9223372036854775808n) {
        status.textContent = "Проверьте метку, ID чата и токен.";
        return;
    }
    clearMessages();
    const session = {token, account, chat, controller: new AbortController(), requestId: 1, cursor: 0, count: 0};
    active = session;
    setRunning(true);
    status.textContent = "Подключаемся и читаем последний контекст…";
    try {
        const initialized = await post(session, {
            id: 1, method: "initialize", params: {
                protocolVersion: "2025-11-25", capabilities: {}, clientInfo: {name: "Inbox", version: "1"}
            }
        });
        session.protocol = initialized?.result?.protocolVersion;
        if (initialized?.id !== 1 || typeof session.protocol !== "string") throw new Error("INITIALIZE_FAILED");
        await post(session, {method: "notifications/initialized"}, session.protocol);
        const data = await call(session, "get_dialog_context", {account, chat, limit});
        session.accountId = data.account_id;
        session.cursor = data.next_after_id;
        appendMessages(data);
        cursorLabel.textContent = "Последний обработанный ID: " + session.cursor;
        status.textContent = "Наблюдение активно. Ожидаем новые события.";
        schedule(session);
    } catch {
        if (active === session) stop("Не удалось начать наблюдение. Проверьте аккаунт, токен и права чтения.");
    }
});

stopButton.addEventListener("click", () => stop("Наблюдение выключено."));
window.addEventListener("pagehide", () => stop("Наблюдение выключено."));
