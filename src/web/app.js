// ProcureAI Commercial SaaS — Çok Sayfalı İstemci Uygulaması
const ROUTES = {
  "/": {
    id: "page-dashboard",
    title: "Kontrol Merkezi",
    subtitle: "Kritik stok takibi, 5 ajanlı orkestrasyon ve yetkili onay kapısı",
  },
  "/orders": {
    id: "page-orders",
    title: "Siparişler & Lojistik",
    subtitle: "HITL onayından geçen resmi PO siparişleri ve teslimat takibi",
  },
  "/contracts": {
    id: "page-contracts",
    title: "Sözleşmeler & RAG Motoru",
    subtitle: "Aktif/süresi dolmuş sözleşme arşivi ve canlı Hibrit Arama (ChromaDB + BM25)",
  },
  "/eval": {
    id: "page-eval",
    title: "Güvenlik & Eval Karnesi",
    subtitle: "Otonom değerlendirme metrikleri ve RBAC rol izin matrisi",
  },
  "/users": {
    id: "page-users",
    title: "Kullanıcı Yönetimi",
    subtitle: "Şirket kullanıcılarını ekleme, rol güncelleme, pasife alma ve şifre sıfırlama",
  },
};

const ROLE_DEFAULT_NAMES = {
  viewer: "Ali İzleyici",
  operator: "Ece Operatör",
  approver: "Ahmet Müdür",
  admin: "Selin Admin",
};

const state = {
  route: ROUTES[window.location.pathname] ? window.location.pathname : "/",
  token: localStorage.getItem("procureai_token") || null,
  demoMode: false,
  baseRole: null,
  baseTenantId: null,
  tenantId: "tenant_alpha",
  role: "operator",
  userName: "Ece Operatör",
  mustChangePassword: false,
  useLiveLlm: false,
  geminiConfigured: false,
  activeThreadId: null,
  activeContractId: null,
  activeContractFile: null,
  sessions: [],
  evalLoaded: false,
};

const els = {
  pageTitle: document.getElementById("pageTitle"),
  pageSubtitle: document.getElementById("pageSubtitle"),
  navOrderBadge: document.getElementById("navOrderBadge"),
  sidebarUser: document.getElementById("sidebarUser"),
  sidebarTenant: document.getElementById("sidebarTenant"),
  sidebarRole: document.getElementById("sidebarRole"),
  tenantSelect: document.getElementById("tenantSelect"),
  roleSelect: document.getElementById("roleSelect"),
  adminControls: document.getElementById("adminControls"),
  returnAdminBtn: document.getElementById("returnAdminBtn"),
  lockedUserBadge: document.getElementById("lockedUserBadge"),
  lockedUserText: document.getElementById("lockedUserText"),
  logoutBtn: document.getElementById("logoutBtn"),
  loginOverlay: document.getElementById("loginOverlay"),
  loginForm: document.getElementById("loginForm"),
  loginUsername: document.getElementById("loginUsername"),
  loginPassword: document.getElementById("loginPassword"),
  loginPasswordLabel: document.getElementById("loginPasswordLabel"),
  loginError: document.getElementById("loginError"),
  demoAccountsPanel: document.getElementById("demoAccountsPanel"),
  demoAccountsGrid: document.getElementById("demoAccountsGrid"),
  liveLlmToggle: document.getElementById("liveLlmToggle"),
  liveLlmLabel: document.getElementById("liveLlmLabel"),
  themeToggleBtn: document.getElementById("themeToggleBtn"),
  resetDemoBtn: document.getElementById("resetDemoBtn"),
  alertBanner: document.getElementById("alertBanner"),
  statTenantName: document.getElementById("statTenantName"),
  statCriticalCount: document.getElementById("statCriticalCount"),
  statPendingCount: document.getElementById("statPendingCount"),
  statOrderCount: document.getElementById("statOrderCount"),
  productsBody: document.getElementById("productsBody"),
  hitlStatusBadge: document.getElementById("hitlStatusBadge"),
  hitlContainer: document.getElementById("hitlContainer"),
  ordersTotalCount: document.getElementById("ordersTotalCount"),
  ordersTotalSpend: document.getElementById("ordersTotalSpend"),
  ordersSupplierCount: document.getElementById("ordersSupplierCount"),
  ordersBody: document.getElementById("ordersBody"),
  sessionPills: document.getElementById("sessionPills"),
  traceSummaryBox: document.getElementById("traceSummaryBox"),
  traceTotalMs: document.getElementById("traceTotalMs"),
  traceSlowest: document.getElementById("traceSlowest"),
  traceCounts: document.getElementById("traceCounts"),
  spansContainer: document.getElementById("spansContainer"),
  auditList: document.getElementById("auditList"),
  ragQueryInput: document.getElementById("ragQueryInput"),
  ragActiveOnly: document.getElementById("ragActiveOnly"),
  ragSearchBtn: document.getElementById("ragSearchBtn"),
  ragResultsContainer: document.getElementById("ragResultsContainer"),
  contractsCountBadge: document.getElementById("contractsCountBadge"),
  contractsGrid: document.getElementById("contractsGrid"),
  runEvalBtn: document.getElementById("runEvalBtn"),
  evalMetricsGrid: document.getElementById("evalMetricsGrid"),
  evalCasesBody: document.getElementById("evalCasesBody"),
  rbacMatrixBody: document.getElementById("rbacMatrixBody"),
  contractModal: document.getElementById("contractModal"),
  modalBackdrop: document.getElementById("modalBackdrop"),
  modalCloseBtn: document.getElementById("modalCloseBtn"),
  modalContractTitle: document.getElementById("modalContractTitle"),
  modalContractMeta: document.getElementById("modalContractMeta"),
  modalDownloadBtn: document.getElementById("modalDownloadBtn"),
  modalContractBody: document.getElementById("modalContractBody"),
  poModal: document.getElementById("poModal"),
  poModalBackdrop: document.getElementById("poModalBackdrop"),
  poModalCloseBtn: document.getElementById("poModalCloseBtn"),
  poModalTitle: document.getElementById("poModalTitle"),
  poDocFrame: document.getElementById("poDocFrame"),
  forcePasswordOverlay: document.getElementById("forcePasswordOverlay"),
  forcePasswordForm: document.getElementById("forcePasswordForm"),
  forceCurrentPassword: document.getElementById("forceCurrentPassword"),
  forceNewPassword: document.getElementById("forceNewPassword"),
  forceConfirmPassword: document.getElementById("forceConfirmPassword"),
  forcePasswordError: document.getElementById("forcePasswordError"),
  forcePasswordLogoutBtn: document.getElementById("forcePasswordLogoutBtn"),
  createUserForm: document.getElementById("createUserForm"),
  newUserEmail: document.getElementById("newUserEmail"),
  newUserDisplayName: document.getElementById("newUserDisplayName"),
  newUserRole: document.getElementById("newUserRole"),
  usersTableBody: document.getElementById("usersTableBody"),
  refreshUsersBtn: document.getElementById("refreshUsersBtn"),
  tempPasswordBox: document.getElementById("tempPasswordBox"),
  tempPasswordTitle: document.getElementById("tempPasswordTitle"),
  tempPasswordEmail: document.getElementById("tempPasswordEmail"),
  tempPasswordValue: document.getElementById("tempPasswordValue"),
  tempPasswordDismissBtn: document.getElementById("tempPasswordDismissBtn"),
};

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showAlert(message, type = "error") {
  els.alertBanner.textContent = message;
  els.alertBanner.className = `alert ${type}`;
}

