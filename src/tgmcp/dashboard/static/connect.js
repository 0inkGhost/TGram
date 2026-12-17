"use strict";

const form = document.getElementById("mcp-check");
const status = document.getElementById("connect-status");
let checking = false;

async function check(token, button, feedback) {
    if (checking) return;
    if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
        feedback.textContent = "Проверьте токен";
        return;
    }
    checking = true;
    button.disabled = true;
    feedback.textContent = "Проверяем…";
    const start = performance.now();
    const post = (message, protocol) => fetch("/mcp", {
        method: "POST",
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(5000),
        headers: {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            ...(protocol ? {"MCP-Protocol-Version": protocol} : {})
        },
        body: JSON.stringify({jsonrpc: "2.0", ...message})
    });
    try {
        const response = await post({
            id: 1, method: "initialize", params: {
                protocolVersion: "2025-11-25", capabilities: {},
                clientInfo: {name: "Dashboard", version: "1"}
            }
        });
        const body = response.ok ? await response.json() : null;
        const protocol = body?.result?.protocolVersion;
        if (body?.id !== 1 || !body?.result?.serverInfo || typeof protocol !== "string") {
            feedback.textContent = response.status === 401 || response.status === 403
                ? "Токен не принят или доступ заблокирован" : "Сервер отклонил подключение";
            return;
        }
        const initialized = await post({method: "notifications/initialized"}, protocol);
        if (!initialized.ok) throw new Error("Initialization rejected");
        const listing = await post({id: 2, method: "tools/list"}, protocol);
        const result = listing.ok ? await listing.json() : null;
        if (result?.id !== 2 || !Array.isArray(result?.result?.tools) || !result.result.tools.length) {
            feedback.textContent = "MCP отвечает, но список инструментов недоступен";
            return;
        }
        feedback.textContent = `Соединение установлено · инструментов: ${result.result.tools.length} · ${Math.round(performance.now() - start)} мс`;
    } catch {
        feedback.textContent = "Не удалось завершить проверку MCP";
    } finally {
        checking = false;
        button.disabled = false;
    }
}

form.addEventListener("submit", (event) => {
    event.preventDefault();
    const field = form.querySelector("input");
    const token = field.value;
    field.value = "";
    check(token, form.querySelector("button"), status);
});

document.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-test-issued]");
    if (!button) return;
    const token = document.getElementById("issued-token")?.textContent || "";
    check(token, button, button.nextElementSibling);
});
