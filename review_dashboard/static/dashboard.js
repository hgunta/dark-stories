document.addEventListener("DOMContentLoaded", () => {
  for (const form of document.querySelectorAll("[data-confirm-review]")) {
    form.querySelectorAll('button[type="submit"]').forEach((button) => {
      button.addEventListener("click", (event) => {
        if (button.disabled) return;
        const action = button.value;
        if (action === "reject" && !window.confirm("Reject this mystery and close its private review PR? This will NOT publish it.")) {
          event.preventDefault();
        }
        if (action === "advance" && !window.confirm("Advance this candidate to HUMAN PLAYTESTING only? Its private review PR will close; nothing is published.")) {
          event.preventDefault();
        }
      });
    });
  }
});

// Refresh the authenticated page only, without changing CSP or adding credentials.
document.addEventListener("DOMContentLoaded", () => {
  const toggle = document.getElementById("office-auto-refresh");
  if (!toggle) return;
  const key = "founder-office-auto-refresh";
  try { toggle.checked = sessionStorage.getItem(key) !== "off"; } catch (_) {}
  let last = Date.now();
  toggle.addEventListener("change", () => {
    last = Date.now();
    try { sessionStorage.setItem(key, toggle.checked ? "on" : "off"); } catch (_) {}
  });
  const refresh = () => {
    if (toggle.checked && document.visibilityState === "visible" && Date.now() - last >= 180000) {
      window.location.reload();
    }
  };
  window.setInterval(refresh, 15000);
  document.addEventListener("visibilitychange", refresh);
});