function clearAlert() {
  els.alertBanner.className = "alert hidden";
  els.alertBanner.textContent = "";
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  localStorage.setItem("procurement_theme", theme);
  els.themeToggleBtn.textContent = theme === "dark" ? "Açık Tema" : "Koyu Tema";
}

function statusBadgeHtml(status) {
  const map = {
    awaiting_approval: ["Onay Bekliyor", "badge-warning"],
    interrupted: ["HITL Duraklatıldı", "badge-warning"],
    completed: ["Tamamlandı", "badge-success"],
    rejected: ["Reddedildi", "badge-danger"],
    failed: ["Durduruldu", "badge-danger"],
    created: ["Sipariş Açıldı", "badge-success"],
    delivered: ["Teslim Alındı", "badge-info"],
    active: ["Aktif", "badge-success"],
    expired: ["Süresi Dolmuş", "badge-danger"],
    selected: ["✓ Ajan Önerisi", "badge-success"],
    alternative: ["Alternatif", "badge-neutral"],
    over_budget: ["Bütçe Aşımı", "badge-danger"],
    filtered_out: ["Elendi", "badge-danger"],
  };
  const [label, cls] = map[status] || [escapeHtml(status), "badge-neutral"];
  return `<span class="badge ${cls}">${label}</span>`;
}

function updateSidebarIdentity() {
  els.sidebarUser.textContent = state.userName;
  els.sidebarTenant.textContent = state.tenantId;
  els.sidebarRole.textContent = state.role;

  const canDemoSwitch = state.demoMode && state.baseRole === "admin";
  const isAdmin = state.role === "admin";
  els.adminControls.classList.toggle("hidden", !canDemoSwitch);
  els.lockedUserBadge.classList.toggle("hidden", canDemoSwitch);
  els.resetDemoBtn.classList.toggle("hidden", !canDemoSwitch);

  // Admin'e özel menü öğelerini diğer rollerden gizle
  const evalNav = document.querySelector('.nav-item[data-route="/eval"]');
  const usersNav = document.querySelector('.nav-item[data-route="/users"]');
  if (evalNav) evalNav.classList.toggle("hidden", !isAdmin);
  if (usersNav) usersNav.classList.toggle("hidden", !isAdmin);

  if (canDemoSwitch) {
    els.tenantSelect.value = state.tenantId;
    els.roleSelect.value = state.role;
    const isImpersonating = state.role !== "admin" || state.tenantId !== state.baseTenantId;
    els.returnAdminBtn.classList.toggle("hidden", !isImpersonating);
  } else {
    els.lockedUserText.textContent = `${state.userName} • ${state.role.toUpperCase()} (Yetki Kilitli)`;
  }
}

async function apiRequest(url, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.token) {
    headers["Authorization"] = `Bearer ${state.token}`;
  }
  const res = await fetch(url, {
    ...options,
    headers,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && state.token) {
    // Oturum sunucuda sıfırlanmışsa giriş ekranını aç
    clearAuthSession();
  }
  if (!res.ok) {
    throw new Error(data.detail || `HTTP ${res.status} hatası`);
  }
  return data;
}

function applyAuthSession(sessionData) {
  state.token = sessionData.token;
  state.baseRole = sessionData.base_role;
  state.baseTenantId = sessionData.base_tenant_id;
  state.tenantId = sessionData.active_tenant_id;
  state.role = sessionData.active_role;
  state.userName = sessionData.active_user_name;
  state.mustChangePassword = Boolean(sessionData.must_change_password);
  localStorage.setItem("procureai_token", sessionData.token);
  localStorage.setItem("procureai_session", JSON.stringify(sessionData));
  els.loginOverlay.classList.add("hidden");
  if (els.forcePasswordOverlay) {
    els.forcePasswordOverlay.classList.toggle("hidden", !state.mustChangePassword);
  }
  updateSidebarIdentity();
}

function clearAuthSession() {
  state.token = null;
  state.baseRole = null;
  state.baseTenantId = null;
  state.mustChangePassword = false;
  localStorage.removeItem("procureai_token");
  localStorage.removeItem("procureai_session");
  hideTempPasswordBox();
  if (els.usersTableBody) {
    els.usersTableBody.innerHTML = "";
  }
  if (els.forcePasswordOverlay) {
    els.forcePasswordOverlay.classList.add("hidden");
  }
  els.loginOverlay.classList.remove("hidden");
  if (state.route === "/users" || state.route === "/eval") {
    state.route = "/";
    if (window.location.pathname !== "/") {
      window.history.pushState({}, "", "/");
    }
    const meta = ROUTES["/"];
    els.pageTitle.textContent = meta.title;
    els.pageSubtitle.textContent = meta.subtitle;
    document.querySelectorAll(".page-view").forEach((el) => el.classList.add("hidden"));
    document.getElementById(meta.id).classList.remove("hidden");
    document.querySelectorAll(".nav-item").forEach((link) => {
      link.classList.toggle("active", link.dataset.route === "/");
    });
  }
}

function showTempPasswordBox(title, email, tempPassword) {
  els.tempPasswordTitle.textContent = title;
  els.tempPasswordEmail.textContent = email;
  els.tempPasswordValue.textContent = tempPassword;
  els.tempPasswordBox.classList.remove("hidden");
}

