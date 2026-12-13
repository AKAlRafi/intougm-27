(() => {
  const updateDiscountProgress = (data) => {
    const track = document.querySelector(".ba-discount-track");
    if (!Number.isFinite(Number(data.progress_fill))) return;
    const progress = Math.max(0, Math.min(100, Number(data.progress_fill)));
    if (track) {
      track.dataset.currentProgress = String(progress);
      track.setAttribute("aria-valuenow", String(progress));
      const fill = track.querySelector(".progress-fill");
      if (fill) fill.style.width = `${progress}%`;
    }
    const progressCaption = document.querySelector("[data-progress-caption]");
    const discount = document.querySelector("[data-current-discount]");
    if (progressCaption) progressCaption.textContent = `${progress}%`;
    if (discount) discount.textContent = `${data.discount_percent}%`;
    const approved = document.querySelector("[data-approved-missions]");
    if (approved) approved.textContent = String(data.approved_missions);
    const questCount = document.querySelector(".quest-count");
    if (questCount) {
      const visibleMissions = [...document.querySelectorAll(".mission-item")];
      const visibleApproved = visibleMissions.filter((item) =>
        item.querySelector(".mission-status")?.classList.contains("approved"),
      ).length;
      questCount.textContent = `${visibleApproved}/${visibleMissions.length} quest dikerjakan`;
    }
    document.querySelectorAll(".ba-stage-breakdown [data-stage]").forEach((row) => {
      const state = data.stages?.[row.dataset.stage];
      if (!state) return;
      const count = Number(state.approved) || 0;
      const total = Number(state.total) || 0;
      const weight = Number(row.dataset.stageWeight) || 0;
      const contribution = total ? Math.floor(weight * count / total) : 0;
      row.dataset.stageApproved = String(count);
      row.dataset.stageTotal = String(total);
      const stageCount = row.querySelector("[data-stage-count]");
      const stageContribution = row.querySelector("[data-stage-contribution]");
      if (stageCount) stageCount.textContent = `${count}/${total} quest dikerjakan`;
      if (stageContribution) stageContribution.textContent = `+${contribution}% progres · +${Math.floor(contribution / 2)}% diskon`;
    });

    const ticketProgress = Math.max(0, Math.min(100, Number(data.free_ticket_progress) || 0));
    const ticketTrack = document.querySelector(".ba-ticket-track");
    if (ticketTrack) {
      ticketTrack.setAttribute("aria-valuenow", String(ticketProgress));
      const fill = ticketTrack.querySelector(".progress-fill");
      if (fill) fill.style.width = `${ticketProgress}%`;
    }
    const ticketBadge = document.querySelector("[data-free-ticket-progress]");
    if (ticketBadge) ticketBadge.textContent = `${ticketProgress}%`;
    const ticketCaption = document.querySelector("[data-free-ticket-caption]");
    if (ticketCaption) {
      ticketCaption.textContent = ticketProgress >= 100
        ? "Semua Stage selesai. Tiket gratis berhasil dibuka."
        : ticketProgress >= 66
          ? "Stage 1 dan Stage 2 selesai. Selesaikan semua quest Stage 3 sebelum tenggat untuk membuka tiket gratis."
          : ticketProgress >= 33
            ? "Stage 1 selesai. Selesaikan semua quest Stage 2 sebelum tenggat untuk melanjutkan progres tiket gratis."
            : "Selesaikan semua quest Stage 1 sebelum tenggat untuk membuka progres tiket gratis sebesar 33%.";
    }

    document.querySelectorAll("[data-auto-referral-stage]").forEach((mission) => {
      const stage = mission.dataset.autoReferralStage;
      const count = Math.max(0, Number(data.referral_counts?.[stage]) || 0);
      const target = Math.max(0, Number(data.referral_targets?.[stage]) || 0);
      const progress = target ? Math.min(100, Math.floor(count * 100 / target)) : 0;
      const completed = target > 0 && count >= target;
      const countLabel = mission.querySelector("[data-referral-count]");
      const targetLabel = mission.querySelector("[data-referral-target]");
      const track = mission.querySelector(".mission-referral-track");
      if (countLabel) countLabel.textContent = String(count);
      if (targetLabel) targetLabel.textContent = String(target);
      if (track) {
        track.setAttribute("aria-valuenow", String(progress));
        const fill = track.querySelector(".progress-fill");
        if (fill) fill.style.width = `${progress}%`;
      }
      const card = mission.closest(".mission-item");
      const status = card?.querySelector(".mission-status");
      if (status) {
        status.className = `mission-status ${completed ? "approved" : "pending"}`;
        status.textContent = completed ? "Selesai otomatis" : "Menunggu pembayaran via kode BA";
      }
    });
  };

  if (document.querySelector("[data-ba-progress-poll='true']")) {
    const refreshProgress = async () => {
      try {
        const response = await fetch("/api/ba/discount-progress", { credentials: "same-origin" });
        if (response.ok) updateDiscountProgress(await response.json());
      } catch (_) {
        // The server-rendered progress remains available if a refresh fails.
      }
    };
    window.setInterval(refreshProgress, 10000);
  }

  const showFeedback = (card, text, category) => {
    let feedback = card.querySelector(".mission-action-feedback");
    if (!feedback) {
      feedback = document.createElement("p");
      feedback.className = "mission-action-feedback";
      feedback.setAttribute("role", "status");
      feedback.setAttribute("aria-live", "polite");
      card.append(feedback);
    }
    if (window.uiFeedback) {
      window.uiFeedback.showFeedback(feedback, text, category || "info");
    } else {
      feedback.textContent = text;
      feedback.dataset.state = category || "info";
    }
  };

  const submitMissionForm = async (form, submitter) => {
    const card = form.closest(".mission-item");
    const buttons = [...form.querySelectorAll('button[type="submit"], button:not([type])')];
    const data = new FormData(form);
    if (submitter?.name) data.set(submitter.name, submitter.value);

    if (window.uiFeedback) window.uiFeedback.showFeedback(card.querySelector(".mission-action-feedback"), "", "");
    buttons.forEach((button) => window.setButtonLoading(button, true, form.matches(".evidence-form") ? "Mengirim bukti..." : "Menyimpan pemeriksaan..."));
    showFeedback(card, form.matches(".evidence-form") ? "Mengirim bukti…" : "Menyimpan pemeriksaan…", "info");

    try {
      const response = await fetch(form.action, {
        method: form.method || "POST",
        body: data,
        credentials: "same-origin",
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok || !result.ok) {
        throw new Error(result.message || "Perubahan belum berhasil. Coba lagi.");
      }

      if (form.matches(".evidence-form")) {
        const status = card.querySelector(".mission-status");
        status.className = "mission-status pending";
        status.textContent = "Menunggu pemeriksaan";
        const link = document.createElement("a");
        link.className = "evidence-link";
        link.href = result.evidence_url;
        link.target = "_blank";
        link.rel = "noreferrer";
        link.textContent = "Lihat bukti yang dikirim ↗";
        form.before(link);
        form.remove();
      } else {
        const approved = data.get("decision") === "APPROVED";
        const status = card.querySelector(".mission-status");
        status.className = `mission-status ${approved ? "approved" : "rejected"}`;
        status.textContent = approved ? "Disetujui" : "Perlu diperbaiki";
        updateDiscountProgress(result);
        const count = document.querySelector(".quest-count");
        if (count) {
          const cards = [...document.querySelectorAll(".mission-item")];
          const approvedCount = cards.filter((item) =>
            item.querySelector(".mission-status")?.classList.contains("approved"),
          ).length;
          count.textContent = `${approvedCount}/${cards.length} quest dikerjakan`;
        }
        const note = form.querySelector('[name="review_note"]')?.value.trim();
        if (note) {
          const noteElement = document.createElement("p");
          noteElement.className = "review-note";
          const label = document.createElement("b");
          label.textContent = "Catatan admin: ";
          noteElement.append(label, document.createTextNode(note));
          form.before(noteElement);
        }
        form.remove();
      }
      showFeedback(card, result.message, result.category);
      return true;
    } catch (error) {
      showFeedback(card, error.message || "Koneksi gagal. Periksa jaringan lalu coba lagi.", "error");
      return false;
    } finally {
      buttons.forEach((button) => window.setButtonLoading(button, false));
    }
  };

  document.querySelectorAll(".evidence-form, .review-form").forEach((form) => {
    form.dataset.uiAsync = "";
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      void submitMissionForm(form, event.submitter);
    });
  });

})();
