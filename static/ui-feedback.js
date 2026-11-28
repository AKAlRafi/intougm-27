(() => {
  const originals = new WeakMap();
  const feedbackTimers = new WeakMap();

  function setButtonLoading(button, isLoading, loadingText = "Memproses…") {
    if (!button) return;
    if (isLoading) {
      if (button.getAttribute("aria-busy") === "true") return;
      originals.set(button, button.innerHTML);
      button.disabled = true;
      button.classList.add("ui-button-loading");
      button.setAttribute("aria-busy", "true");
      button.innerHTML = `<span class="ui-loading-content"><span class="loading-spinner" aria-hidden="true"></span><span>${escapeHtml(loadingText)}</span></span>`;
      clearNearbyFeedback(button.form || button.closest("form"));
      return;
    }
    button.disabled = false;
    button.classList.remove("ui-button-loading");
    button.removeAttribute("aria-busy");
    if (originals.has(button)) {
      button.innerHTML = originals.get(button);
      originals.delete(button);
    }
  }

  function flashButton(button, text = "Berhasil!", duration = 350) {
    if (!button) return Promise.resolve();
    const original = originals.get(button) ?? button.innerHTML;
    button.disabled = true;
    button.classList.remove("ui-button-loading");
    button.classList.add("ui-button-success");
    button.setAttribute("aria-busy", "true");
    button.innerHTML = `<span class="ui-loading-content">✓ <span>${escapeHtml(text)}</span></span>`;
    return new Promise((resolve) => window.setTimeout(() => {
      button.disabled = false;
      button.classList.remove("ui-button-success");
      button.removeAttribute("aria-busy");
      button.innerHTML = original;
      originals.delete(button);
      resolve();
    }, duration));
  }

  function showFeedback(element, text, state = "", delay = state === "error" ? 280 : 0) {
    if (!element) return;
    const oldTimer = feedbackTimers.get(element);
    if (oldTimer) window.clearTimeout(oldTimer);
    element.textContent = "";
    element.dataset.state = "";
    element.classList.remove("ui-feedback-enter");
    if (!text) return;
    const display = () => {
      element.textContent = text;
      element.dataset.state = state;
      element.classList.remove("ui-feedback-enter");
      void element.offsetWidth;
      element.classList.add("ui-feedback-enter");
      feedbackTimers.delete(element);
    };
    if (delay > 0) feedbackTimers.set(element, window.setTimeout(display, delay));
    else display();
  }

  function clearNearbyFeedback(form) {
    if (!form) return;
    form.querySelectorAll(".form-message, [role='status'], .mission-action-feedback").forEach((item) => {
      showFeedback(item, "", "");
    });
  }

  function escapeHtml(value) {
    const span = document.createElement("span");
    span.textContent = value;
    return span.innerHTML;
  }

  window.uiFeedback = { setButtonLoading, flashButton, showFeedback, clearNearbyFeedback };
  window.setButtonLoading = setButtonLoading;

  // Plain POST forms keep their normal server flow but immediately acknowledge submission.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.matches("[data-ui-async], [method='dialog']")) return;
    const button = event.submitter || form.querySelector("button[type='submit'], button:not([type])");
    if (!button || button.disabled) return;
    const label = button.dataset.loadingText || "Menyimpan…";
    setButtonLoading(button, true, label);
  }, true);

  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : event.target.parentElement;
    const button = target?.closest("button[type='submit'], button:not([type])");
    const form = button?.form;
    if (form && !form.matches("[method='dialog']")) clearNearbyFeedback(form);
  }, true);

  window.addEventListener("pageshow", () => {
    document.querySelectorAll("[aria-busy='true']").forEach((button) => setButtonLoading(button, false));
  });
})();
