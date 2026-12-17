"use strict";

const details = document.getElementById("enrollment-state");
async function poll() {
    try {
        const response = await fetch("/dashboard/accounts/enroll/state", {cache: "no-store"});
        if (!response.ok || (await response.text()) !== details.dataset.state) {
            location.reload();
            return;
        }
    } catch {
        // Retry a transient localhost failure.
    }
    setTimeout(poll, 900);
}
setTimeout(poll, 750);