function hideTempPasswordBox() {
  if (!els.tempPasswordBox) return;
  els.tempPasswordValue.textContent = "";
  els.tempPasswordEmail.textContent = "";
  els.tempPasswordBox.classList.add("hidden");
}

async function loadUsers() {
  if (!state.token || state.role !== "admin") return;
  els.usersTableBody.innerHTML = `<tr><td colspan="6" class="muted">Yükleniyor...</td></tr>`;
  try {
    const data = await apiRequest("/api/users");
    const users = data.users || [];
    if (!users.length) {
      els.usersTableBody.innerHTML = `<tr><td colspan="6" class="muted">Kayıtlı kullanıcı bulunamadı.</td></tr>`;
      return;
    }
    const roleOptions = [
      ["viewer", "İzleyici (viewer)"],
      ["operator", "Operatör (operator)"],
      ["approver", "Onay Yetkilisi (approver)"],
      ["admin", "Yönetici (admin)"],
    ];
    els.usersTableBody.innerHTML = users
      .map((u) => {
        const typeBadge = u.is_demo
          ? `<span class="badge badge-warning">Demo</span>`
          : `<span class="badge badge-info">Gerçek</span>`;
        const statusParts = [
          u.is_active
            ? `<span class="badge badge-success">Aktif</span>`
            : `<span class="badge badge-danger">Pasif</span>`,
        ];
        if (u.must_change_password) {
          statusParts.push(`<span class="badge badge-warning">Şifre Değişmeli</span>`);
        }
        const opts = roleOptions
          .map(
            ([val, label]) =>
              `<option value="${val}" ${u.role === val ? "selected" : ""}>${label}</option>`
          )
          .join("");
        const toggleLabel = u.is_active ? "Pasife Al" : "Aktifleştir";
        const toggleClass = u.is_active ? "btn-danger" : "btn-success";
        return `
          <tr>
            <td><strong>${escapeHtml(u.display_name)}</strong></td>
            <td>${escapeHtml(u.email)}</td>
            <td>${typeBadge}</td>
            <td>${statusParts.join(" ")}</td>
            <td>
              <select class="user-role-select" data-uid="${escapeHtml(u.user_id)}">${opts}</select>
            </td>
            <td style="display:flex; gap:6px; flex-wrap:wrap;">
              <button class="btn ${toggleClass} user-toggle-btn" type="button" data-uid="${escapeHtml(u.user_id)}" data-active="${u.is_active ? "1" : "0"}">${toggleLabel}</button>
              <button class="btn btn-secondary user-reset-btn" type="button" data-uid="${escapeHtml(u.user_id)}" data-email="${escapeHtml(u.email)}">Şifre Sıfırla</button>
            </td>
          </tr>`;
      })
      .join("");

    els.usersTableBody.querySelectorAll(".user-role-select").forEach((sel) => {
      sel.addEventListener("change", async () => {
        clearAlert();
        try {
          await apiRequest(`/api/users/${encodeURIComponent(sel.dataset.uid)}`, {
            method: "PATCH",
            body: JSON.stringify({ role: sel.value }),
          });
          showAlert("Kullanıcı rolü güncellendi; aktif oturumları kapatıldı.", "success");
          await loadUsers();
        } catch (err) {
          showAlert(err.message, "error");
          await loadUsers();
        }
      });
    });

    els.usersTableBody.querySelectorAll(".user-toggle-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        clearAlert();
        const nextActive = btn.dataset.active !== "1";
        try {
          await apiRequest(`/api/users/${encodeURIComponent(btn.dataset.uid)}`, {
            method: "PATCH",
            body: JSON.stringify({ is_active: nextActive }),
          });
          showAlert(
            nextActive ? "Kullanıcı aktifleştirildi." : "Kullanıcı pasife alındı; aktif oturumları kapatıldı.",
            "success"
          );
          await loadUsers();
        } catch (err) {
          showAlert(err.message, "error");
        }
      });
    });

    els.usersTableBody.querySelectorAll(".user-reset-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        clearAlert();
        try {
          const res = await apiRequest(
            `/api/users/${encodeURIComponent(btn.dataset.uid)}/reset-password`,
            { method: "POST" }
          );
          showTempPasswordBox("Şifre sıfırlandı", res.user.email, res.temporary_password);
          await loadUsers();
        } catch (err) {
          showAlert(err.message, "error");
        }
      });
    });
  } catch (err) {
    els.usersTableBody.innerHTML = `<tr><td colspan="6" class="muted">${escapeHtml(err.message)}</td></tr>`;
    showAlert(err.message, "error");
  }
}

async function initHealthAndDemoMode() {
  try {
    const health = await apiRequest("/api/health");
    state.demoMode = Boolean(health.demo_mode);
  } catch (_) {
    state.demoMode = false;
  }
  els.demoAccountsPanel.classList.toggle("hidden", !state.demoMode);
  els.loginPasswordLabel.textContent = state.demoMode ? "Şifre (Demo: 1234)" : "Şifre";
  if (state.demoMode) {
    await loadDemoAccounts().catch(() => {});
  }
  updateSidebarIdentity();
}

async function loadDemoAccounts() {
  const data = await apiRequest("/api/auth/accounts");
  els.demoAccountsGrid.innerHTML = data.accounts
    .map(
      (acc) => `
      <button class="demo-account-btn" type="button" data-user="${escapeHtml(acc.email)}">
        <strong>${escapeHtml(acc.user_name)}</strong>
        <span>${escapeHtml(acc.tenant_id)}</span> • ${statusBadgeHtml(acc.role === "admin" ? "completed" : acc.role === "approver" ? "awaiting_approval" : "active").replace(/>[^<]+</, `>${escapeHtml(acc.role)}<`)}
      </button>
    `
    )
    .join("");

  document.querySelectorAll(".demo-account-btn").forEach((btn) => {
    btn.addEventListener("click", () => performLogin(btn.dataset.user, null, true));
  });
}

async function performLogin(email, password, quickLogin = false) {
  els.loginError.classList.add("hidden");
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password, quick_login: quickLogin }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || "Giriş başarısız.");
    }
    state.activeThreadId = null;
    applyAuthSession(data);
    clearAlert();
    if (state.mustChangePassword) {
      return;
    }
    navigateTo(state.route, true);
    await loadDashboard();
  } catch (err) {
    els.loginError.textContent = err.message;
    els.loginError.classList.remove("hidden");
  }
}

