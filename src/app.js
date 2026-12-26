(() => {
  const prefersReducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches ?? false;
  const storageKey = "coin.pending-categories.v1";
  const excludedStorageKey = "coin.excluded-categories.v1";
  const activeDetailsAnims = new WeakMap();
  let navAbortController = null;
  let bankSyncPollTimer = 0;

  const readPending = () => {
    try { return JSON.parse(sessionStorage.getItem(storageKey) || "{}"); }
    catch (_) { return {}; }
  };
  const writePending = (data) => {
    try { sessionStorage.setItem(storageKey, JSON.stringify(data)); }
    catch (_) { /* The save action still works when browser storage is unavailable. */ }
  };
  const pending = readPending();

  const encodeControls = (form, extra = {}) => {
    const pairs = [];
    form.querySelectorAll("input[name], select[name], textarea[name]").forEach((control) => {
      if (control.disabled || !control.name) return;
      if (control instanceof HTMLSelectElement && control.multiple) {
        Array.from(control.selectedOptions).forEach((option) => pairs.push([control.name, option.value]));
      } else if (control.type !== "submit" && control.type !== "button") {
        pairs.push([control.name, control.value]);
      }
    });
    Object.keys(extra).forEach((key) => pairs.push([key, extra[key]]));
    return pairs.map(([key, value]) => `${encodeURIComponent(key)}=${encodeURIComponent(value)}`).join("&");
  };

  const applyCategoryColor = (select) => {
    const color = select.selectedOptions[0]?.dataset.color;
    if (color) select.style.setProperty("--category-select-color", color);
    else select.style.removeProperty("--category-select-color");
  };

  const selectedGroupCategory = (form) => {
    const select = form.querySelector("select[name='category_id']");
    return select?.value || form.dataset.predictedCategory ||
      form.querySelector("[data-group-action='accept']")?.dataset.predictedCategory || "";
  };

  function updateReviewCount(change) {
    const counter = document.querySelector("#review-count[data-pending-count]");
    if (!counter) return;
    const count = Math.max(0, Number(counter.dataset.pendingCount || 0) + change);
    counter.dataset.pendingCount = String(count);
    const suffix = counter.dataset.suffix || "";
    counter.textContent = `/${count} waiting${suffix}`;
  }

  const clearBankSyncPoll = () => {
    if (bankSyncPollTimer) {
      window.clearTimeout(bankSyncPollTimer);
      bankSyncPollTimer = 0;
    }
  };

  const mainNav = document.querySelector("[data-main-nav]");
  const navIndicator = mainNav?.querySelector("[data-nav-indicator]");
  const rectFor = (link) => ({ left: link.offsetLeft, width: link.offsetWidth });
  const placeIndicator = (link, animate) => {
    if (!mainNav || !navIndicator || !link) return;
    const rect = rectFor(link);
    navIndicator.classList.toggle("is-animated", Boolean(animate && !prefersReducedMotion));
    navIndicator.style.width = `${rect.width}px`;
    navIndicator.style.transform = `translateX(${rect.left}px)`;
    mainNav.classList.add("has-indicator");
    navIndicator.classList.add("is-ready");
  };

  const navLinkForPath = (pathname) => {
    if (!mainNav) return null;
    let targetPath = pathname;
    if (pathname === "/training" || pathname === "/model-errors" || pathname === "/evaluate") {
      targetPath = "/tools";
    }
    return Array.from(mainNav.querySelectorAll(".navlink")).find(
      (link) => new URL(link.href, location.origin).pathname === targetPath
    ) || mainNav.querySelector(".navlink");
  };

  const setActiveNav = (link, animate) => {
    if (!mainNav || !link) return;
    mainNav.querySelectorAll(".navlink").forEach((el) => el.classList.toggle("active", el === link));
    placeIndicator(link, animate);
  };

  if (mainNav && navIndicator) {
    const initialActive = mainNav.querySelector(".navlink.active");
    if (initialActive) placeIndicator(initialActive, false);
    window.addEventListener("resize", () => {
      const current = mainNav.querySelector(".navlink.active");
      if (current) placeIndicator(current, false);
    });
  }

  const navigateTo = async (rawUrl, { push = true } = {}) => {
    const targetUrl = new URL(rawUrl, location.href);
    if (targetUrl.origin !== location.origin) {
      window.location.href = targetUrl.href;
      return;
    }

    const currentMain = document.querySelector("main.main");
    if (!currentMain) {
      window.location.href = targetUrl.href;
      return;
    }

    const prevPathname = location.pathname;
    const nextNavLink = navLinkForPath(targetUrl.pathname);
    if (nextNavLink) setActiveNav(nextNavLink, true);

    if (navAbortController) navAbortController.abort();
    const controller = new AbortController();
    navAbortController = controller;
    clearBankSyncPoll();
    const swapDimTimer = window.setTimeout(() => {
      if (navAbortController === controller) currentMain.classList.add("is-swapping");
    }, 120);

    try {
      const response = await fetch(targetUrl.href, {
        headers: { "Accept": "text/html" },
        signal: controller.signal,
      });
      window.clearTimeout(swapDimTimer);
      if (!response.ok) {
        window.location.href = targetUrl.href;
        return;
      }
      const html = await response.text();
      if (navAbortController !== controller) return;

      const doc = new DOMParser().parseFromString(html, "text/html");
      const nextMain = doc.querySelector("main.main");
      if (!nextMain) {
        window.location.href = targetUrl.href;
        return;
      }

      document.title = doc.title;
      currentMain.innerHTML = nextMain.innerHTML;

      const nextStatus = doc.querySelector(".mast-status");
      const currentStatus = document.querySelector(".mast-status");
      if (nextStatus && currentStatus) currentStatus.innerHTML = nextStatus.innerHTML;

      const docActive = doc.querySelector("[data-main-nav] .navlink.active");
      if (docActive && mainNav) {
        const docPath = new URL(docActive.getAttribute("href") || "/", location.origin).pathname;
        const matched = navLinkForPath(docPath);
        if (matched) setActiveNav(matched, true);
      }

      if (push) history.pushState({}, "", targetUrl.href);
      if (prevPathname !== targetUrl.pathname) window.scrollTo(0, 0);

      initPage(currentMain);
      requestAnimationFrame(() => {
        if (navAbortController === controller) {
          currentMain.classList.remove("is-swapping");
          navAbortController = null;
        }
      });
    } catch (error) {
      window.clearTimeout(swapDimTimer);
      if (error?.name === "AbortError") return;
      currentMain.classList.remove("is-swapping");
      window.location.href = targetUrl.href;
    }
  };

  window.addEventListener("popstate", () => {
    void navigateTo(location.href, { push: false });
  });

  document.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const clicked = event.target instanceof Element ? event.target : event.target?.parentElement;
    const link = clicked?.closest(".mast nav .navlink, .mast .brand, .segmented a.seg, .range-picker a.range-arrow, a[data-spa-link]");
    if (!link || link.target || link.hasAttribute("download")) return;
    const href = link.getAttribute("href");
    if (!href) return;
    event.preventDefault();
    const targetUrl = new URL(href, location.href);
    if (targetUrl.href === location.href) return;
    void navigateTo(targetUrl.href, { push: true });
  });

  const loadCategoryTransactions = async (details) => {
    const container = details.querySelector("[data-category-transactions]");
    if (!container || container.dataset.loaded === "true") return;
    if (container._loadPromise) {
      await container._loadPromise;
      return;
    }
    const loadDelayTimer = window.setTimeout(() => details.classList.add("is-loading"), 60);
    const query = `category_id=${encodeURIComponent(details.dataset.categoryId)}&period=${encodeURIComponent(details.dataset.period)}&date=${encodeURIComponent(details.dataset.date)}`;
    container._loadPromise = (async () => {
      try {
        const response = await fetch(`/category-transactions?${query}`, { headers: { "Accept": "text/html" } });
        const fragment = await response.text();
        if (!response.ok) throw new Error("Could not load category transactions");
        container.innerHTML = fragment;
        container.dataset.loaded = "true";
      } catch (error) {
        container.textContent = error.message;
        container.dataset.loaded = "false";
      } finally {
        window.clearTimeout(loadDelayTimer);
        details.classList.remove("is-loading");
        delete container._loadPromise;
      }
    })();
    await container._loadPromise;
  };

  const animateDetails = (details, summary, opening) => {
    const previous = activeDetailsAnims.get(details);
    if (previous) {
      previous.cancel();
      activeDetailsAnims.delete(details);
    }

    const startHeight = details.offsetHeight;
    details.style.overflow = "hidden";
    if (!opening) {
      const endHeight = summary.offsetHeight;
      const anim = details.animate(
        { height: [`${startHeight}px`, `${endHeight}px`] },
        { duration: 200, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
      );
      activeDetailsAnims.set(details, anim);
      anim.onfinish = () => {
        if (activeDetailsAnims.get(details) !== anim) return;
        activeDetailsAnims.delete(details);
        details.open = false;
        details.style.height = "";
        details.style.overflow = "";
      };
      anim.oncancel = () => {
        if (activeDetailsAnims.get(details) === anim) activeDetailsAnims.delete(details);
      };
    } else {
      details.style.height = `${startHeight}px`;
      details.open = true;
      const endHeight = details.scrollHeight;
      const duration = Math.min(280, Math.max(190, Math.round(140 + endHeight * 0.22)));
      const anim = details.animate(
        { height: [`${startHeight}px`, `${endHeight}px`] },
        { duration, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
      );
      activeDetailsAnims.set(details, anim);
      anim.onfinish = () => {
        if (activeDetailsAnims.get(details) !== anim) return;
        activeDetailsAnims.delete(details);
        details.style.height = "";
        details.style.overflow = "";
      };
      anim.oncancel = () => {
        if (activeDetailsAnims.get(details) === anim) activeDetailsAnims.delete(details);
      };
    }
  };

  const appendRecentDecision = (decision) => {
    const body = document.querySelector("#recent-decisions");
    if (!body) return;
    body.querySelector(".no-decisions")?.remove();
    const row = document.createElement("tr");
    row.dataset.decisionRow = decision.decision_id;
    const when = new Date().toLocaleString();
    const amount = decision.amount_pence == null ? "—" : (decision.amount_pence / 100).toFixed(2);
    [when, decision.date || "—", decision.description || "", amount,
      `${decision.previous_category} → ${decision.chosen_category}`].forEach((value) => {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.appendChild(cell);
    });
    const action = document.createElement("td");
    const form = document.createElement("form");
    form.method = "post";
    form.action = "/undo-error-decision";
    form.dataset.undoForm = "";
    const hidden = document.createElement("input");
    hidden.type = "hidden";
    hidden.name = "decision_id";
    hidden.value = decision.decision_id;
    const button = document.createElement("button");
    button.type = "submit";
    button.className = "button";
    button.textContent = "Undo";
    form.append(hidden, button);
    action.appendChild(form);
    row.appendChild(action);
    body.prepend(row);
  };

  const pollBankSyncStatus = async () => {
    const panel = document.querySelector("[data-bank-sync-panel]");
    if (!panel) return;
    const state = document.querySelector("[data-bank-sync-state]");
    const button = document.querySelector("[data-bank-sync-form] button");
    try {
      const response = await fetch("/bank-sync/status", { headers: { "Accept": "application/json" } });
      if (!response.ok) return;
      const status = await response.json();
      if (status.running) {
        if (state) state.textContent = "syncing…";
        bankSyncPollTimer = window.setTimeout(pollBankSyncStatus, 1500);
        return;
      }
      panel.dataset.bankRunning = "false";
      if (button) {
        button.disabled = false;
        button.textContent = "Sync now";
      }
      void navigateTo(location.href, { push: false });
    } catch (_) {
      if (state) state.textContent = "status check failed";
    }
  };

  // Delegated document listeners (registered once across SPA swaps)
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const isErrorReview = form.matches("[data-error-review-form]");
    const isUndo = form.matches("[data-undo-form]");
    if (!isErrorReview && !isUndo) return;
    event.preventDefault();
    const button = form.querySelector("button");
    const state = form.querySelector(".save-state");
    if (button) button.disabled = true;
    if (state) state.textContent = "saving…";
    try {
      const action = form.dataset.pendingAction || event.submitter?.value || "correct";
      const extra = isErrorReview ? { action } : {};
      const response = await fetch(form.getAttribute("action") || location.pathname, {
        method: "POST",
        body: encodeControls(form, extra),
        headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" }
      });
      const result = await response.json();
      if (!response.ok || !result.ok) throw new Error(result.error || "Save failed");
      if (isUndo) {
        form.closest("tr")?.remove();
        void navigateTo(location.href, { push: false });
        return;
      }
      delete pending[`error:${result.example_id}`];
      writePending(pending);
      const removedRow = form.closest("tr");
      const finishErrorRowRemoval = () => {
        removedRow?.remove();
        const count = document.querySelector("#error-count");
        const body = document.querySelector("#error-rows");
        const remaining = body?.querySelectorAll("tr[data-error-row]").length || 0;
        if (count) count.textContent = `/${remaining}`;
        if (body && !remaining) body.innerHTML = '<tr id="no-errors"><td colspan="6" class="empty">No model errors to review</td></tr>';
        appendRecentDecision(result);
      };
      if (removedRow && !prefersReducedMotion) {
        removedRow.classList.add("is-removing");
        window.setTimeout(finishErrorRowRemoval, 160);
      } else {
        finishErrorRowRemoval();
      }
    } catch (error) {
      if (state) state.textContent = `error: ${error.message}`;
    } finally {
      if (button) button.disabled = false;
    }
  });

  document.addEventListener("click", async (event) => {
    const clicked = event.target instanceof Element ? event.target : event.target?.parentElement;
    const bulkButton = clicked?.closest("[data-group-bulk]");
    if (bulkButton) {
      event.preventDefault();
      event.stopPropagation();
      const button = bulkButton;
      const group = button.closest("[data-review-group]");
      const groupForm = group?.querySelector("[data-group-bulk-change-form]");
      const groupSelect = groupForm?.querySelector("select[name='category_id']");
      const state = groupForm?.querySelector(".save-state");
      if (groupForm?.dataset.groupCategoryEdited === "true") {
        if (!groupSelect?.value) {
          if (state) state.textContent = "choose a category first";
          return;
        }
        group?.querySelectorAll("[data-group-row-form] select[name='category_id']").forEach((select) => {
          select.value = groupSelect.value;
          applyCategoryColor(select);
          const transactionId = select.closest("[data-group-row-form]")?.dataset.transactionId;
          if (transactionId) pending[transactionId] = select.value;
        });
        writePending(pending);
        delete groupForm.dataset.groupCategoryEdited;
        return;
      }
      const rowForms = Array.from(group?.querySelectorAll("[data-group-row-form]") || []);
      if (!rowForms.length || rowForms.some((rowForm) => !selectedGroupCategory(rowForm))) {
        if (state) state.textContent = "choose a category for each transaction first";
        return;
      }
      rowForms.forEach((rowForm) => {
        const select = rowForm.querySelector("select[name='category_id']");
        if (select && !select.value) select.value = selectedGroupCategory(rowForm);
      });
      button.disabled = true;
      if (state) state.textContent = "saving…";
      try {
        const body = new URLSearchParams();
        rowForms.forEach((rowForm) => {
          body.append("transaction_id", rowForm.querySelector("input[name='transaction_id']").value);
          body.append("category_id", selectedGroupCategory(rowForm));
        });
        body.set("mode", "accept");
        const response = await fetch("/categorize-bulk", {
          method: "POST", body,
          headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" }
        });
        const result = await response.json();
        if (!response.ok || !result.ok) throw new Error(result.error || "Could not confirm group");
        rowForms.forEach((rowForm) => delete pending[rowForm.dataset.transactionId]);
        writePending(pending);
        updateReviewCount(-result.count);
        group?.remove();
      } catch (error) {
        button.disabled = false;
        if (state) state.textContent = `error: ${error.message}`;
      }
      return;
    }

    const actionButton = clicked?.closest("[data-group-action]");
    if (!actionButton) return;
    const form = actionButton.closest("[data-group-row-form]");
    if (!form) return;
    const state = form.querySelector(".save-state");
    const select = form.querySelector("select[name='category_id']");
    const action = actionButton.dataset.groupAction;
    if (action !== "accept") return;
    const categoryId = selectedGroupCategory(form);
    if (select && !select.value && categoryId) select.value = categoryId;
    if (!categoryId) {
      if (state) state.textContent = "choose a category first";
      return;
    }
    actionButton.disabled = true;
    if (state) state.textContent = "saving…";
    try {
      const body = new URLSearchParams(new FormData(form));
      body.set("category_id", categoryId);
      const response = await fetch("/categorize", {
        method: "POST", body,
        headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" }
      });
      const result = await response.json();
      if (!response.ok || !result.ok) throw new Error(result.error || "Could not save transaction");
      delete pending[form.dataset.transactionId];
      writePending(pending);
      const group = form.closest("[data-review-group]");
      const row = form.closest("tr");
      row?.remove();
      updateReviewCount(-1);
      const remaining = group?.querySelectorAll("tr[data-group-transaction]").length || 0;
      if (!remaining) group?.remove();
      else {
        const count = group.querySelector(".group-count");
        if (count) count.textContent = `${remaining} transaction${remaining === 1 ? "" : "s"}`;
      }
    } catch (error) {
      actionButton.disabled = false;
      if (state) state.textContent = `error: ${error.message}`;
    }
  });

  document.addEventListener("keydown", async (event) => {
    if (location.pathname !== "/review" || event.key !== "Enter") return;
    if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    const target = event.target instanceof Element ? event.target : null;
    if (!target || target.closest("button, a")) return;

    const categoryForm = target.closest("[data-category-form]");
    if (categoryForm instanceof HTMLFormElement) {
      const select = categoryForm.querySelector("select[name='category_id']");
      if (!select?.value) return;
      event.preventDefault();
      const allSelects = Array.from(document.querySelectorAll("[data-category-form] select[name='category_id']"));
      const idx = allSelects.indexOf(select);
      const nextSelect = idx >= 0 ? allSelects[idx + 1] : null;
      const saved = await saveCategoryForm(categoryForm);
      if (saved && nextSelect?.isConnected) nextSelect.focus();
      return;
    }

    const groupForm = target.closest("[data-group-row-form]");
    if (groupForm instanceof HTMLFormElement) {
      const acceptButton = groupForm.querySelector("[data-group-action='accept']");
      if (!acceptButton) return;
      event.preventDefault();
      const select = groupForm.querySelector("select[name='category_id']");
      const allSelects = Array.from(document.querySelectorAll("[data-group-row-form] select[name='category_id']"));
      const idx = select ? allSelects.indexOf(select) : -1;
      const nextSelect = idx >= 0 ? allSelects[idx + 1] : null;
      acceptButton.click();
      if (nextSelect) {
        window.setTimeout(() => {
          if (nextSelect.isConnected) nextSelect.focus();
        }, 80);
      }
    }
  });

  const saveCategoryForm = async (form) => {
    const id = form.dataset.transactionId;
    const button = form.querySelector("button");
    const state = form.querySelector(".save-state");
    if (button) button.disabled = true;
    if (state) state.textContent = "saving…";
    try {
      const response = await fetch(form.getAttribute("action") || location.pathname, {
        method: "POST",
        body: encodeControls(form),
        headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" }
      });
      const result = await response.json();
      if (!response.ok || !result.ok) throw new Error(result.error || "Save failed");

      delete pending[id];
      writePending(pending);
      if (location.pathname === "/review") {
        const row = form.closest("tr");
        const tbody = row?.closest("tbody");
        const finishRemoval = () => {
          row?.remove();
          updateReviewCount(-1);
          if (tbody && !tbody.querySelector("tr[data-transaction-row]")) {
            tbody.innerHTML = '<tr><td colspan="5" class="empty">No individual transactions.</td></tr>';
          }
        };
        if (row && !prefersReducedMotion) {
          row.classList.add("is-removing");
          window.setTimeout(finishRemoval, 160);
        } else {
          finishRemoval();
        }
        return true;
      }
      const row = form.closest("tr");
      const status = row?.querySelector(".tx-status");
      if (status) status.innerHTML = '<span class="pill">manual</span>';
      row?.classList.add("saved-row");
      if (state) state.textContent = "saved";
    } catch (error) {
      if (state) state.textContent = `error: ${error.message}`;
      return false;
    } finally {
      if (button) button.disabled = false;
    }
    return true;
  };

  function initPage(root) {
    root.querySelectorAll("[data-auto-dismiss]").forEach((notice) => {
      window.setTimeout(() => {
        notice.classList.add("notice-dismissed");
        window.setTimeout(() => notice.remove(), 350);
      }, 6000);
    });

    root.querySelectorAll(".filters input[name='q']").forEach((input) => {
      input.addEventListener("keydown", (event) => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        input.form?.requestSubmit();
      });
    });

    // Single-motion smooth accordions: for category rows, await data BEFORE opening
    // so there is zero double-jump even on long lists.
    root.querySelectorAll("details.category-detail, details.review-group, details.error-history, details.sync-runs-detail").forEach((details) => {
      const summary = details.querySelector(":scope > summary");
      if (!summary) return;
      summary.addEventListener("click", async (event) => {
        const target = event.target instanceof Element ? event.target : null;
        if (target?.closest("button, a, input, select, option, label, form, .group-bulk-change")) return;
        if (prefersReducedMotion) return;
        event.preventDefault();

        if (details.open) {
          animateDetails(details, summary, false);
          return;
        }
        if (details.matches("[data-category-details]")) {
          await loadCategoryTransactions(details);
        }
        animateDetails(details, summary, true);
      });

      if (details.matches("[data-category-details]")) {
        details.addEventListener("toggle", () => {
          if (details.open) void loadCategoryTransactions(details);
        });
      }
    });

    root.querySelectorAll("[data-category-select]").forEach((select) => {
      const id = select.closest("form")?.dataset.transactionId;
      if (!id) return;
      if (pending[id] && Array.from(select.options).some((option) => option.value === pending[id])) {
        select.value = pending[id];
      }
      select.addEventListener("change", () => {
        pending[id] = select.value;
        writePending(pending);
      });
    });

    root.querySelectorAll(".group-bulk-change").forEach((form) => {
      form.addEventListener("click", (event) => event.stopPropagation());
      form.addEventListener("change", (event) => {
        event.stopPropagation();
        if (event.target instanceof HTMLSelectElement) form.dataset.groupCategoryEdited = "true";
      });
    });

    root.querySelectorAll("[data-group-row-form]").forEach((form) => {
      const select = form.querySelector("select[name='category_id']");
      if (select && !select.value) select.value = selectedGroupCategory(form);
    });

    root.querySelectorAll("[data-error-category]").forEach((select) => {
      const id = `error:${select.dataset.errorCategory}`;
      if (pending[id] && Array.from(select.options).some((option) => option.value === pending[id])) {
        select.value = pending[id];
      }
      select.addEventListener("change", () => {
        pending[id] = select.value;
        writePending(pending);
      });
    });

    root.querySelectorAll("select.category-select").forEach((select) => {
      applyCategoryColor(select);
      select.addEventListener("change", () => applyCategoryColor(select));
    });

    root.querySelectorAll("form[action='/reclassify']").forEach((form) => {
      form.addEventListener("submit", () => {
        const button = form.querySelector("button[type='submit'], button:not([type])");
        if (!button) return;
        button.disabled = true;
        button.innerHTML = '<span class="loading-spinner" aria-hidden="true"></span> Reclassifying…';
        button.setAttribute("aria-live", "polite");
      });
    });

    root.querySelectorAll("[data-category-form]").forEach((form) => {
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        void saveCategoryForm(form);
      });
    });

    root.querySelectorAll("[data-save-all]").forEach((button) => {
      button.addEventListener("click", async () => {
        const forms = Array.from(root.querySelectorAll("[data-category-form]"));
        const state = root.querySelector("[data-save-all-state]");
        button.disabled = true;
        let saved = 0;
        let failed = 0;
        for (const form of forms) {
          if (await saveCategoryForm(form)) saved += 1;
          else failed += 1;
        }
        if (state) state.textContent = failed ? `saved ${saved}; ${failed} failed` : `saved ${saved}`;
        button.disabled = false;
      });
    });

    root.querySelectorAll("[data-bank-sync-form]").forEach((form) => {
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const button = form.querySelector("button");
        const state = form.querySelector("[data-bank-sync-state]");
        if (button) {
          button.disabled = true;
          button.innerHTML = '<span class="loading-spinner" aria-hidden="true"></span> Syncing…';
        }
        if (state) state.textContent = "starting…";
        try {
          const response = await fetch("/bank-sync", {
            method: "POST",
            body: encodeControls(form),
            headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" }
          });
          const result = await response.json();
          if (!response.ok || !result.ok) throw new Error(result.error || "Could not start sync");
          bankSyncPollTimer = window.setTimeout(pollBankSyncStatus, 1200);
        } catch (error) {
          if (button) {
            button.disabled = false;
            button.textContent = "Sync now";
          }
          if (state) state.textContent = `error: ${error.message}`;
        }
      });
    });

    if (root.querySelector("[data-bank-sync-panel][data-bank-running='true']")) {
      bankSyncPollTimer = window.setTimeout(pollBankSyncStatus, 1500);
    }

    root.querySelectorAll("[data-dismiss-alert-form]").forEach((form) => {
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        try {
          const response = await fetch("/bank-sync/alerts/dismiss", {
            method: "POST",
            body: encodeControls(form),
            headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" }
          });
          if (response.ok) {
            const banner = form.closest("[data-alert-key]");
            if (banner && !prefersReducedMotion) {
              banner.classList.add("is-collapsing");
              window.setTimeout(() => banner.remove(), 220);
            } else {
              banner?.remove();
            }
          }
        } catch (_) { /* Fallback handled on next page load. */ }
      });
    });

    // Overview category exclusion, total glide & live sparkline update
    const totalEl = root.querySelector("[data-total-spending-value]");
    const totalLabelEl = root.querySelector("[data-total-spending-label]");
    const sparklineSvg = root.querySelector("[data-trend-series]");
    const sparklineLine = sparklineSvg?.querySelector("[data-sparkline-line]");
    const sparklineDot = sparklineSvg?.querySelector("[data-sparkline-dot]");
    let trendSeries = null;
    if (sparklineSvg?.dataset.trendSeries) {
      try {
        const parsed = JSON.parse(sparklineSvg.dataset.trendSeries);
        if (Array.isArray(parsed) && parsed.length >= 2) trendSeries = parsed;
      } catch (_) { /* Keep server-rendered sparkline. */ }
    }
    const categoryRows = Array.from(root.querySelectorAll("[data-category-details]"));
    if (totalEl && categoryRows.length > 0) {
      const rangeKey = `${categoryRows[0].dataset.period || "month"}:${categoryRows[0].dataset.date || ""}`;
      const baseTotalPence = Number(totalEl.dataset.baseTotalPence || 0);
      const baseLabel = totalLabelEl?.dataset.baseLabel || totalLabelEl?.textContent || "Total spending";
      let displayedPence = baseTotalPence;
      let totalRafId = 0;

      const formatMoney = (pence) => `£${(pence / 100).toLocaleString("en-GB", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })}`;

      const animateTotalTo = (targetPence, animate) => {
        if (totalRafId) {
          cancelAnimationFrame(totalRafId);
          totalRafId = 0;
        }
        if (!animate || prefersReducedMotion || displayedPence === targetPence) {
          displayedPence = targetPence;
          totalEl.textContent = formatMoney(targetPence);
          return;
        }
        const startPence = displayedPence;
        const startTime = performance.now();
        const duration = 220;
        const tick = (now) => {
          const t = Math.min(1, (now - startTime) / duration);
          const eased = 1 - Math.pow(1 - t, 3);
          displayedPence = Math.round(startPence + (targetPence - startPence) * eased);
          totalEl.textContent = formatMoney(displayedPence);
          if (t < 1) totalRafId = requestAnimationFrame(tick);
          else totalRafId = 0;
        };
        totalRafId = requestAnimationFrame(tick);
      };

      const readAllExcluded = () => {
        try {
          const parsed = JSON.parse(sessionStorage.getItem(excludedStorageKey) || "{}");
          return parsed && typeof parsed === "object" ? parsed : {};
        } catch (_) {
          return {};
        }
      };

      const writeExcludedIds = (ids) => {
        const store = readAllExcluded();
        if (ids.size > 0) store[rangeKey] = Array.from(ids);
        else delete store[rangeKey];
        try { sessionStorage.setItem(excludedStorageKey, JSON.stringify(store)); }
        catch (_) { /* Exclusion still works in-memory when storage is unavailable. */ }
      };

      const initialStore = readAllExcluded();
      const validIds = new Set(categoryRows.map((row) => row.dataset.categoryId));
      const excludedIds = new Set(
        Array.isArray(initialStore[rangeKey])
          ? initialStore[rangeKey].map(String).filter((id) => validIds.has(id))
          : []
      );

      const overallMax = Math.max(
        1,
        ...categoryRows.map((row) => Number(row.dataset.categoryTotalPence || 0))
      );

      const applyExclusions = (animate = false) => {
        let excludedPence = 0;
        let excludedCount = 0;
        let maxIncluded = 0;

        categoryRows.forEach((row) => {
          const id = row.dataset.categoryId;
          const pence = Number(row.dataset.categoryTotalPence || 0);
          if (excludedIds.has(id)) {
            excludedPence += pence;
            excludedCount += 1;
          } else if (pence > maxIncluded) {
            maxIncluded = pence;
          }
        });

        const scaleBase = maxIncluded > 0 ? maxIncluded : overallMax;
        categoryRows.forEach((row) => {
          const id = row.dataset.categoryId;
          const name = row.dataset.categoryName || "Category";
          const pence = Number(row.dataset.categoryTotalPence || 0);
          const isExcluded = excludedIds.has(id);
          row.classList.toggle("category-excluded", isExcluded);

          const toggleBtn = row.querySelector("[data-category-toggle]");
          if (toggleBtn) {
            const label = isExcluded ? `Include ${name} in total` : `Exclude ${name} from total`;
            toggleBtn.setAttribute("aria-pressed", isExcluded ? "true" : "false");
            toggleBtn.setAttribute("title", label);
            toggleBtn.setAttribute("aria-label", label);
          }

          const fill = row.querySelector("[data-bar-fill]");
          if (fill && !isExcluded) {
            fill.style.width = `${Math.max(3, Math.round((100 * pence) / scaleBase))}%`;
          }
        });

        animateTotalTo(Math.max(0, baseTotalPence - excludedPence), animate);
        if (totalLabelEl) {
          totalLabelEl.textContent = excludedCount > 0
            ? `${baseLabel} · ${excludedCount} excluded`
            : baseLabel;
        }
        if (trendSeries && sparklineLine && sparklineDot) {
          const adjusted = trendSeries.map((item) => {
            const byCat = item.by_cat || {};
            let removed = 0;
            excludedIds.forEach((exId) => {
              removed += Number(byCat[exId] || 0);
            });
            return { label: item.label, total: Math.max(0, Number(item.total || 0) - removed) };
          });
          const values = adjusted.map((item) => item.total);
          const minV = Math.min(...values);
          const maxV = Math.max(...values);
          const span = (maxV - minV) || 1;
          const vb = sparklineSvg.viewBox?.baseVal;
          const w = (vb && vb.width > 0) ? vb.width : 360;
          const h = (vb && vb.height > 0) ? vb.height : 28;
          const padX = 4;
          const padY = 4;
          const step = (w - 2 * padX) / (values.length - 1);
          const coords = values.map((val, idx) => [
            padX + idx * step,
            padY + (1 - (val - minV) / span) * (h - 2 * padY),
          ]);
          sparklineLine.setAttribute("points", coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" "));
          const [lastX, lastY] = coords[coords.length - 1];
          sparklineDot.setAttribute("cx", lastX.toFixed(1));
          sparklineDot.setAttribute("cy", lastY.toFixed(1));
        }
      };

      const toggleCategory = (id) => {
        if (!id) return;
        if (excludedIds.has(id)) excludedIds.delete(id);
        else excludedIds.add(id);
        writeExcludedIds(excludedIds);
        applyExclusions(true);
      };

      categoryRows.forEach((row) => {
        const btn = row.querySelector("[data-category-toggle]");
        if (!btn) return;
        btn.addEventListener("click", (event) => {
          event.preventDefault();
          event.stopPropagation();
          toggleCategory(row.dataset.categoryId);
        });
        btn.addEventListener("keydown", (event) => {
          if (event.key !== " " && event.key !== "Enter") return;
          event.preventDefault();
          event.stopPropagation();
          toggleCategory(row.dataset.categoryId);
        });
      });

      applyExclusions(false);
    }
    const previewAlertsBtn = root.querySelector("[data-spending-alerts-preview]");
    const previewAlertsOut = root.querySelector("[data-spending-alerts-output]");
    if (previewAlertsBtn && previewAlertsOut) {
      previewAlertsBtn.addEventListener("click", async () => {
        previewAlertsBtn.disabled = true;
        previewAlertsOut.hidden = false;
        previewAlertsOut.innerHTML = "<small>Checking this week…</small>";
        try {
          const response = await fetch("/spending-alerts/preview", {
            method: "POST",
            headers: { "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" },
            body: "",
          });
          const result = await response.json();
          if (!response.ok || !result.ok) throw new Error(result.error || "Preview failed");
          previewAlertsOut.innerHTML = "";
          if (!result.notification) {
            const p = document.createElement("p");
            p.textContent = "Nothing triggered this week — Coin would stay quiet.";
            previewAlertsOut.appendChild(p);
          } else {
            const title = document.createElement("strong");
            title.textContent = result.notification.title;
            const body = document.createElement("p");
            body.textContent = result.notification.body;
            const meta = document.createElement("small");
            const others = Math.max(0, (result.signals?.length || 1) - 1);
            const src = result.notification.narrator === "apple_on_device" ? "Apple on-device" : "Deterministic";
            meta.textContent = `${src} · ${result.notification.signal_type.replace(/_/g, " ")}${others ? ` · +${others} lower-priority signal${others === 1 ? "" : "s"}` : ""}`;
            previewAlertsOut.append(title, body, meta);
          }
        } catch (error) {
          previewAlertsOut.textContent = `Could not preview: ${error.message}`;
        } finally {
          previewAlertsBtn.disabled = false;
        }
      });
    }
  }

  const initialMain = document.querySelector("main.main");
  if (initialMain) initPage(initialMain);
})();
