// A reader may already be halfway through the copy. Leave the article, its
// pictures and the focused link alone until the reader asks for the update.
async function checkArticle(panel) {
  const status = panel.querySelector("[role=status]");
  const link = panel.querySelector("a");
  const controller = new AbortController();
  const { signal } = controller;
  window.addEventListener("pagehide", () => controller.abort(), { once: true });
  for (const delay of [2, 3, 5, 8, 13, 21]) {
    await new Promise((resolve) => setTimeout(resolve, delay * 1000));
    if (signal.aborted) return;
    try {
      const response = await fetch(panel.dataset.article, {
        signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
        cache: "no-store",
      });
      if ([408, 429].includes(response.status) || response.status >= 500)
        continue;
      if (!response.ok) break;
      const update = await response.json();
      if (signal.aborted) return;
      if (update.waiting) {
        status.textContent = update.waiting + "…";
        continue;
      }
      status.textContent = update.notice || "Article ready.";
      link.textContent = update.summary
        ? "Read summary"
        : "Open updated article";
      if (update.summary) link.hash = "summary";
      panel.removeAttribute("data-article");
      return;
    } catch {
      // A dropped connection or a timeout can recover within the same six tries.
      if (signal.aborted) return;
    }
  }
  status.textContent = "The article may still be updating.";
}

function checkPendingArticle() {
  const panel = document.querySelector("[data-article]");
  if (panel) checkArticle(panel);
}

checkPendingArticle();
window.addEventListener("pageshow", (event) => {
  // A page restored from the back-forward cache keeps its aborted controller.
  if (event.persisted) checkPendingArticle();
});