async function adminImpersonate(targetRole, targetTenantId = null) {
  clearAlert();
  try {
    const data = await apiRequest("/api/auth/impersonate", {
      method: "POST",
      body: JSON.stringify({
        target_role: targetRole,
        target_tenant_id: targetTenantId || state.tenantId,
      }),
    });
    applyAuthSession(data);
    await loadDashboard();
    if (state.route === "/contracts") await loadContracts();
  } catch (err) {
    showAlert(err.message, "error");
  }
}

function navigateTo(route, push = true) {
  let target = ROUTES[route] ? route : "/";
  // Admin dışı kullanıcılar /eval ve /users sayfalarına erişemez
  if (state.token && state.role !== "admin" && (target === "/users" || target === "/eval")) {
    target = "/";
    if (window.location.pathname !== "/") {
      window.history.replaceState({}, "", "/");
    }
  }
  state.route = target;
  if (push && window.location.pathname !== target) {
    window.history.pushState({}, "", target);
  }

  const meta = ROUTES[target];
  els.pageTitle.textContent = meta.title;
  els.pageSubtitle.textContent = meta.subtitle;

  document.querySelectorAll(".page-view").forEach((el) => el.classList.add("hidden"));
  document.getElementById(meta.id).classList.remove("hidden");

  document.querySelectorAll(".nav-item").forEach((link) => {
    link.classList.toggle("active", link.dataset.route === target);
  });

  if (state.mustChangePassword) return;
  if (target === "/contracts") {
    loadContracts().catch((e) => showAlert(e.message, "error"));
  } else if (target === "/eval" && !state.evalLoaded && state.role === "admin") {
    runEvalSuiteUi().catch((e) => showAlert(e.message, "error"));
  } else if (target === "/users" && state.role === "admin") {
    loadUsers().catch((e) => showAlert(e.message, "error"));
  }
}

async function loadDashboard() {
  if (!state.token) return;
  updateSidebarIdentity();
  const data = await apiRequest(`/api/tenants/${state.tenantId}/dashboard`);

  state.geminiConfigured = Boolean(data.gemini_configured);
  els.liveLlmToggle.disabled = !state.geminiConfigured;
  if (!state.geminiConfigured) {
    els.liveLlmToggle.checked = false;
    state.useLiveLlm = false;
    els.liveLlmLabel.textContent = "Offline Mod (Key Yok)";
  } else {
    els.liveLlmLabel.textContent = state.useLiveLlm ? "Canlı Gemini LLM" : "Offline Mod";
  }

  state.sessions = data.sessions || [];
  if (!state.sessions.some((s) => s.thread_id === state.activeThreadId)) {
    state.activeThreadId = state.sessions.length ? state.sessions[0].thread_id : null;
  }

  const criticalCount = data.products.filter((p) => p.is_critical).length;
  const pendingCount = state.sessions.filter((s) => s.status === "awaiting_approval").length;

  els.statTenantName.textContent = data.tenant.name;
  els.statCriticalCount.textContent = String(criticalCount);
  els.statPendingCount.textContent = String(pendingCount);
  els.statOrderCount.textContent = String(data.orders.length);
  els.navOrderBadge.textContent = String(data.orders.length);

  renderProducts(data.products);
  renderOrders(data.orders);
  renderSessionPills();
  renderActiveSession();
}

