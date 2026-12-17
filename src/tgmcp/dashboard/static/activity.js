"use strict";

const rows = document.getElementById("audit-rows");
const status = document.getElementById("stream-status");
const events = new EventSource("/dashboard/activity/stream" + location.search);
let next = null;

function refresh() {
    if (next !== null && !rows.contains(document.activeElement)) {
        rows.innerHTML = next;
        next = null;
    }
}

events.onopen = () => { status.textContent = "Последние 50 записей · обновляются"; };
events.onerror = () => { status.textContent = "Последние 50 записей · соединение прервано"; };
events.onmessage = (event) => {
    next = JSON.parse(event.data);
    refresh();
};
rows.addEventListener("focusout", () => setTimeout(refresh, 0));
