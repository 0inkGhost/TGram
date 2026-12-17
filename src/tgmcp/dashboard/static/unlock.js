"use strict";

const code = location.hash.slice(1);
if (/^[A-Za-z0-9_-]{43}$/.test(code)) {
  history.replaceState(null, "", "/dashboard/unlock");
  const form = document.querySelector("#unlock-form");
  form.elements.code.value = code;
  document.querySelector("#unlock-state").textContent = "Открываем панель…";
  form.requestSubmit();
}