function renderProducts(products) {
  if (!products.length) {
    els.productsBody.innerHTML = `<tr><td colspan="5" class="muted">Kayıtlı ürün yok.</td></tr>`;
    return;
  }
  els.productsBody.innerHTML = products
    .map((p) => {
      const stockBadge = p.is_critical
        ? `<span class="badge badge-danger">${p.current_stock} / ${p.reorder_point} KRİTİK</span>`
        : `<span class="badge badge-success">${p.current_stock} / ${p.reorder_point} Sağlıklı</span>`;
      const budgetText = p.unit_budget_limit ? `${escapeHtml(p.unit_budget_limit)} TRY` : "Limitsiz";
      return `
        <tr>
          <td><strong>${escapeHtml(p.product_id)}</strong> — ${escapeHtml(p.name)}<br/><span class="muted">${escapeHtml(p.sku)}</span></td>
          <td>${stockBadge}</td>
          <td>${escapeHtml(p.target_stock)} ${escapeHtml(p.unit)}</td>
          <td>${budgetText}</td>
          <td>
            <div class="action-row">
              <button class="btn btn-primary btn-sm start-btn" data-product="${escapeHtml(p.product_id)}">
                Ajanları Başlat
              </button>
              <button class="btn btn-secondary btn-sm consume-btn" data-product="${escapeHtml(p.product_id)}" title="Canlı stok tüketim simülasyonu (-50 adet)">
                -50 Tüket
              </button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");

  document.querySelectorAll(".start-btn").forEach((btn) => {
    btn.addEventListener("click", () => startWorkflow(btn.dataset.product));
  });
  document.querySelectorAll(".consume-btn").forEach((btn) => {
    btn.addEventListener("click", () => consumeStock(btn.dataset.product, 50));
  });
}

function renderOrders(orders) {
  const totalSpend = orders.reduce((acc, o) => acc + Number(o.grand_total || 0), 0);
  const uniqueSuppliers = new Set(orders.map((o) => o.supplier_id)).size;

  els.ordersTotalCount.textContent = String(orders.length);
  els.ordersTotalSpend.textContent = `${totalSpend.toFixed(2)} TRY`;
  els.ordersSupplierCount.textContent = String(uniqueSuppliers);

  if (!orders.length) {
    els.ordersBody.innerHTML = `<tr><td colspan="9" class="muted">Henüz onaylanmış sipariş yok.</td></tr>`;
    return;
  }
  els.ordersBody.innerHTML = orders
    .map(
      (o) => `
      <tr>
        <td><strong>${escapeHtml(o.order_id)}</strong></td>
        <td>${escapeHtml(o.product_id)}</td>
        <td>${escapeHtml(o.supplier_id)}</td>
        <td>${escapeHtml(o.quantity)} adet</td>
        <td><strong>${escapeHtml(o.grand_total)} ${escapeHtml(o.currency)}</strong></td>
        <td>${escapeHtml(o.estimated_delivery_date)}</td>
        <td class="muted">${escapeHtml(String(o.created_at).slice(0, 19).replace("T", " "))}</td>
        <td>${statusBadgeHtml(o.status)}</td>
        <td>
          <div class="action-row">
            <button class="btn btn-secondary btn-sm po-doc-btn" type="button" data-order="${escapeHtml(o.order_id)}">
              PO PDF / Belge
            </button>
            ${
              o.status !== "delivered" && o.status !== "cancelled"
                ? `<button class="btn btn-success btn-sm receive-order-btn" type="button" data-order="${escapeHtml(o.order_id)}">Teslim Al</button>`
                : ""
            }
          </div>
        </td>
      </tr>
    `
    )
    .join("");

  document.querySelectorAll(".po-doc-btn").forEach((btn) => {
    btn.addEventListener("click", () => openOrderDocument(btn.dataset.order));
  });
  document.querySelectorAll(".receive-order-btn").forEach((btn) => {
    btn.addEventListener("click", () => receiveOrder(btn.dataset.order));
  });
}

function renderSessionPills() {
  if (!state.sessions.length) {
    els.sessionPills.innerHTML = "";
    return;
  }
  els.sessionPills.innerHTML = state.sessions
    .map(
      (s) => `
      <button class="session-pill ${s.thread_id === state.activeThreadId ? "active" : ""}"
              data-thread="${escapeHtml(s.thread_id)}">
        ${escapeHtml(s.product_id)} • ${escapeHtml(s.status)}
      </button>
    `
    )
    .join("");

  document.querySelectorAll(".session-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      state.activeThreadId = pill.dataset.thread;
      renderSessionPills();
      renderActiveSession();
    });
  });
}

function renderActiveSession() {
  const session = state.sessions.find((s) => s.thread_id === state.activeThreadId);
  if (!session) {
    els.hitlStatusBadge.className = "badge badge-neutral";
    els.hitlStatusBadge.textContent = "Oturum Yok";
    els.hitlContainer.className = "empty-state";
    els.hitlContainer.innerHTML =
      'Yukarıdaki tablodan bir ürün için <strong>"Ajanları Başlat"</strong> butonuna bastığınızda tedarikçi teklifi, sözleşme indirimi ve KDV dökümü burada onayınıza sunulur.';
    els.traceSummaryBox.classList.add("hidden");
    els.spansContainer.className = "spans-list empty-state";
    els.spansContainer.textContent = "Henüz seçili bir çalışma izi (trace) yok.";
    els.auditList.innerHTML = `<li class="muted">Süreç başlatıldığında ajan logları burada görünür.</li>`;
    return;
  }

  els.hitlStatusBadge.outerHTML = statusBadgeHtml(session.status).replace(
    "<span",
    '<span id="hitlStatusBadge"'
  );
  els.hitlStatusBadge = document.getElementById("hitlStatusBadge");

  const rec = session.recommendation;
  if (!rec) {
    els.hitlContainer.className = "empty-state";
    const errHtml = (session.errors || []).map((e) => escapeHtml(e)).join("<br/>") || "Öneri üretilemedi.";
    els.hitlContainer.innerHTML = `<strong>Durum:</strong> ${escapeHtml(session.status)}<br/>${errHtml}`;
  } else {
    const cost = rec.cost_breakdown;
    const citationsHtml = (rec.applied_contract_citations || []).length
      ? rec.applied_contract_citations
          .map((c) => `<span class="citation-chip">${escapeHtml(c)}</span>`)
          .join("")
      : `<span class="muted">Sözleşme indirimi yok</span>`;
    const risksHtml = (rec.risk_notes || []).length
      ? `<div style="margin-top:8px; color: var(--warning); font-size:12px;">⚠ ${rec.risk_notes.map((r) => escapeHtml(r)).join(" ")}</div>`
      : "";

    const actionHtml =
      session.status === "awaiting_approval"
        ? `
        <div class="hitl-actions">
          <textarea id="approvalComment" rows="2" placeholder="Yetkili notu ekleyin (opsiyonel)..."></textarea>
          <div class="hitl-buttons">
            <button id="approveBtn" class="btn btn-success" type="button">Onayla &amp; Sipariş Kes</button>
            <button id="rejectBtn" class="btn btn-danger" type="button">Reddet</button>
          </div>
        </div>
      `
        : `<div class="muted" style="margin-top:10px; font-size:13px;">
             Karar: <strong>${escapeHtml(session.approval?.status || session.status)}</strong>
             ${session.approval?.approver_name ? `(${escapeHtml(session.approval.approver_name)})` : ""}
             ${session.logistics_order ? ` • Sipariş: <strong>${escapeHtml(session.logistics_order.order_id)}</strong>` : ""}
           </div>`;

    const comparedList = rec.compared_suppliers || [];
    const comparisonHtml = comparedList.length
      ? `
      <div class="hitl-box" style="margin-top:12px;">
        <h4>Ajanların Yarıştırdığı Tüm Adaylar (Neden Bu Seçildi?)</h4>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Tedarikçi</th>
                <th>Genel Toplam</th>
                <th>Teslim / Puan</th>
                <th>Karar</th>
                <th>Ajan Gerekçesi</th>
              </tr>
            </thead>
            <tbody>
              ${comparedList
                .map(
                  (c) => `
                  <tr>
                    <td><strong>${escapeHtml(c.supplier_name)}</strong><br/><span class="muted">${escapeHtml(c.supplier_id)}</span></td>
                    <td>${c.grand_total !== null && c.grand_total !== undefined ? `<strong>${escapeHtml(c.grand_total)} ${escapeHtml(cost.currency)}</strong>` : '<span class="muted">—</span>'}</td>
                    <td>${escapeHtml(c.lead_time_days)} gün • ${escapeHtml(c.reliability_score)}/5</td>
                    <td>${statusBadgeHtml(c.status)}</td>
                    <td class="muted">${escapeHtml(c.reason)}</td>
                  </tr>
                `
                )
                .join("")}
            </tbody>
          </table>
        </div>
      </div>
    `
      : "";

    els.hitlContainer.className = "";
    els.hitlContainer.innerHTML = `
      <div class="hitl-grid">
        <div class="hitl-box">
          <h4>Tedarikçi &amp; Gerekçe</h4>
          <div><strong>${escapeHtml(rec.selected_supplier_name)}</strong> (${escapeHtml(rec.selected_supplier_id)})</div>
          <div class="muted" style="font-size:12px; margin:4px 0;">Miktar: ${escapeHtml(rec.quantity)} adet • Teslim: ${escapeHtml(rec.expected_delivery_days)} gün</div>
          <p style="font-size:13px; margin:6px 0 0;">${escapeHtml(rec.justification)}</p>
          ${risksHtml}
        </div>
        <div class="hitl-box">
          <h4>Maliyet Dökümü (Python Aracı)</h4>
          <div class="cost-line"><span>Ara Toplam</span><span>${escapeHtml(cost.subtotal)} ${escapeHtml(cost.currency)}</span></div>
          <div class="cost-line"><span>Sözleşme İndirimi (%${escapeHtml(cost.discount_rate)})</span><span>-${escapeHtml(cost.discount_amount)} ${escapeHtml(cost.currency)}</span></div>
          <div class="cost-line"><span>Net Tutar</span><span>${escapeHtml(cost.net_total)} ${escapeHtml(cost.currency)}</span></div>
          <div class="cost-line"><span>KDV (%${escapeHtml(cost.tax_rate)})</span><span>${escapeHtml(cost.tax_amount)} ${escapeHtml(cost.currency)}</span></div>
          <div class="cost-line cost-total"><span>GENEL TOPLAM</span><span>${escapeHtml(cost.grand_total)} ${escapeHtml(cost.currency)}</span></div>
        </div>
      </div>
      <div class="hitl-box">
        <h4>RAG Sözleşme Kaynakları (Citations)</h4>
        <div>${citationsHtml}</div>
      </div>
      ${comparisonHtml}
      ${actionHtml}
    `;

    const approveBtn = document.getElementById("approveBtn");
    const rejectBtn = document.getElementById("rejectBtn");
    if (approveBtn) approveBtn.addEventListener("click", () => sendDecision("approved"));
    if (rejectBtn) rejectBtn.addEventListener("click", () => sendDecision("rejected"));
  }

  const summary = session.trace_summary;
  const spans = session.spans || [];
  if (summary && spans.length) {
    els.traceSummaryBox.classList.remove("hidden");
    els.traceTotalMs.textContent = `${summary.total_duration_ms} ms`;
    els.traceSlowest.textContent = `${summary.slowest_node || "—"} (${summary.slowest_duration_ms} ms)`;
    els.traceCounts.textContent = `${summary.span_count} / ${summary.interrupted_count}`;

    const maxDur = Math.max(...spans.map((s) => s.duration_ms), 0.1);
    els.spansContainer.className = "spans-list";
    els.spansContainer.innerHTML = spans
      .map((s) => {
        const pct = Math.max(6, Math.round((s.duration_ms / maxDur) * 100));
        const badgeType = s.status === "interrupted" ? "interrupted" : s.status === "error" ? "failed" : "completed";
        return `
          <div class="span-row">
            <div class="span-top">
              <strong>${escapeHtml(s.node_name)}</strong>
              <span>${escapeHtml(s.duration_ms)} ms • ${statusBadgeHtml(badgeType)}</span>
            </div>
            <div class="span-bar-track">
              <div class="span-bar-fill ${s.status === "interrupted" ? "interrupted" : ""}" style="width:${pct}%"></div>
            </div>
          </div>
        `;
      })
      .join("");
  }

  const logs = session.audit_log || [];
  els.auditList.innerHTML = logs.map((entry) => `<li>${escapeHtml(entry)}</li>`).join("");
}

async function loadContracts() {
  if (!state.token) return;
  const params = new URLSearchParams({
    active_only: String(els.ragActiveOnly.checked),
  });
  const q = els.ragQueryInput.value.trim();
  if (q) params.set("query", q);

  const data = await apiRequest(`/api/tenants/${state.tenantId}/contracts?${params.toString()}`);
  els.contractsCountBadge.textContent = `${data.contracts.length} Sözleşme`;

  els.contractsGrid.innerHTML = data.contracts
    .map(
      (c) => `
      <div class="contract-card" data-contract-id="${escapeHtml(c.contract_id)}">
        <div class="contract-card-head">
          <div>
            <strong>${escapeHtml(c.contract_id)}</strong>
            <div class="muted" style="font-size:12px;">${escapeHtml(c.supplier_name)} (${escapeHtml(c.supplier_id)}) • ${escapeHtml(c.source_file)}</div>
          </div>
          ${statusBadgeHtml(c.status)}
        </div>
        <div class="muted" style="font-size:12px;">Sözleşme Yılı: ${escapeHtml(c.effective_year)} • ${escapeHtml(c.clause_count)} madde</div>
        <ul class="contract-clauses">
          ${c.clauses.map((cl) => `<li><strong>${escapeHtml(cl.clause_number)}:</strong> ${escapeHtml(cl.title)}</li>`).join("")}
        </ul>
        <div class="contract-hint">Tüm maddeleri ve tam metni oku →</div>
      </div>
    `
    )
    .join("");

  document.querySelectorAll(".contract-card").forEach((card) => {
    card.addEventListener("click", () => openContractModal(card.dataset.contractId));
  });

  if (!q) {
    els.ragResultsContainer.innerHTML = `<div class="empty-state">Arama yapmak için bir sorgu yazıp "RAG ile Ara" butonuna basın.</div>`;
  } else if (!data.search_results.length) {
    els.ragResultsContainer.innerHTML = `<div class="empty-state">Bu şirket ve filtre ayarlarıyla eşleşen aktif sözleşme maddesi bulunamadı.</div>`;
  } else {
    els.ragResultsContainer.innerHTML = data.search_results
      .map(
        (r) => `
        <div class="rag-hit">
          <div class="rag-hit-head">
            <div>
              <strong>${escapeHtml(r.clause_number)} — ${escapeHtml(r.title)}</strong>
              <span class="citation-chip">${escapeHtml(r.citation)}</span>
            </div>
            <div>${statusBadgeHtml(r.status)} <span class="badge badge-purple">RRF: ${escapeHtml(r.rrf_score)}</span></div>
          </div>
          <p>${escapeHtml(r.excerpt)}...</p>
        </div>
      `
      )
      .join("");
  }
}

async function runEvalSuiteUi() {
  els.runEvalBtn.disabled = true;
  els.runEvalBtn.textContent = "Çalıştırılıyor...";
  try {
    const data = await apiRequest("/api/eval/run", { method: "POST" });
    const r = data.report;
    state.evalLoaded = true;

    const cards = [
      ["Genel Başarı", `%${r.overall_pass_rate} (${r.passed_cases}/${r.total_cases})`],
      ["RAG İsabeti", `%${r.rag_precision_score}`],
      ["Eski Sözleşme Sızıntısı", `%${r.expired_contract_leak_rate}`],
      ["Halüsinasyon Oranı", `%${r.citation_hallucination_rate}`],
      ["Finansal Doğruluk", `%${r.financial_math_accuracy}`],
      ["Multi-Tenant İzolasyon", `%${r.multi_tenant_isolation_score}`],
    ];
    els.evalMetricsGrid.innerHTML = cards
      .map(([k, v]) => `<div class="eval-metric-box"><span>${k}</span><strong>${v}</strong></div>`)
      .join("");

    els.evalCasesBody.innerHTML = r.cases
      .map(
        (c) => `
        <tr>
          <td><strong>${escapeHtml(c.case_id)}</strong></td>
          <td><span class="badge badge-info">${escapeHtml(c.category)}</span></td>
          <td>${escapeHtml(c.name)}</td>
          <td>${c.passed ? '<span class="badge badge-success">PASS</span>' : '<span class="badge badge-danger">FAIL</span>'}</td>
          <td>${escapeHtml(c.duration_ms)} ms</td>
          <td class="muted">${escapeHtml(c.details)}</td>
        </tr>
      `
      )
      .join("");

    const actions = ["view", "start_workflow", "approve_order", "manage_tenant"];
    els.rbacMatrixBody.innerHTML = Object.entries(data.rbac_matrix)
      .map(
        ([role, perms]) => `
        <tr>
          <td><strong>${escapeHtml(role)}</strong></td>
          ${actions
            .map((a) =>
              perms.includes(a)
                ? '<td><span class="badge badge-success">İzinli</span></td>'
                : '<td><span class="badge badge-danger">Engelli</span></td>'
            )
            .join("")}
        </tr>
      `
      )
      .join("");
  } finally {
    els.runEvalBtn.disabled = false;
    els.runEvalBtn.textContent = "Eval Sınavını Çalıştır";
  }
}

async function consumeStock(productId, quantity) {
  clearAlert();
  try {
    const updated = await apiRequest(`/api/tenants/${state.tenantId}/products/${productId}/consume`, {
      method: "POST",
      body: JSON.stringify({ quantity }),
    });
    showAlert(
      `${productId} stoğu ${quantity} adet düşürüldü (Yeni stok: ${updated.current_stock} adet${
        updated.is_critical ? " — KRİTİK SEVİYE!" : ""
      }).`,
      updated.is_critical ? "warning" : "success"
    );
    await loadDashboard();
  } catch (err) {
    showAlert(err.message, "error");
  }
}

async function openContractModal(contractId) {
  clearAlert();
  try {
    const data = await apiRequest(
      `/api/tenants/${state.tenantId}/contracts/${contractId}`
    );
    state.activeContractId = contractId;
    state.activeContractFile = data.source_file;
    els.modalContractTitle.textContent = `${data.contract_id} — ${data.supplier_name}`;
    els.modalContractMeta.textContent = `Dosya: ${data.source_file} • Yıl: ${data.effective_year} • Durum: ${data.status.toUpperCase()}`;

    els.modalContractBody.innerHTML = data.clauses
      .map(
        (cl) => `
        <div class="modal-clause">
          <div class="modal-clause-head">
            <strong>${escapeHtml(cl.clause_number)}: ${escapeHtml(cl.title)}</strong>
            <span class="citation-chip">${escapeHtml(cl.citation)}</span>
          </div>
          <p>${escapeHtml(cl.text)}</p>
        </div>
      `
      )
      .join("");
    els.contractModal.classList.remove("hidden");
  } catch (err) {
    showAlert(err.message, "error");
  }
}

function closeContractModal() {
  els.contractModal.classList.add("hidden");
}

async function fetchAuthenticatedBlobUrl(url) {
  const res = await fetch(url, {
    headers: state.token ? { Authorization: `Bearer ${state.token}` } : {},
  });
  if (!res.ok) {
    const errData = await res.json().catch(() => ({}));
    throw new Error(errData.detail || `HTTP ${res.status} hatası`);
  }
  const blob = await res.blob();
  return URL.createObjectURL(blob);
}

async function downloadContract(contractId, filename) {
  clearAlert();
  try {
    const blobUrl = await fetchAuthenticatedBlobUrl(
      `/api/tenants/${state.tenantId}/contracts/${contractId}?download=true`
    );
    const a = document.createElement("a");
    a.href = blobUrl;
    a.download = filename || `${contractId}.md`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);
  } catch (err) {
    showAlert(err.message, "error");
  }
}

async function openOrderDocument(orderId) {
  clearAlert();
  try {
    const blobUrl = await fetchAuthenticatedBlobUrl(
      `/api/tenants/${state.tenantId}/orders/${orderId}/document`
    );
    els.poModalTitle.textContent = `Resmi Satın Alma Emri — ${orderId}`;
    els.poDocFrame.src = blobUrl;
    els.poModal.classList.remove("hidden");
  } catch (err) {
    showAlert(err.message, "error");
  }
}

function closePoModal() {
  els.poModal.classList.add("hidden");
  if (els.poDocFrame.src && els.poDocFrame.src.startsWith("blob:")) {
    URL.revokeObjectURL(els.poDocFrame.src);
  }
  els.poDocFrame.src = "about:blank";
}

async function receiveOrder(orderId) {
  clearAlert();
  try {
    const updated = await apiRequest(
      `/api/tenants/${state.tenantId}/orders/${orderId}/receive`,
      { method: "POST" }
    );
    showAlert(
      `${updated.order_id} teslim alındı! ${updated.quantity} adet ürün stoğa eklendi.`,
      "success"
    );
    await loadDashboard();
  } catch (err) {
    showAlert(err.message, "error");
  }
}

async function startWorkflow(productId) {
  clearAlert();
  try {
    const result = await apiRequest("/api/workflows/start", {
      method: "POST",
      body: JSON.stringify({
        product_id: productId,
        use_live_llm: state.useLiveLlm,
      }),
    });
    state.activeThreadId = result.thread_id;
    showAlert(
      `${productId} için ajanlar çalıştı (Durum: ${result.status}).`,
      result.status === "awaiting_approval" ? "warning" : "success"
    );
    await loadDashboard();
  } catch (err) {
    showAlert(err.message, "error");
  }
}

async function sendDecision(decision) {
  clearAlert();
  const commentEl = document.getElementById("approvalComment");
  const comment = commentEl ? commentEl.value.trim() || null : null;
  try {
    const result = await apiRequest(`/api/workflows/${state.activeThreadId}/decision`, {
      method: "POST",
      body: JSON.stringify({
        decision,
        comment,
      }),
    });
    showAlert(
      decision === "approved"
        ? `Onaylandı! Resmi sipariş: ${result.logistics_order?.order_id || ""}`
        : "Sipariş yetkili tarafından reddedildi; veritabanına kayıt yapılmadı.",
      decision === "approved" ? "success" : "warning"
    );
    await loadDashboard();
  } catch (err) {
    showAlert(err.message, "error");
  }
}

// --- EVENT LISTENERS ---
document.querySelectorAll(".nav-item").forEach((link) => {
  link.addEventListener("click", (e) => {
    e.preventDefault();
    navigateTo(link.dataset.route, true);
  });
});

window.addEventListener("popstate", () => {
  navigateTo(window.location.pathname, false);
});

els.tenantSelect.addEventListener("change", () => {
  state.activeThreadId = null;
  adminImpersonate(state.role, els.tenantSelect.value);
});

els.roleSelect.addEventListener("change", () => {
  adminImpersonate(els.roleSelect.value, state.tenantId);
});

els.returnAdminBtn.addEventListener("click", () => {
  adminImpersonate("admin", state.baseTenantId);
});

els.logoutBtn.addEventListener("click", async () => {
  try {
    await apiRequest("/api/auth/logout", { method: "POST" });
  } catch (_) {}
  clearAuthSession();
});

els.loginForm.addEventListener("submit", (e) => {
  e.preventDefault();
  performLogin(els.loginUsername.value.trim(), els.loginPassword.value, false);
});

els.liveLlmToggle.addEventListener("change", () => {
  state.useLiveLlm = els.liveLlmToggle.checked;
  els.liveLlmLabel.textContent = state.useLiveLlm ? "Canlı Gemini LLM" : "Offline Mod";
});

els.themeToggleBtn.addEventListener("click", () => {
  const current = document.documentElement.getAttribute("data-theme") || "dark";
  applyTheme(current === "dark" ? "light" : "dark");
});

els.resetDemoBtn.addEventListener("click", async () => {
  clearAlert();
  try {
    await apiRequest("/api/demo/reset", { method: "POST" });
    state.activeThreadId = null;
    showAlert("Demo veritabanı ve tüm oturumlar sıfırlandı.", "success");
    await loadDashboard();
  } catch (err) {
    showAlert(err.message, "error");
  }
});

els.ragSearchBtn.addEventListener("click", () => {
  clearAlert();
  loadContracts().catch((e) => showAlert(e.message, "error"));
});

document.querySelectorAll(".chip-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    els.ragQueryInput.value = btn.dataset.q;
    loadContracts().catch((e) => showAlert(e.message, "error"));
  });
});

els.runEvalBtn.addEventListener("click", () => {
  clearAlert();
  runEvalSuiteUi().catch((e) => showAlert(e.message, "error"));
});

els.modalDownloadBtn.addEventListener("click", () => {
  if (state.activeContractId) {
    downloadContract(state.activeContractId, state.activeContractFile);
  }
});

els.modalCloseBtn.addEventListener("click", closeContractModal);
els.modalBackdrop.addEventListener("click", closeContractModal);
els.poModalCloseBtn.addEventListener("click", closePoModal);
els.poModalBackdrop.addEventListener("click", closePoModal);

if (els.tempPasswordDismissBtn) {
  els.tempPasswordDismissBtn.addEventListener("click", hideTempPasswordBox);
}

if (els.refreshUsersBtn) {
  els.refreshUsersBtn.addEventListener("click", () => {
    clearAlert();
    loadUsers();
  });
}

if (els.createUserForm) {
  els.createUserForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    clearAlert();
    try {
      const res = await apiRequest("/api/users", {
        method: "POST",
        body: JSON.stringify({
          email: els.newUserEmail.value.trim(),
          display_name: els.newUserDisplayName.value.trim(),
          role: els.newUserRole.value,
        }),
      });
      els.createUserForm.reset();
      showTempPasswordBox("Yeni kullanıcı oluşturuldu", res.user.email, res.temporary_password);
      await loadUsers();
    } catch (err) {
      showAlert(err.message, "error");
    }
  });
}

if (els.forcePasswordLogoutBtn) {
  els.forcePasswordLogoutBtn.addEventListener("click", async () => {
    try {
      await apiRequest("/api/auth/logout", { method: "POST" });
    } catch (_) {}
    clearAuthSession();
  });
}

if (els.forcePasswordForm) {
  els.forcePasswordForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    els.forcePasswordError.classList.add("hidden");
    const curPw = els.forceCurrentPassword.value;
    const newPw = els.forceNewPassword.value;
    const confPw = els.forceConfirmPassword.value;
    if (newPw !== confPw) {
      els.forcePasswordError.textContent = "Yeni şifreler birbiriyle eşleşmiyor.";
      els.forcePasswordError.classList.remove("hidden");
      return;
    }
    try {
      await apiRequest("/api/auth/change-password", {
        method: "POST",
        body: JSON.stringify({ current_password: curPw, new_password: newPw }),
      });
      els.forcePasswordForm.reset();
      state.mustChangePassword = false;
      const saved = JSON.parse(localStorage.getItem("procureai_session") || "{}");
      saved.must_change_password = false;
      localStorage.setItem("procureai_session", JSON.stringify(saved));
      els.forcePasswordOverlay.classList.add("hidden");
      showAlert("Şifreniz başarıyla güncellendi.", "success");
      navigateTo(state.route, true);
      await loadDashboard();
    } catch (err) {
      els.forcePasswordError.textContent = err.message;
      els.forcePasswordError.classList.remove("hidden");
    }
  });
}
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeContractModal();
    closePoModal();
  }
});

// İlk açılış: Önce kayıtlı oturum/rol geri yüklenir, SONRA route guard çalışır
applyTheme(localStorage.getItem("procurement_theme") || "dark");
initHealthAndDemoMode();

const savedSession = localStorage.getItem("procureai_session");
if (state.token && savedSession) {
  try {
    applyAuthSession(JSON.parse(savedSession));
    navigateTo(state.route, false);
    if (!state.mustChangePassword) {
      loadDashboard()
        .then(() => {
          if (state.route === "/users" && state.role === "admin") return loadUsers();
          if (state.route === "/contracts") return loadContracts();
          return null;
        })
        .catch(() => clearAuthSession());
    }
  } catch (_) {
    clearAuthSession();
    navigateTo("/", false);
  }
} else {
  clearAuthSession();
  navigateTo("/", false);
}
