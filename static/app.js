(() => {
  // Animate back to the top after a refresh from the previous scroll position.
  window.addEventListener("pageshow", () => {
    const navigation = performance.getEntriesByType("navigation")[0];
    if (navigation?.type === "reload") window.scrollTo({ top: 0, behavior: "smooth" });
  });

  const sizes = { Single: 1, Duo: 2, Trio: 3, Circle: 5 };
  let prices = { Single: 50000, Duo: 80000, Trio: 145000, Circle: 225000 };
  try {
    prices = { ...prices, ...JSON.parse(document.body.dataset.packagePrices || "{}") };
  } catch (_error) {
    // Keep the embedded defaults if an older cached page has malformed price data.
  }
  const money = (value) =>
    new Intl.NumberFormat("id-ID", {
      style: "currency",
      currency: "IDR",
      maximumFractionDigits: 0,
    }).format(value);
  const authModal = document.querySelector("#auth-modal");
  const checkoutModal = document.querySelector("#checkout-modal");
  const paymentModal = document.querySelector("#payment-modal");
  const successModal = document.querySelector("#success-modal");
  const registrationSuccessModal = document.querySelector("#registration-success-modal");
  const guestStarModal = document.querySelector("#guest-star-modal");
  const mainEventModal = document.querySelector("#main-event-modal");
  function confirmDialogExit(dialog) {
    if (dialog === checkoutModal) {
      return window.confirm("Yakin ingin membatalkan pembelian? semua data yang dimasukkan akan hilang");
    }
    if (dialog === paymentModal) {
      return window.confirm("Pembayaran QRIS belum selesai. Yakin ingin keluar dari pembayaran? QRIS masih dapat digunakan sampai batas waktunya habis.");
    }
    return true;
  }
  function closeDialogFromUser(dialog) {
    if (!confirmDialogExit(dialog)) return;
    if (dialog === checkoutModal) document.querySelector("#checkout-form")?.reset();
    dialog.close();
  }
  const navAuth = document.querySelector("#nav-auth");
  const navRegister = document.querySelector("#nav-register");
  const navProfile = document.querySelector("#nav-profile");
  const resendVerificationButton = document.querySelector("#resend-verification");
  let csrfToken = "";
  let account = null;
  let selectedPackage = "Single";
  let pendingCheckoutPackage = null;
  let currentOrder = null;
  let currentCheckoutPayload = null;
  let pollTimer = null;
  let pollInFlight = false;
  let countdownTimer = null;
  let qrisExpiresAt = null;
  let paidFollowupTimer = null;
  let paidFollowupAttempt = 0;
  let voucherDiscount = 0;
  let schoolOptions = [];
  const referralFromUrl = new URLSearchParams(window.location.search).get("ref") || "";

  async function loadSchoolOptions() {
    try {
      const response = await fetch("/api/schools", { credentials: "same-origin" });
      if (!response.ok) return;
      const data = await response.json();
      schoolOptions = Array.isArray(data.schools) ? data.schools : [];
      const list = document.querySelector("#school-options");
      if (!list) return;
      const fragment = document.createDocumentFragment();
      schoolOptions.forEach((school) => {
        const option = document.createElement("option");
        option.value = school;
        fragment.append(option);
      });
      list.replaceChildren(fragment);
    } catch (_) {
      // Manual school entry remains available when the option list cannot load.
    }
  }
  void loadSchoolOptions();

  function resolveSchool(searchValue, customValue) {
    const custom = String(customValue || "").trim();
    if (custom) return custom;
    const search = String(searchValue || "").trim();
    const exactMatch = schoolOptions.find((school) => school.toLocaleLowerCase("id") === search.toLocaleLowerCase("id"));
    if (exactMatch) return exactMatch;
    if (search) return search;
    throw new Error("Pilih sekolah atau tulis nama sekolahmu pada kolom yang tersedia.");
  }

  const csrf = async () => {
    const response = await fetch("/api/auth/csrf", { credentials: "same-origin" });
    const data = await response.json();
    csrfToken = data.csrf_token;
  };
  const api = async (url, body) => {
    try {
      if (!csrfToken) await csrf();
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
        body: JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok)
        throw Object.assign(new Error(data.message || "Belum berhasil. Coba lagi sebentar."), {
          data,
          status: response.status,
        });
      return data;
    } catch (error) {
      if (error instanceof TypeError)
        throw new Error("Koneksi terputus. Periksa internetmu, lalu coba lagi.");
      throw error;
    }
  };
  const message = (element, text, state = "") => {
    window.uiFeedback.showFeedback(element, text, state);
  };
  const showAuth = (tab = "login", resumePackage = null) => {
    pendingCheckoutPackage = resumePackage;
    setAuthTab(tab);
    authModal.showModal();
  };
  const setAuthTab = (tab) => {
    document
      .querySelectorAll("[data-auth-tab]")
      .forEach((button) => button.classList.toggle("is-active", button.dataset.authTab === tab));
    document.querySelector("#login-form").hidden = tab !== "login";
    document.querySelector("#register-form").hidden = tab !== "register";
  };
  const setAccount = (name, role = "") => {
    account = name ? { name, role: String(role || "").toLowerCase() } : null;
    const greeting = document.querySelector("#nav-greeting");
    const greetingName = document.querySelector("#nav-greeting-name");
    greeting.hidden = !account;
    greetingName.textContent = account?.name || "";
    navAuth.hidden = !!account;
    navRegister.hidden = !!account;
    navProfile.hidden = !account;
    let dashboardLink = document.querySelector(".nav-dashboard");
    if (account?.role === "ba" || account?.role === "admin" || account?.role === "dev") {
      if (!dashboardLink) {
        dashboardLink = document.createElement("a");
        dashboardLink.className = "nav-dashboard";
        navProfile.before(dashboardLink);
      }
      const dashboard = account.role === "ba"
        ? { href: "/dashboardBA", label: "Dashboard Brand Ambassador" }
        : { href: "/dashboard-admin", label: "Dashboard Admin" };
      dashboardLink.href = dashboard.href;
      dashboardLink.textContent = dashboard.label;
      dashboardLink.hidden = false;
    } else if (dashboardLink) {
      if (dashboardLink.hasAttribute("data-server-rendered")) {
        dashboardLink.hidden = true;
      } else {
        dashboardLink.remove();
      }
    }
  };
  const formData = (form) =>
    Object.fromEntries([...new FormData(form).entries()].filter(([name]) => name !== "csrf_token"));

  document.querySelector(".menu-toggle").addEventListener("click", (event) => {
    const button = event.currentTarget;
    const open = button.getAttribute("aria-expanded") !== "true";
    button.setAttribute("aria-expanded", String(open));
    document.querySelector(".nav-links").classList.toggle("is-open", open);
  });
  document.querySelectorAll(".nav-links a, .nav-links button").forEach((link) =>
    link.addEventListener("click", () => {
      document.querySelector(".nav-links").classList.remove("is-open");
      document.querySelector(".menu-toggle").setAttribute("aria-expanded", "false");
    }),
  );
  const track = document.querySelector(".story-track");
  if (track) {
    const cards = [...track.querySelectorAll(".story")];
    const dots = [...document.querySelectorAll(".story-pagination button")];
    const setActiveDot = (index) =>
      dots.forEach((dot, dotIndex) => dot.setAttribute("aria-current", String(index === dotIndex)));
    dots.forEach((dot, index) =>
      dot.addEventListener("click", () => {
        const card = cards[index];
        if (!card) return;
        const left = card.getBoundingClientRect().left - track.getBoundingClientRect().left + track.scrollLeft;
        track.scrollTo({ left, behavior: "smooth" });
        setActiveDot(index);
      }),
    );
    let storyScrollFrame = 0;
    track.addEventListener("scroll", () => {
      if (storyScrollFrame) return;
      storyScrollFrame = window.requestAnimationFrame(() => {
        storyScrollFrame = 0;
        const left = track.getBoundingClientRect().left;
        let nearest = 0;
        cards.forEach((card, index) => {
          if (Math.abs(card.getBoundingClientRect().left - left) < Math.abs(cards[nearest].getBoundingClientRect().left - left)) {
            nearest = index;
          }
        });
        setActiveDot(nearest);
      });
    }, { passive: true });
    document
      .querySelector(".story-prev")
      ?.addEventListener("click", () =>
        track.scrollBy({ left: -track.clientWidth, behavior: "smooth" }),
      );
    document
      .querySelector(".story-next")
      ?.addEventListener("click", () =>
        track.scrollBy({ left: track.clientWidth, behavior: "smooth" }),
      );
  }
  document.querySelectorAll(".archive-photo").forEach((item) => {
    item.addEventListener("click", () => {
      const wasActive = item.classList.contains("is-active");
      document.querySelectorAll(".archive-photo").forEach((photo) => {
        const selected = photo === item && !wasActive;
        photo.classList.toggle("is-active", selected);
        photo.classList.toggle("is-collapsed", photo === item && wasActive);
        if (photo !== item) photo.classList.remove("is-collapsed");
        photo.setAttribute("aria-pressed", String(selected));
      });
    });
    item.addEventListener("pointerleave", () => item.classList.remove("is-collapsed"));
    item.addEventListener("blur", () => item.classList.remove("is-collapsed"));
    item.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        item.click();
      }
    });
  });
  const revealTargets = new Set(document.querySelectorAll(".reveal"));
  document.querySelectorAll("main > section").forEach((section) => {
    section.classList.add("section-reveal");
    revealTargets.add(section);
  });
  if ("IntersectionObserver" in window) {
    let lastRevealScrollY = window.scrollY;
    let revealScrollDirection = 0;
    window.addEventListener("scroll", () => {
      const currentScrollY = window.scrollY;
      if (currentScrollY !== lastRevealScrollY) {
        revealScrollDirection = currentScrollY > lastRevealScrollY ? 1 : -1;
        lastRevealScrollY = currentScrollY;
      }
    }, { passive: true });
    const observer = new IntersectionObserver(
      (entries) =>
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            entry.target.classList.add("is-visible");
          } else if (revealScrollDirection < 0) {
            entry.target.classList.remove("is-visible");
          }
        }),
      { threshold: 0.02 },
    );
    [...revealTargets].forEach((item, index) => {
      item.style.setProperty("--reveal-delay", `${(index % 4) * 100}ms`);
      observer.observe(item);
    });
  } else revealTargets.forEach((item) => item.classList.add("is-visible"));

  async function logoutAccount() {
    try {
      await api("/api/auth/logout", {});
      setAccount(null);
      await csrf();
    } catch (error) {
      window.alert(error.message);
    }
  }
  navAuth.addEventListener("click", (event) => {
    event.preventDefault();
    showAuth("login");
  });
  navRegister.addEventListener("click", (event) => {
    event.preventDefault();
    showAuth("register");
  });
  navProfile.addEventListener("click", async (event) => {
    event.preventDefault();
    if (navProfile.getAttribute("aria-busy") === "true") return;
    window.setButtonLoading(navProfile, true, "Keluar...");
    try {
      await logoutAccount();
    } finally {
      window.setButtonLoading(navProfile, false);
    }
  });
  document.querySelectorAll("[data-auth-tab]").forEach((button) =>
    button.addEventListener("click", (event) => {
      event.preventDefault();
      setAuthTab(button.dataset.authTab);
    }),
  );
  document
    .querySelectorAll("[data-close]")
    .forEach((button) =>
      button.addEventListener("click", () => closeDialogFromUser(document.getElementById(button.dataset.close))),
    );
  const mainEventOpen = document.querySelector("#main-event-open");
  const mainEventOverview = document.querySelector("#main-event-overview");
  const mainEventDetail = document.querySelector("#main-event-detail");
  const resetMainEventModal = () => {
    if (!mainEventModal) return;
    mainEventOverview.hidden = false;
    mainEventDetail.hidden = true;
    mainEventDetail.querySelectorAll("[data-event-panel]").forEach((panel) => {
      panel.hidden = true;
    });
  };
  mainEventOpen?.addEventListener("click", () => {
    resetMainEventModal();
    mainEventModal.showModal();
  });
  mainEventModal?.querySelectorAll("[data-event-detail]").forEach((button) => {
    button.addEventListener("click", () => {
      const selected = button.dataset.eventDetail;
      mainEventOverview.hidden = true;
      mainEventDetail.hidden = false;
      mainEventDetail.querySelectorAll("[data-event-panel]").forEach((panel) => {
        panel.hidden = panel.dataset.eventPanel !== selected;
      });
      document.querySelector("#main-event-back").focus();
    });
  });
  document.querySelector("#main-event-back")?.addEventListener("click", () => {
    mainEventOverview.hidden = false;
    mainEventDetail.hidden = true;
  });
  mainEventModal?.addEventListener("close", resetMainEventModal);
  [
    authModal,
    registrationSuccessModal,
    checkoutModal,
    paymentModal,
    successModal,
    guestStarModal,
    mainEventModal,
  ].forEach((dialog) =>
    dialog.addEventListener("click", (event) => {
      if (event.target !== dialog) return;
      closeDialogFromUser(dialog);
    }),
  );
  [checkoutModal, paymentModal].forEach((dialog) => dialog?.addEventListener("cancel", (event) => {
    event.preventDefault();
    closeDialogFromUser(dialog);
  }));

  document.querySelector("#register-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const status = form.querySelector(".form-message");
    const submitButton = form.querySelector(".register-submit");
    if (submitButton.disabled) return;
    const email = form.elements.email.value.trim();
    message(status, "", "");
    window.setButtonLoading(submitButton, true, "Memproses pendaftaran...");
    try {
      const payload = formData(form);
      payload.school = resolveSchool(form.elements.school_search.value, "");
      const result = await api("/api/register", payload);
      await window.uiFeedback.flashButton(submitButton, "Berhasil!", 300);
      message(status, result.message, "success");
      form.reset();
      // Keep the address handy so the user can request another link without
      // retyping it; registration itself never creates a logged-in session.
      document.querySelector("#login-form").elements.email.value = email;
      resendVerificationButton.hidden = false;
      authModal.close();
      registrationSuccessModal.showModal();
    } catch (error) {
      if (error.status === 503 && email) {
        setAuthTab("login");
        const loginForm = document.querySelector("#login-form");
        loginForm.elements.email.value = email;
        resendVerificationButton.hidden = false;
        message(loginForm.querySelector(".form-message"), error.message, "error");
      } else {
        message(status, error.message, "error");
      }
    } finally {
      window.setButtonLoading(submitButton, false);
    }
  });
  document.querySelector("#registration-success-login").addEventListener("click", () => {
    registrationSuccessModal.close();
    showAuth("login");
  });
  document.querySelector("#login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const status = form.querySelector(".form-message");
    const submitButton = form.querySelector('[type="submit"]');
    if (submitButton.disabled) return;
    message(status, "", "");
    window.setButtonLoading(submitButton, true, "Sedang masuk...");
    try {
      const result = await api("/api/login", formData(form));
      await window.uiFeedback.flashButton(submitButton, "Berhasil!", 300);
      setAccount(result.name, result.user?.role);
      resendVerificationButton.hidden = true;
      csrfToken = result.csrf_token;
      authModal.close();
      const packageToResume = pendingCheckoutPackage;
      pendingCheckoutPackage = null;
      if (packageToResume) openCheckout(packageToResume);
    } catch (error) {
      message(status, error.message, "error");
    } finally {
      window.setButtonLoading(submitButton, false);
    }
  });
  document.querySelector("#resend-verification").addEventListener("click", async (event) => {
    const form = document.querySelector("#login-form");
    const status = form.querySelector(".form-message");
    const button = event.currentTarget;
    const email = form.elements.email.value.trim();
    if (button.disabled) return;
    message(status, "", "");
    window.setButtonLoading(button, true, "Mengirim tautan...");
    try {
      if (!email) throw new Error("Isi alamat emailmu dulu, ya.");
      const result = await api("/api/auth/resend-verification", { email });
      await window.uiFeedback.flashButton(button, "Terkirim!", 350);
      message(status, result.message, "success");
    } catch (error) {
      message(status, error.message, "error");
    } finally {
      window.setButtonLoading(button, false);
    }
  });

  function renderParticipants() {
    const people = document.querySelector("#checkout-participants");
    const singleParticipant = sizes[selectedPackage] === 1;
    people.classList.toggle("single-participant", singleParticipant);
    people.innerHTML = Array.from({ length: sizes[selectedPackage] }, (_, index) => {
      const n = index + 1;
      return `
        <fieldset class="participant-card">
          ${singleParticipant ? "" : `<legend>Pendaftar ${n}</legend>`}
          <label>
            Nama lengkap
            <input
              name="name-${n}"
              autocomplete="${n === 1 ? "name" : "off"}"
              required
              maxlength="120"
            />
          </label>
          <label>
              Alamat email peserta
            <input
              name="email-${n}"
              type="email"
              ${n === 1 ? "readonly" : ""}
              required
              maxlength="254"
            />
          </label>
          <label>
            No. WhatsApp
            <input
              name="phone-${n}"
              type="tel"
              autocomplete="${n === 1 ? "tel" : "off"}"
              required
              maxlength="24"
              placeholder="Contoh: 081234567890"
            />
          </label>
        </fieldset>`;
    }).join("");
    document.querySelector("#checkout-total").textContent = money(prices[selectedPackage]);
    document.querySelector("#voucher-code").value = "";
    document.querySelector("#voucher-message").textContent = "";
    document.querySelector("#checkout-message").textContent = "";
    voucherDiscount = 0;
    const voucherRow = document.querySelector(".voucher-row");
    const voucherStatus = document.querySelector("#voucher-message");
    const isBa = account?.role === "ba";
    voucherRow.hidden = isBa;
    message(voucherStatus, isBa ? "Diskon akun BA dihitung otomatis dari misi yang sudah disetujui." : "", isBa ? "success" : "");
  }
  async function openCheckout(packageName) {
    selectedPackage = packageName;
    document.querySelector("#checkout-package-name").textContent = packageName;
    renderParticipants();
    try {
      const currentPrice = await api("/api/vouchers/validate", { package: packageName, code: "" });
      if (Number.isFinite(currentPrice.base_price)) prices[packageName] = currentPrice.base_price;
      document.querySelector("#checkout-total").textContent = money(currentPrice.total);
      if (currentPrice.automatic_discount) message(document.querySelector("#voucher-message"), currentPrice.message, "success");
    } catch (_error) {
      // The order endpoint will still apply the authoritative current price.
    }
    if (referralFromUrl && account?.role !== "ba") document.querySelector("#voucher-code").value = referralFromUrl;
    await hydrateBuyerEmail();
    const buyerEmailField = document.querySelector('[name="email-1"]');
    if (buyerEmailField) buyerEmailField.value = buyerEmail;
    checkoutModal.showModal();
    if (referralFromUrl && account?.role !== "ba") document.querySelector("#apply-voucher").click();
  }
  document.querySelectorAll(".purchase-trigger").forEach((button) =>
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      selectedPackage = button.dataset.package;
      if (!account) {
        showAuth("login", selectedPackage);
        return;
      }
      window.setButtonLoading(button, true, "Menyiapkan formulir...");
      try {
        await openCheckout(selectedPackage);
      } finally {
        window.setButtonLoading(button, false);
      }
    }),
  );

  document.querySelector("#apply-voucher").addEventListener("click", async (event) => {
    const status = document.querySelector("#voucher-message");
    const code = document.querySelector("#voucher-code").value.trim();
    const button = event.currentTarget;
    if (button.disabled) return;
    message(status, "", "");
    window.setButtonLoading(button, true, "Memeriksa kode...");
    try {
      if (!code) {
        voucherDiscount = 0;
        document.querySelector("#checkout-total").textContent = money(prices[selectedPackage]);
        throw new Error("Isi kode vouchernya dulu, ya.");
      }
      const result = await api("/api/vouchers/validate", { package: selectedPackage, code });
      if (Number.isFinite(result.base_price)) prices[selectedPackage] = result.base_price;
      voucherDiscount = result.discount_amount;
      document.querySelector("#checkout-total").textContent = money(result.total);
      if (result.valid) await window.uiFeedback.flashButton(button, "Kode diterapkan!", 350);
      message(status, result.message, result.valid ? "success" : "error");
    } catch (error) {
      message(status, error.message, "error");
    } finally {
      window.setButtonLoading(button, false);
    }
  });

  document.querySelector("#voucher-code").addEventListener("blur", async (event) => {
    if (event.currentTarget.value.trim()) document.querySelector("#apply-voucher").click();
  });

  let buyerEmail = "";
  let buyerSchool = "";
  async function hydrateBuyerEmail() {
    // Read the buyer's account details; the checkout uses the account school for all tickets.
    try {
      const response = await fetch("/api/auth/me", { credentials: "same-origin" });
      const data = await response.json();
      buyerEmail = data.email || "";
      buyerSchool = data.school || "";
    } catch (_) {
      buyerEmail = "";
      buyerSchool = "";
    }
  }
  function renderQrisOrder(result) {
    currentOrder = result.order_id;
    qrisExpiresAt = new Date(result.qris_expires_at);
    document.querySelector("#payment-order-id").textContent = result.order_id;
    document.querySelector("#payment-order-amount").textContent = money(result.amount);
    document.querySelector("#payment-order-status").textContent = "Menunggu pembayaran";
    document.querySelector("#payment-message").textContent = "";
    document.querySelector("#payment-events").hidden = true;
    document.querySelector("#payment-event-list").replaceChildren();
    document.querySelector("#payment-event-note").hidden = true;
    document.querySelector("#qris-skeleton").hidden = true;
    document.querySelector("#payment-qris-image").src = result.qris_image;
    document.querySelector("#payment-qris-image").hidden = false;
    document.querySelector("#payment-instructions").textContent = result.payment_instructions;
    document.querySelector("#qris-payment").hidden = false;
    document.querySelector("#payment-pending-indicator").hidden = false;
    document.querySelector("#recreate-qris").hidden = true;
    if (!paymentModal.open) paymentModal.showModal();
    updateQrisCountdown();
    clearInterval(countdownTimer);
    countdownTimer = setInterval(updateQrisCountdown, 1000);
    window.clearTimeout(pollTimer);
    pollTimer = null;
    scheduleStatusPoll();
  }
  function showQrisLoading() {
    document.querySelector("#payment-order-status").textContent = "Memproses pesanan...";
    document.querySelector("#payment-qris-image").hidden = true;
    document.querySelector("#qris-skeleton").hidden = false;
    document.querySelector("#payment-pending-indicator").hidden = true;
    document.querySelector("#qris-payment").hidden = false;
    if (!paymentModal.open) paymentModal.showModal();
  }
  function hideQrisLoading() {
    document.querySelector("#qris-skeleton").hidden = true;
    document.querySelector("#payment-qris-image").hidden = false;
  }
  function updateQrisCountdown() {
    const seconds = Math.max(0, Math.ceil((qrisExpiresAt - Date.now()) / 1000));
    const minutes = Math.floor(seconds / 60);
    const remainder = seconds % 60;
    document.querySelector("#qris-countdown").textContent =
      `${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
  }
  function participantsFromForm() {
    return Array.from({ length: sizes[selectedPackage] }, (_, index) => {
      const n = index + 1;
      return {
        full_name: document.querySelector(`[name="name-${n}"]`).value.trim(),
        school: buyerSchool,
        email: n === 1 ? buyerEmail : document.querySelector(`[name="email-${n}"]`).value.trim(),
        phone: document.querySelector(`[name="phone-${n}"]`).value.trim(),
      };
    });
  }
  document.querySelector("#checkout-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const status = document.querySelector("#checkout-message");
    const button = form.querySelector('[type="submit"]');
    if (button.disabled) return;
    message(status, "", "");
    window.setButtonLoading(button, true, "Memproses pesanan...");
    showQrisLoading();
    try {
      await hydrateBuyerEmail();
      const payload = {
        package: selectedPackage,
        voucher_code: account?.role === "ba" ? "" : document.querySelector("#voucher-code").value.trim(),
        participants: participantsFromForm(),
      };
      currentCheckoutPayload = payload;
      const result = await api("/api/orders", payload);
      window.clearTimeout(pollTimer);
      window.clearTimeout(paidFollowupTimer);
      pollTimer = null;
      paidFollowupTimer = null;
      paidFollowupAttempt = 0;
      checkoutModal.close();
      if (result.free) {
        hideQrisLoading();
        paymentModal.close();
        currentOrder = result.order_id;
        await window.uiFeedback.flashButton(button, "Tiket gratis dibuat!", 300);
        renderPaidStatus(result);
        successModal.showModal();
        if (!result.sheets_synced || !result.email_sent) {
          paidFollowupAttempt = 0;
          schedulePaidFollowup();
        }
      } else {
        await window.uiFeedback.flashButton(button, "QRIS berhasil dibuat!", 300);
        renderQrisOrder(result);
      }
      if (
        payload.voucher_code &&
        result.voucher_message
      ) {
        // Order creation rejects invalid codes on the server. Any message returned
        // with a created order (including BA-specific wording) confirms acceptance.
        message(document.querySelector("#payment-message"), result.voucher_message, "success");
      }

    } catch (error) {
      if (error.status === 401) {
        paymentModal.close();
        checkoutModal.close();
        showAuth("login", selectedPackage);
      } else {
        hideQrisLoading();
        document.querySelector("#qris-payment").hidden = true;
        paymentModal.close();
        message(status, error.message, "error");
      }
    } finally {
      window.setButtonLoading(button, false);
    }
  });

  document.querySelector("#check-status").addEventListener("click", (event) => {
    const button = event.currentTarget;
    if (button.disabled) return;
    message(document.querySelector("#payment-message"), "", "");
    window.setButtonLoading(button, true, "Mengecek...");
    void pollStatus(true, button);
  });
  document.querySelector("#recreate-qris").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (!currentCheckoutPayload) return;
    if (button.disabled) return;
    message(document.querySelector("#payment-message"), "", "");
    window.setButtonLoading(button, true, "Membuat QRIS...");
    showQrisLoading();
    try {
      const result = await api("/api/orders", currentCheckoutPayload);
      renderQrisOrder(result);
      await window.uiFeedback.flashButton(button, "QRIS berhasil dibuat!", 350);
    } catch (error) {
      hideQrisLoading();
      document.querySelector("#qris-payment").hidden = true;
      document.querySelector("#recreate-qris").hidden = false;
      message(document.querySelector("#payment-message"), error.message, "error");
    } finally {
      window.setButtonLoading(button, false);
    }
  });
  function renderPaidStatus(data) {
    const lead = document.querySelector("#success-modal .modal-lead");
    const messages = [];
    messages.push(data.sheets_synced ? "Data peserta sudah tercatat." : "Pembayaran berhasil dan data peserta sedang kami proses.");
    messages.push(
      data.email_sent
        ? "Kode tiket dan tautan grup WhatsApp sudah dikirim ke email peserta."
        : "Kode tiket dan tautan grup WhatsApp sedang disiapkan untuk dikirim ke email peserta.",
    );
    const overpayment = data.payment?.overpayment_amount || 0;
    if (overpayment > 0) {
      messages.push(
        `Nominal yang diterima kelebihan ${money(overpayment)}. Hubungi Ammar (+62 821-6010-0992) ` +
          "atau Laluna (+62 858-4098-9634) untuk tindak lanjut. ",
      );
    }
    lead.textContent = messages.join(" ");
  }
  function renderPaymentProgress(payment) {
    const status = document.querySelector("#payment-message");
    const eventPanel = document.querySelector("#payment-events");
    const eventList = document.querySelector("#payment-event-list");
    const eventNote = document.querySelector("#payment-event-note");
    const received = payment?.received_amount || 0;
    const remaining = payment?.remaining_amount || 0;
    if (received > 0 && remaining > 0) {
      message(
        status,
        `Pembayaran diterima ${money(received)}. Namun jumlah uang ini belum cukup, tambahkan ${money(remaining)} untuk melunasi pesanan.`,
        "success",
      );
    } else if (!received) {
      message(status, "", "");
    }

    const events = payment?.events || [];
    eventList.replaceChildren();
    eventPanel.hidden = events.length === 0;
    eventNote.hidden = true;
    if (!events.length) return;
    for (const item of events) {
      const row = document.createElement("li");
      const details = document.createElement("span");
      const receivedAt = new Date(item.received_at);
      const timeText = Number.isNaN(receivedAt.getTime())
        ? item.received_at
        : new Intl.DateTimeFormat("id-ID", {
            timeZone: "Asia/Jakarta",
            dateStyle: "medium",
            timeStyle: "medium",
          }).format(receivedAt);
      details.textContent = `${money(item.amount)} - diterima ${timeText}`;
      row.append(details);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "payment-event-claim";
      if (item.ambiguous) {
        button.textContent = "Perlu pemeriksaan panitia";
        button.disabled = true;
        eventNote.hidden = false;
        eventNote.textContent =
          "Notifikasi dengan nominal dan waktu yang sama tidak bisa dibedakan dengan aman. Hubungi panitia sebelum melanjutkan.";
      } else {
        button.textContent = "Ini pembayaran saya";
        button.addEventListener("click", async () => {
          const excess = item.amount > remaining ? item.amount - remaining : 0;
          const confirmation = excess
            ? `Pastikan transaksi ${money(item.amount)} ini milikmu. Pesanan akan dilunasi dan kelebihan ${money(excess)} dicatat untuk ditindaklanjuti. Lanjutkan?`
            : `Pastikan transaksi ${money(item.amount)} ini milikmu dan cocok dengan bukti transfermu. Kaitkan ke pesanan ini?`;
          if (!window.confirm(confirmation)) return;
          button.disabled = true;
          try {
            const result = await api(`/api/orders/${encodeURIComponent(currentOrder)}/claim-payment`, {
              event_id: item.id,
            });
            if (result.status === "PARTIAL") {
              message(status, result.message, "success");
              if (result.qris_image) {
                document.querySelector("#payment-qris-image").src = result.qris_image;
                document.querySelector("#payment-qris-image").hidden = false;
                document.querySelector("#payment-instructions").textContent =
                  "Pindai QRIS baru untuk membayar sisa tagihan yang tertera.";
              } else if (result.qris_mode === "static") {
                document.querySelector("#payment-instructions").textContent =
                  `Pindai QRIS statis ini, lalu masukkan nominal sisa ${money(result.remaining_amount)}.`;
              } else {
                document.querySelector("#payment-qris-image").hidden = true;
                document.querySelector("#payment-instructions").textContent =
                  "QRIS untuk sisa pembayaran belum dapat dibuat. Hubungi Ammar (+62 821-6010-0992) atau Laluna (+62 858-4098-9634).";
              }
              if (result.qris_expires_at) {
                qrisExpiresAt = new Date(result.qris_expires_at);
                updateQrisCountdown();
              }
            }
            await pollStatus(true);
          } catch (error) {
            message(status, error.message, "error");
            button.disabled = false;
          }
        });
      }
      row.append(button);
      eventList.append(row);
    }
  }
  async function retryPaidFollowups() {
    if (!currentOrder || !account) return;
    paidFollowupTimer = null;
    try {
      const response = await fetch(`/api/orders/${encodeURIComponent(currentOrder)}`, {
        credentials: "same-origin",
      });
      const data = await response.json();
      if (!response.ok || data.order?.status !== "PAID") return;
      renderPaidStatus(data);
      if (data.sheets_synced && data.email_sent) {
        paidFollowupAttempt = 0;
      } else {
        schedulePaidFollowup();
      }
    } catch (_error) {
      // Keep retrying while the paid order's email or Sheets delivery is pending.
      schedulePaidFollowup();
    }
  }
  function schedulePaidFollowup() {
    if (!currentOrder || !account || paidFollowupTimer) return;
    const delays = [10000, 30000, 60000, 120000];
    const delay = delays[Math.min(paidFollowupAttempt, delays.length - 1)];
    paidFollowupAttempt += 1;
    paidFollowupTimer = window.setTimeout(
      retryPaidFollowups,
      delay + Math.random() * delay * 0.2,
    );
  }
  function scheduleStatusPoll() {
    if (!currentOrder || !paymentModal.open || pollTimer || pollInFlight) return;
    pollTimer = window.setTimeout(() => {
      pollTimer = null;
      pollStatus();
    }, 3000);
  }
  async function pollStatus(showError = false, actionButton = null) {
    if (!currentOrder || !account || pollInFlight) {
      if (actionButton) window.setButtonLoading(actionButton, false);
      return;
    }
    window.clearTimeout(pollTimer);
    pollTimer = null;
    pollInFlight = true;
    let shouldReschedule = false;
    try {
      const response = await fetch(`/api/orders/${encodeURIComponent(currentOrder)}/status`, {
        credentials: "same-origin",
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.message || "Status pembayaran belum bisa diperiksa.");
      const order = data.order;
      renderPaymentProgress(data.payment);
      const statusLabels = {
        PENDING: "Menunggu pembayaran",
        PARTIAL: "Pembayaran diterima, belum lunas",
        PAID: "Pembayaran berhasil",
        EXPIRED: "Waktu pembayaran habis",
        CANCELLED: "Pembayaran dibatalkan",
        DENIED: "Pembayaran ditolak",
        FAILED: "Pembayaran gagal",
      };
      document.querySelector("#payment-order-status").textContent =
        statusLabels[order.status] || "Status sedang diperbarui";
      document.querySelector("#payment-pending-indicator").hidden =
        !["PENDING", "PARTIAL"].includes(order.status);
      if (order.status === "PAID") {
        window.clearTimeout(pollTimer);
        pollTimer = null;
        paymentModal.close();
        renderPaidStatus(data);
        successModal.showModal();
        if (!data.sheets_synced || !data.email_sent) {
          paidFollowupAttempt = 0;
          schedulePaidFollowup();
        }
        return;
      }
      if (["EXPIRED", "CANCELLED", "DENIED", "FAILED"].includes(order.status)) {
        document.querySelector("#payment-order-status").textContent =
          statusLabels[order.status] || "Status sedang diperbarui";
        window.clearTimeout(pollTimer);
        pollTimer = null;
        if (order.status === "EXPIRED") {
          document.querySelector("#qris-payment").hidden = true;
          if ((data.payment?.received_amount || 0) > 0) {
            document.querySelector("#recreate-qris").hidden = true;
            message(
              document.querySelector("#payment-message"),
              "Sebagian pembayaran sudah tercatat, tetapi waktunya habis. Hubungi Ammar (+62 821-6010-0992) atau Laluna (+62 858-4098-9634) sebelum membuat pesanan baru.",
              "error",
            );
          } else {
            document.querySelector("#recreate-qris").hidden = false;
          }
        }
        document.querySelector("#payment-pending-indicator").hidden = true;
      } else {
        shouldReschedule = true;
      }
    } catch (error) {
      shouldReschedule = true;
      if (showError) {
        const friendlyError =
          error instanceof TypeError
            ? "Koneksi terputus. Periksa internetmu, lalu coba cek pembayaran lagi."
            : error.message;
        message(document.querySelector("#payment-message"), friendlyError, "error");
      }
    } finally {
      pollInFlight = false;
      if (actionButton) window.setButtonLoading(actionButton, false);
      if (shouldReschedule) scheduleStatusPoll();
    }
  }
  paymentModal.addEventListener("close", () => {
    window.clearTimeout(pollTimer);
    pollTimer = null;
    window.clearInterval(countdownTimer);
    countdownTimer = null;
  });
  function escapeHtml(value) {
    const element = document.createElement("span");
    element.textContent = value || "";
    return element.innerHTML;
  }
  pendingCheckoutPackage = document.body.dataset.pendingPackage || null;
  if (document.body.dataset.authView) {
    setAuthTab(document.body.dataset.authView);
    if (authModal.open) authModal.close();
    authModal.showModal();
  } else if (!pendingCheckoutPackage && guestStarModal) {
    window.setTimeout(() => {
      if (document.querySelector("dialog[open]")) return;
      guestStarModal.showModal();
    }, 450);
  }

  csrf()
    .then(async () => {
      const response = await fetch("/api/auth/me", { credentials: "same-origin" });
      const data = await response.json();
      if (data.authenticated) setAccount(data.name, data.role);
    })
    .catch(() => {});
})();
