"use strict";

document.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-copy]");
    if (!button) return;
    const source = document.getElementById(button.dataset.copy);
    const feedback = button.nextElementSibling;
    try {
        await navigator.clipboard.writeText(source.textContent);
        feedback.textContent = "Скопировано";
    } catch {
        feedback.textContent = "Выделите и скопируйте текст вручную";
    }
});
