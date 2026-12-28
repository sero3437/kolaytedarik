// ProcureAI Commercial SaaS — Çok Sayfalı İstemci Uygulaması
const ROUTES = {
  "/": {
    id: "page-dashboard",
    title: "Kontrol Merkezi",
    subtitle: "Onayınızı bekleyen siparişler ve güncel stok durumu",
  },
  "/orders": {
    id: "page-orders",
    title: "Siparişler",
    subtitle: "Onaylanan siparişler ve teslimat takibi",
  },
  "/contracts": {
    id: "page-contracts",
    title: "Sözleşmeler",
    subtitle: "Tedarikçi sözleşme arşivi ve arama",
  },
  "/history": {
    id: "page-history",
    title: "Karar Geçmişi",
    subtitle: "Talep, onay, red, tedarikçi değişikliği ve teslim kayıtları",
  },
  "/eval": {
    id: "page-eval",
    title: "Sistem Testleri",
    subtitle: "Otomatik kalite ölçümleri ve yetki tablosu",
  },
  "/users": {
    id: "page-users",
    title: "Kullanıcı Yönetimi",
    subtitle: "Şirket kullanıcılarını ekleme, rol güncelleme, pasife alma ve şifre sıfırlama",
  },
};

const ROLE_LABELS_TR = {
  viewer: "İzleyici",
  operator: "Operatör",
  approver: "Onay Yetkilisi",
  admin: "Yönetici",
};

function formatMoneyTR(value, currency = "TRY") {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "Bilinmiyor";
  }
  const formatted = new Intl.NumberFormat("tr-TR", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(Number(value));
  const unit = String(currency || "TRY").toUpperCase() === "TRY" ? "TL" : String(currency).toUpperCase();
  return `${formatted} ${unit}`;
}

function formatDateTimeTR(value) {
  if (!value) return "Bilinmiyor";
  const raw = String(value).trim();
  // Saat dilimi eki yoksa UTC kabul et; arayüzde daima Europe/Istanbul (DD.MM.YYYY HH:MM) göster
  const hasTz = /(?:Z|[+-]\d{2}:\d{2})$/i.test(raw);
  const dt = new Date(hasTz ? raw : `${raw}Z`);
  if (Number.isNaN(dt.getTime())) return raw;
  const parts = new Intl.DateTimeFormat("tr-TR", {
    timeZone: "Europe/Istanbul",
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(dt);
  const get = (t) => parts.find((p) => p.type === t)?.value || "00";
  return `${get("day")}.${get("month")}.${get("year")} ${get("hour")}:${get("minute")}`;
}

function formatDateTR(value) {
  if (!value) return "Bilinmiyor";
  const raw = String(value).trim();
  const m = raw.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (m) return `${m[3]}.${m[2]}.${m[1]}`;
  return formatDateTimeTR(raw).slice(0, 10);
}

function humanizeErrorMessage(msg) {
  const raw = String(msg || "Bir hata oluştu.");
  if (state.role === "admin") return raw;
  if (/RBAC|yetkisine sahip değil/i.test(raw)) {
    return "Bu işlemi yapmak için yetkiniz bulunmuyor.";
  }
  if (/Cross-Tenant|şirketine ait/i.test(raw)) {
    return "Yalnızca kendi şirketinize ait kayıtları görüntüleyebilir veya değiştirebilirsiniz.";
  }
  if (/thread_id/i.test(raw)) {
    return "Bu işlem için zaten aktif bir talep bulunuyor.";
  }
  return raw;
}

function showDecisionFeedback(message, type = "success") {
  if (!els.decisionFeedback) {
    showAlert(message, type);
    return;
  }
  els.decisionFeedback.textContent = message;
  els.decisionFeedback.className = `alert card-feedback ${type}`;
}

function clearDecisionFeedback() {
  if (!els.decisionFeedback) return;
  els.decisionFeedback.textContent = "";
  els.decisionFeedback.className = "alert card-feedback hidden";
}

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
  userName: "",
  userId: null,
  mustChangePassword: false,
  decisionInFlight: false,
  pendingConfirm: null,
  selectedSuppliers: {},
  historyEvents: [],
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
  loginCard: document.getElementById("loginCard"),
  loginSubtitle: document.getElementById("loginSubtitle"),
  loginDesc: document.getElementById("loginDesc"),
  loginForm: document.getElementById("loginForm"),
  loginUsername: document.getElementById("loginUsername"),
  loginPassword: document.getElementById("loginPassword"),
  loginPasswordLabel: document.getElementById("loginPasswordLabel"),
  loginError: document.getElementById("loginError"),
  demoAccountsPanel: document.getElementById("demoAccountsPanel"),
  demoAccountsGrid: document.getElementById("demoAccountsGrid"),
  liveLlmToggle: document.getElementById("liveLlmToggle"),
  liveLlmLabel: document.getElementById("liveLlmLabel"),
  liveLlmPill: document.getElementById("liveLlmPill"),
  decisionFeedback: document.getElementById("decisionFeedback"),
  myRequestsPanel: document.getElementById("myRequestsPanel"),
  myRequestsBody: document.getElementById("myRequestsBody"),
  adminTechDetails: document.getElementById("adminTechDetails"),
  confirmDecisionModal: document.getElementById("confirmDecisionModal"),
  confirmModalBackdrop: document.getElementById("confirmModalBackdrop"),
  confirmModalCloseBtn: document.getElementById("confirmModalCloseBtn"),
  confirmModalTitle: document.getElementById("confirmModalTitle"),
  confirmModalSubtitle: document.getElementById("confirmModalSubtitle"),
  confirmModalSummary: document.getElementById("confirmModalSummary"),
  confirmCommentLabel: document.getElementById("confirmCommentLabel"),
  confirmDecisionComment: document.getElementById("confirmDecisionComment"),
  confirmModalError: document.getElementById("confirmModalError"),
  confirmCancelBtn: document.getElementById("confirmCancelBtn"),
  confirmSubmitBtn: document.getElementById("confirmSubmitBtn"),
  themeToggleBtn: document.getElementById("themeToggleBtn"),
  resetDemoBtn: document.getElementById("resetDemoBtn"),
  alertBanner: document.getElementById("alertBanner"),
  fallbackStatusBanner: document.getElementById("fallbackStatusBanner"),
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
  ordersPanelTitle: document.getElementById("ordersPanelTitle"),
  ordersPanelDesc: document.getElementById("ordersPanelDesc"),
  contractsSearchTitle: document.getElementById("contractsSearchTitle"),
  contractsSearchDesc: document.getElementById("contractsSearchDesc"),
  contractsFilterBadge: document.getElementById("contractsFilterBadge"),
  quickQueriesLabel: document.getElementById("quickQueriesLabel"),
  quickQueriesButtons: document.getElementById("quickQueriesButtons"),
  contractsArchiveDesc: document.getElementById("contractsArchiveDesc"),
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
  historyTableBody: document.getElementById("historyTableBody"),
  historyFilterSelect: document.getElementById("historyFilterSelect"),
  refreshHistoryBtn: document.getElementById("refreshHistoryBtn"),
  appShell: document.querySelector(".app-shell"),
  mobileMenuToggleBtn: document.getElementById("mobileMenuToggleBtn"),
};

function setMobileMenuOpen(open) {
  if (!els.appShell || !els.mobileMenuToggleBtn) return;
  els.appShell.classList.toggle("mobile-menu-open", Boolean(open));
  els.mobileMenuToggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
  els.mobileMenuToggleBtn.textContent = open ? "Kapat ✕" : "Menü ☰";
}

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
    interrupted: ["Onay Bekliyor", "badge-warning"],
    completed: ["Tamamlandı", "badge-success"],
    rejected: ["Reddedildi", "badge-danger"],
    cancelled: ["İptal Edildi", "badge-neutral"],
    failed: ["Durduruldu", "badge-danger"],
    created: ["Sipariş Oluşturuldu", "badge-success"],
    delivered: ["Teslim Alındı", "badge-info"],
    active: ["Geçerli", "badge-success"],
    expired: ["Süresi Dolmuş", "badge-danger"],
    selected: ["✓ Önerilen", "badge-success"],
    alternative: ["Alternatif", "badge-neutral"],
    over_budget: ["Bütçe Dışı", "badge-danger"],
    filtered_out: ["Uygun Değil", "badge-danger"],
  };
  const [label, cls] = map[status] || [escapeHtml(status), "badge-neutral"];
  return `<span class="badge ${cls}">${label}</span>`;
}

function updateSidebarIdentity() {
  const roleLabel = ROLE_LABELS_TR[state.role] || state.role;
  els.sidebarUser.textContent = state.userName || "Bilinmiyor";
  els.sidebarTenant.textContent = state.role === "admin" ? state.tenantId : (els.statTenantName?.textContent || "Şirket");
  els.sidebarRole.textContent = roleLabel;

  const canDemoSwitch = state.demoMode && state.baseRole === "admin";
  const isAdmin = state.role === "admin";
  els.adminControls.classList.toggle("hidden", !canDemoSwitch);
  els.lockedUserBadge.classList.toggle("hidden", canDemoSwitch);
  els.resetDemoBtn.classList.toggle("hidden", !canDemoSwitch);
  if (els.liveLlmPill) els.liveLlmPill.classList.toggle("hidden", !isAdmin);
  if (els.adminTechDetails) els.adminTechDetails.classList.toggle("hidden", !isAdmin);

  // Yetkiye göre menü öğelerini göster/gizle
  const isApproverOrAdmin = state.role === "approver" || state.role === "admin";
  const historyNav = document.querySelector('.nav-item[data-route="/history"]');
  const evalNav = document.querySelector('.nav-item[data-route="/eval"]');
  const usersNav = document.querySelector('.nav-item[data-route="/users"]');
  if (historyNav) historyNav.classList.toggle("hidden", !isApproverOrAdmin);
  if (evalNav) evalNav.classList.toggle("hidden", !isAdmin);
  if (usersNav) usersNav.classList.toggle("hidden", !isAdmin);

  if (canDemoSwitch) {
    els.tenantSelect.value = state.tenantId;
    els.roleSelect.value = state.role;
    const isImpersonating = state.role !== "admin" || state.tenantId !== state.baseTenantId;
    els.returnAdminBtn.classList.toggle("hidden", !isImpersonating);
  } else {
    els.lockedUserText.textContent = `${state.userName} • ${roleLabel}`;
  }
  updatePlainLanguageCopy();
  renderContractPresetButtons();
}

function updatePlainLanguageCopy() {
  const isAdmin = state.role === "admin";
  if (els.ordersPanelTitle) {
    els.ordersPanelTitle.textContent = isAdmin
      ? "Resmi Satın Alma Siparişleri (Logistics Agent)"
      : "Resmi Satın Alma Siparişleri";
  }
  if (els.ordersPanelDesc) {
    els.ordersPanelDesc.textContent = isAdmin
      ? "Yalnızca HITL onayından geçen ve şirket izolasyonu doğrulanan siparişler"
      : "Yalnızca yetkili onayından geçen ve şirketinize ait siparişler";
  }
  if (els.contractsSearchTitle) {
    els.contractsSearchTitle.textContent = isAdmin
      ? "Hibrit RAG Sözleşme Arama Testi (ChromaDB + BM25 + RRF)"
      : "Sözleşme Arama";
  }
  if (els.contractsSearchDesc) {
    els.contractsSearchDesc.textContent = isAdmin
      ? "Süresi dolmuş 2024 sözleşmelerinin ve diğer şirket belgelerinin nasıl elendiğini canlı test edin"
      : "Geçerli sözleşme maddelerinde arama yapın; süresi dolmuş ve diğer şirketlere ait belgeler gizlenir";
  }
  if (els.contractsFilterBadge) {
    els.contractsFilterBadge.textContent = isAdmin ? "Pre-Filtering Aktif" : "Yalnızca Şirketiniz";
  }
  if (els.ragSearchBtn) {
    els.ragSearchBtn.textContent = isAdmin ? "RAG ile Ara" : "Ara";
  }
  if (els.quickQueriesLabel) {
    els.quickQueriesLabel.textContent = isAdmin ? "Hazır Jüri Testleri:" : "Örnek Aramalar:";
  }
  if (els.contractsArchiveDesc) {
    els.contractsArchiveDesc.textContent = isAdmin
      ? "Madde bazlı (Structure-Aware) indekslenmiş belgeler"
      : "Şirketinize ait sözleşme belgeleri ve maddeleri";
  }
}

function renderContractPresetButtons() {
  if (!els.quickQueriesButtons) return;
  const isAdmin = state.role === "admin";
  let presets;
  if (state.tenantId === "tenant_anadolu") {
    presets = [
      { q: "toplu alım iskonto", label: isAdmin ? 'Anlamsal: "toplu alım iskonto"' : "Toplu alım indirimi" },
      { q: "AB-PRD-001", label: isAdmin ? 'Tam Kod (BM25): "AB-PRD-001"' : "Ürün: AB-PRD-001" },
      { q: "50 adet üzeri %25 kampanya indirimi", label: '2024 Tuzağı: "%25 kampanya"' },
      {
        q: "%35 özel indirim Medikal Sensör Kartı",
        label: isAdmin ? 'Cross-Tenant Tuzağı: "Medikal %35"' : 'Diğer Şirket: "Medikal %35"',
      },
    ];
  } else if (state.tenantId === "tenant_beta") {
    presets = [
      { q: "özel indirim", label: "Özel indirim" },
      { q: "Medikal Sensör Kartı", label: "Medikal Sensör Kartı" },
      { q: "50 adet üzeri %25 kampanya indirimi", label: '2024 Tuzağı: "%25 kampanya"' },
      { q: "MCU-32", label: isAdmin ? 'Cross-Tenant Tuzağı: "MCU-32"' : 'Diğer Şirket: "MCU-32"' },
    ];
  } else {
    presets = [
      { q: "toplu alım indirimi", label: isAdmin ? 'Anlamsal: "toplu alım indirimi"' : "Toplu alım indirimi" },
      { q: "MCU-32", label: isAdmin ? 'Tam Kod (BM25): "MCU-32"' : "Ürün: MCU-32" },
      { q: "50 adet üzeri %25 kampanya indirimi", label: '2024 Tuzağı: "%25 kampanya"' },
      {
        q: "%35 özel indirim Medikal Sensör Kartı",
        label: isAdmin ? 'Cross-Tenant Tuzağı: "Medikal %35"' : 'Diğer Şirket: "Medikal %35"',
      },
    ];
  }
  els.quickQueriesButtons.innerHTML = presets
    .map(
      (p) => `<button class="chip-btn" type="button" data-q="${escapeHtml(p.q)}">${escapeHtml(p.label)}</button>`
    )
    .join("");
  els.quickQueriesButtons.querySelectorAll(".chip-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      els.ragQueryInput.value = btn.dataset.q;
      loadContracts().catch((e) => showAlert(e.message, "error"));
    });
  });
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
  state.userId = sessionData.user_id || null;
  state.mustChangePassword = Boolean(sessionData.must_change_password);
  localStorage.setItem("procureai_token", sessionData.token);
  localStorage.setItem("procureai_session", JSON.stringify(sessionData));
  els.loginOverlay.classList.add("hidden");
  if (els.forcePasswordOverlay) {
    els.forcePasswordOverlay.classList.toggle("hidden", !state.mustChangePassword);
  }
  updateSidebarIdentity();
}

function clearSensitiveFormFields() {
  if (els.loginUsername) els.loginUsername.value = "";
  if (els.loginPassword) els.loginPassword.value = "";
  if (els.loginError) {
    els.loginError.textContent = "";
    els.loginError.classList.add("hidden");
  }
  if (els.forceCurrentPassword) els.forceCurrentPassword.value = "";
  if (els.forceNewPassword) els.forceNewPassword.value = "";
  if (els.forceConfirmPassword) els.forceConfirmPassword.value = "";
  if (els.forcePasswordError) {
    els.forcePasswordError.textContent = "";
    els.forcePasswordError.classList.add("hidden");
  }
  hideTempPasswordBox();
}

function clearAuthSession() {
  state.token = null;
  state.baseRole = null;
  state.baseTenantId = null;
  state.userId = null;
  state.mustChangePassword = false;
  state.selectedSuppliers = {};
  state.historyEvents = [];
  localStorage.removeItem("procureai_token");
  localStorage.removeItem("procureai_session");
  clearSensitiveFormFields();
  clearDecisionFeedback();
  clearAlert();
  if (els.usersTableBody) {
    els.usersTableBody.innerHTML = "";
  }
  if (els.historyTableBody) {
    els.historyTableBody.innerHTML = "";
  }
  if (els.forcePasswordOverlay) {
    els.forcePasswordOverlay.classList.add("hidden");
  }
  els.loginOverlay.classList.remove("hidden");
  setMobileMenuOpen(false);
  if (state.route === "/users" || state.route === "/eval" || state.route === "/history") {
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
    updateFallbackBanner(health);
  } catch (_) {
    state.demoMode = false;
  }
  els.demoAccountsPanel.classList.toggle("hidden", !state.demoMode);
  if (els.loginCard) {
    els.loginCard.classList.toggle("single-col", !state.demoMode);
  }
  if (els.loginSubtitle) {
    els.loginSubtitle.textContent = state.demoMode
      ? "Rol Tabanlı Demo Girişi"
      : "Güvenli Kullanıcı Girişi";
  }
  if (els.loginDesc) {
    els.loginDesc.textContent = state.demoMode
      ? "Normal kullanıcılar yalnızca kendi rolüyle işlem yapar. Demo yönetici hesabıyla sunum için roller arasında geçiş yapabilirsiniz."
      : "Devam etmek için şirket e-posta adresiniz ve şifrenizle giriş yapın.";
  }
  if (els.loginUsername) {
    els.loginUsername.placeholder = state.demoMode
      ? "ör. alpha.admin@example.com"
      : "ornek@sirket.com";
  }
  els.loginPasswordLabel.textContent = state.demoMode ? "Şifre (Demo: 1234)" : "Şifre";
  if (state.demoMode) {
    await loadDemoAccounts().catch(() => {});
  }
  updateSidebarIdentity();
}

async function loadDemoAccounts() {
  const data = await apiRequest("/api/auth/accounts");
  // Demo şirket geçiş kutusunu veritabanındaki aktif demo şirketlerle dinamik doldur
  if (els.tenantSelect && Array.isArray(data.accounts)) {
    const seen = new Map();
    data.accounts.forEach((acc) => {
      if (!seen.has(acc.tenant_id)) {
        seen.set(acc.tenant_id, acc.tenant_name || acc.tenant_id);
      }
    });
    if (seen.size > 0) {
      els.tenantSelect.innerHTML = Array.from(seen.entries())
        .map(([tid, tname]) => `<option value="${escapeHtml(tid)}">${escapeHtml(tname)}</option>`)
        .join("");
      els.tenantSelect.value = state.tenantId;
    }
  }
  els.demoAccountsGrid.innerHTML = data.accounts
    .map((acc) => {
      const roleTr = ROLE_LABELS_TR[acc.role] || acc.role;
      const badgeTone = acc.role === "admin" ? "completed" : acc.role === "approver" ? "awaiting_approval" : "active";
      const companyName = acc.tenant_name || acc.tenant_id;
      return `
      <button class="demo-account-btn" type="button" data-user="${escapeHtml(acc.email)}">
        <strong>${escapeHtml(acc.user_name)}</strong>
        <span>${escapeHtml(companyName)}</span> • ${statusBadgeHtml(badgeTone).replace(/>[^<]+</, `>${escapeHtml(roleTr)}<`)}
      </button>
    `;
    })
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
    clearSensitiveFormFields();
    clearDecisionFeedback();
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
    state.selectedSuppliers = {};
    await loadDashboard();
    if (state.route === "/contracts") await loadContracts();
    if (state.route === "/history") {
      if (state.role === "approver" || state.role === "admin") {
        await loadHistory();
      } else {
        navigateTo("/", false);
      }
    }
  } catch (err) {
    showAlert(err.message, "error");
  }
}

function navigateTo(route, push = true) {
  let target = ROUTES[route] ? route : "/";
  // Admin dışı kullanıcılar /eval ve /users; operator/viewer /history sayfasına erişemez
  const isApproverOrAdmin = state.role === "approver" || state.role === "admin";
  if (
    state.token &&
    ((state.role !== "admin" && (target === "/users" || target === "/eval")) ||
      (!isApproverOrAdmin && target === "/history"))
  ) {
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
  } else if (target === "/history" && isApproverOrAdmin) {
    loadHistory().catch((e) => showAlert(humanizeErrorMessage(e.message), "error"));
  } else if (target === "/eval" && !state.evalLoaded && state.role === "admin") {
    runEvalSuiteUi().catch((e) => showAlert(e.message, "error"));
  } else if (target === "/users" && state.role === "admin") {
    loadUsers().catch((e) => showAlert(e.message, "error"));
  }
  setMobileMenuOpen(false);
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
  updateSidebarIdentity();

  renderProducts(data.products);
  renderOrders(data.orders);
  renderMyRequests();
  renderSessionPills();
  renderActiveSession();
  updateFallbackBanner(data);
}

function renderProducts(products) {
  if (!products.length) {
    els.productsBody.innerHTML = `<tr><td colspan="5" class="muted">Kayıtlı ürün yok.</td></tr>`;
    return;
  }
  const canStart = state.role !== "viewer";
  const isAdmin = state.role === "admin";
  els.productsBody.innerHTML = products
    .map((p) => {
      const stockBadge = p.is_critical
        ? `<span class="badge badge-danger">${escapeHtml(p.current_stock)} / ${escapeHtml(p.reorder_point)} Kritik</span>`
        : `<span class="badge badge-success">${escapeHtml(p.current_stock)} / ${escapeHtml(p.reorder_point)} Yeterli</span>`;
      const budgetText = p.unit_budget_limit ? formatMoneyTR(p.unit_budget_limit, "TRY") : "Belirtilmedi";
      const productCell = isAdmin
        ? `<strong>${escapeHtml(p.name)}</strong><br/><span class="muted">${escapeHtml(p.product_id)} • ${escapeHtml(p.sku)}</span>`
        : `<strong>${escapeHtml(p.name)}</strong>`;

      let actionCell;
      if (!canStart) {
        actionCell = `<span class="muted" style="font-size:12px;">Yalnızca görüntüleme</span>`;
      } else {
        const parts = [];
        if (p.has_pending_request) {
          parts.push(`<span class="badge badge-warning">Onay bekliyor</span>`);
        } else if (Number(p.open_order_quantity || 0) > 0) {
          parts.push(`<span class="badge badge-info">Sipariş yolda</span>`);
        } else {
          parts.push(
            `<button class="btn btn-primary btn-sm start-btn" data-product="${escapeHtml(p.product_id)}">Teklif İste</button>`
          );
        }
        // "-50 Stok Düş" yalnızca DEMO_MODE=true iken görünür
        if (state.demoMode) {
          parts.push(
            `<button class="btn btn-secondary btn-sm consume-btn" data-product="${escapeHtml(p.product_id)}" title="Deneme amaçlı stok azaltma (-50 adet)">-50 Stok Düş</button>`
          );
        }
        actionCell = `<div class="action-row">${parts.join("")}</div>`;
      }
      return `
        <tr>
          <td>${productCell}</td>
          <td>${stockBadge}</td>
          <td>${escapeHtml(p.target_stock)} ${escapeHtml(p.unit)}</td>
          <td>${budgetText}</td>
          <td>${actionCell}</td>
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

function getComparisonStatusBadge(status) {
  if (status === "selected") return `<span class="badge badge-success">Önerildi</span>`;
  if (status === "alternative") return `<span class="badge badge-info">Alternatif</span>`;
  if (status === "over_budget") return `<span class="badge badge-danger">Bütçe Dışı</span>`;
  return `<span class="badge badge-warning">Elendi</span>`;
}

function buildComparisonPanelHtml(snapshot, opts = {}) {
  const rows = snapshot?.compared_suppliers || [];
  if (!rows.length) return "";
  const qty = snapshot.quantity;
  const maxLt = snapshot.max_lead_time_days;
  const unitLimit = snapshot.unit_budget_limit;
  const maxBudget = snapshot.max_total_budget;
  const ruleText =
    snapshot.selection_rule ||
    "Koşulları sağlayan teklifler arasında KDV dahil en düşük toplam tutar seçilir; tutarlar eşitse güvenilirlik puanı yüksek olan öne geçer.";

  const cheaperEliminated = rows.filter(
    (r) => r.cheaper_than_selected && r.status !== "selected" && r.status !== "alternative"
  );
  const cheaperAlertHtml = cheaperEliminated
    .map((r) => {
      const totalTxt = r.grand_total !== null && r.grand_total !== undefined
        ? formatMoneyTR(r.grand_total, r.currency || "TRY")
        : `${formatMoneyTR(r.unit_price, r.currency || "TRY")} / birim`;
      return `
        <div class="comparison-warning-box">
          <strong>Elenen daha ucuz teklif var:</strong> ${escapeHtml(r.supplier_name)} (${escapeHtml(totalTxt)}) — ${escapeHtml(r.reason)}
        </div>`;
    })
    .join("");

  const limitsParts = [];
  if (maxLt !== null && maxLt !== undefined) {
    limitsParts.push(`<span>Teslim sınırı: <strong>${escapeHtml(maxLt)} gün</strong></span>`);
  }
  if (unitLimit !== null && unitLimit !== undefined) {
    limitsParts.push(`<span>Birim bütçe sınırı: <strong>${escapeHtml(formatMoneyTR(unitLimit, "TRY"))}</strong></span>`);
  }
  if (maxBudget !== null && maxBudget !== undefined) {
    limitsParts.push(`<span>Toplam bütçe sınırı (KDV dahil): <strong>${escapeHtml(formatMoneyTR(maxBudget, "TRY"))}</strong></span>`);
  }
  if (qty !== null && qty !== undefined) {
    limitsParts.push(`<span>Miktar: <strong>${escapeHtml(qty)} adet</strong></span>`);
  }

  const rowsHtml = rows
    .map((r) => {
      const curr = r.currency || "TRY";
      const badges = [];
      if (r.is_cheapest) badges.push(`<span class="comp-tag cheapest">En ucuz</span>`);
      if (r.is_fastest) badges.push(`<span class="comp-tag fastest">En hızlı</span>`);
      if (r.is_most_reliable) badges.push(`<span class="comp-tag reliable">En güvenilir</span>`);
      const badgesHtml = badges.length ? `<div class="comp-badges">${badges.join("")}</div>` : "";

      const totalTxt =
        r.grand_total !== null && r.grand_total !== undefined
          ? formatMoneyTR(r.grand_total, curr)
          : `Karşılaştırılamaz (${curr})`;
      const discTxt =
        r.discount_rate && Number(r.discount_rate) > 0
          ? `%${String(r.discount_rate).replace(".", ",")}`
          : "Yok (%0)";
      const stockTxt =
        r.stock_arrives_in_time === true
          ? "Yetişir"
          : r.stock_arrives_in_time === false
          ? "Yetişmeyebilir"
          : "Bilinmiyor";
      const relTxt = `${String(Number(r.reliability_score).toFixed(1)).replace(".", ",")} / 5`;

      let calcHtml = "";
      if (r.subtotal !== null && r.subtotal !== undefined && qty) {
        const taxRateTxt = r.tax_rate !== null && r.tax_rate !== undefined ? r.tax_rate : 20;
        const noteText = r.discount_note || "Bu tedarikçi için aktif sözleşme indirimi yok.";
        calcHtml = `
          <details class="calc-details">
            <summary>Hesabı göster</summary>
            <div class="calc-breakdown-box">
              <div>${escapeHtml(formatMoneyTR(r.unit_price, curr))} × ${escapeHtml(qty)} adet = <strong>${escapeHtml(formatMoneyTR(r.subtotal, curr))}</strong></div>
              <div>İndirim (${escapeHtml(discTxt)}): <strong>-${escapeHtml(formatMoneyTR(r.discount_amount || 0, curr))}</strong></div>
              <div>Net tutar: <strong>${escapeHtml(formatMoneyTR(r.net_total, curr))}</strong></div>
              <div>KDV (%${escapeHtml(String(taxRateTxt).replace(".", ","))}): <strong>+${escapeHtml(formatMoneyTR(r.tax_amount || 0, curr))}</strong></div>
              <div>Genel toplam: <strong>${escapeHtml(totalTxt)}</strong></div>
              <div class="calc-note">${escapeHtml(noteText)}</div>
            </div>
          </details>`;
      } else if (r.discount_note) {
        calcHtml = `
          <details class="calc-details">
            <summary>Hesabı göster</summary>
            <div class="calc-breakdown-box">
              <div>${escapeHtml(r.discount_note)}</div>
            </div>
          </details>`;
      }

      const rowCls =
        r.status === "selected"
          ? "is-selected"
          : r.status === "over_budget" || r.status === "filtered_out"
          ? "is-eliminated"
          : "";

      return `
        <tr class="${rowCls}">
          <td data-label="Tedarikçi">
            <strong>${escapeHtml(r.supplier_name)}</strong>
            ${badgesHtml}
          </td>
          <td data-label="Birim Fiyat">${escapeHtml(formatMoneyTR(r.unit_price, curr))}</td>
          <td data-label="İndirim">${escapeHtml(discTxt)}</td>
          <td data-label="KDV Dahil Toplam">
            <strong>${escapeHtml(totalTxt)}</strong>
            ${calcHtml}
          </td>
          <td data-label="Teslim Süresi">${escapeHtml(r.lead_time_days)} gün</td>
          <td data-label="Stok Yetişir mi?">${escapeHtml(stockTxt)}</td>
          <td data-label="En Az Alım">${escapeHtml(r.moq)} adet</td>
          <td data-label="Güvenilirlik">${escapeHtml(relTxt)}</td>
          <td data-label="Sonuç">
            ${getComparisonStatusBadge(r.status)}
            <div class="muted" style="font-size:11.5px; margin-top:4px;">${escapeHtml(r.reason || "")}</div>
          </td>
        </tr>`;
    })
    .join("");

  const summaryLabel = opts.summaryLabel || `Tüm teklifleri karşılaştır (${rows.length} teklif)`;
  const openAttr = opts.open ? " open" : "";
  const detailsCls = opts.compact ? "history-comparison-details" : "comparison-details";

  return `
    <details class="${detailsCls}"${openAttr}>
      <summary>${escapeHtml(summaryLabel)}</summary>
      <div class="comparison-body">
        <div class="comparison-meta-box">
          <div><strong>Seçim kuralı:</strong> ${escapeHtml(ruleText)}</div>
          <div class="comparison-limits-row">${limitsParts.join("")}</div>
        </div>
        ${cheaperAlertHtml}
        <div class="comparison-table-wrap">
          <table class="comparison-table">
            <thead>
              <tr>
                <th>Tedarikçi</th>
                <th>Birim Fiyat</th>
                <th>İndirim</th>
                <th>KDV Dahil Toplam</th>
                <th>Teslim Süresi</th>
                <th>Stok Yetişir mi?</th>
                <th>En Az Alım</th>
                <th>Güvenilirlik</th>
                <th>Sonuç</th>
              </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
      </div>
    </details>`;
}

function renderMyRequests() {
  if (!els.myRequestsPanel || !els.myRequestsBody) return;
  const isApproverOrAdmin = state.role === "approver" || state.role === "admin";
  const rows = isApproverOrAdmin
    ? state.sessions.filter((s) => s.status === "failed" || s.is_mine || s.status === "rejected" || s.status === "cancelled")
    : state.sessions.filter((s) => s.is_mine);

  if (!rows.length || state.role === "viewer") {
    els.myRequestsPanel.classList.add("hidden");
    return;
  }
  const titleEl = document.getElementById("myRequestsTitle");
  const subEl = document.getElementById("myRequestsSubtitle");
  if (titleEl && subEl) {
    titleEl.textContent = isApproverOrAdmin ? "Sonuçlanan ve Durdurulan Talepler" : "Başlattığım Talepler";
    subEl.textContent = isApproverOrAdmin
      ? "Reddedilen, iptal edilen ve teklif alınamayan taleplerin nedenleri"
      : "Başlattığınız satın alma taleplerinin güncel durumu ve nedenleri";
  }

  els.myRequestsPanel.classList.remove("hidden");
  els.myRequestsBody.innerHTML = `
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Ürün</th>
            <th>Tedarikçi</th>
            <th>Tutar</th>
            <th>Durum</th>
            <th>Açıklama / Neden</th>
          </tr>
        </thead>
        <tbody>
          ${rows
            .map((s) => {
              const rec = s.recommendation;
              const sup = rec?.selected_supplier_name || "—";
              const total = rec?.cost_breakdown
                ? formatMoneyTR(rec.cost_breakdown.grand_total, rec.cost_breakdown.currency)
                : "—";
              const detailText =
                s.status === "failed"
                  ? s.failure_reason || (s.errors || []).find((e) => !String(e).startsWith("Eskalasyon:")) || "Uygun tedarikçi teklifi bulunamadı."
                  : s.status === "rejected"
                  ? s.approval?.comment || "Yetkili tarafından reddedildi."
                  : s.status === "cancelled"
                  ? "Teklif bilgileri güncelliğini yitirdiği için iptal edildi."
                  : s.status === "awaiting_approval"
                  ? "Yetkili onayı bekleniyor."
                  : "Tamamlandı.";
              const compRow =
                s.status === "failed" && s.comparison_snapshot?.compared_suppliers?.length
                  ? `<tr class="myreq-comp-row"><td colspan="5">${buildComparisonPanelHtml(s.comparison_snapshot, {
                      summaryLabel: `Elenen teklifleri karşılaştır (${s.comparison_snapshot.compared_suppliers.length} teklif)`,
                      open: true,
                    })}</td></tr>`
                  : "";
              return `
                <tr>
                  <td><strong>${escapeHtml(s.product_name || "Bilinmiyor")}</strong></td>
                  <td>${escapeHtml(sup)}</td>
                  <td>${escapeHtml(total)}</td>
                  <td>${statusBadgeHtml(s.status)}</td>
                  <td class="${s.status === "failed" ? "" : "muted"}" style="${s.status === "failed" ? "color:var(--danger);" : ""}">${escapeHtml(detailText)}</td>
                </tr>${compRow}`;
            })
            .join("")}
        </tbody>
      </table>
    </div>`;
}

function renderOrders(orders) {
  const totalSpend = orders.reduce((acc, o) => acc + Number(o.grand_total || 0), 0);
  const uniqueSuppliers = new Set(orders.map((o) => o.supplier_id)).size;

  els.ordersTotalCount.textContent = String(orders.length);
  els.ordersTotalSpend.textContent = formatMoneyTR(totalSpend, "TRY");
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
        <td>
          <strong>${escapeHtml(o.product_name || o.product_id)}</strong>
          <span class="sub-code">${escapeHtml(o.product_id)}</span>
        </td>
        <td>
          <strong>${escapeHtml(o.supplier_name || o.supplier_id)}</strong>
          <span class="sub-code">${escapeHtml(o.supplier_id)}</span>
        </td>
        <td>${escapeHtml(o.quantity)} adet</td>
        <td><strong>${escapeHtml(formatMoneyTR(o.grand_total, o.currency))}</strong></td>
        <td>${escapeHtml(formatDateTR(o.estimated_delivery_date))}</td>
        <td class="muted">${escapeHtml(formatDateTimeTR(o.created_at))}</td>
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

function getEligibleSuppliers(rec) {
  if (!rec) return [];
  return (rec.compared_suppliers || []).filter(
    (c) => (c.status === "selected" || c.status === "alternative") && c.grand_total !== null && c.grand_total !== undefined
  );
}

function getSelectedSupplierView(session) {
  const rec = session?.recommendation;
  if (!rec) return null;
  const cost = rec.cost_breakdown || {};
  const currency = cost.currency || "TRY";
  const eligible = getEligibleSuppliers(rec);
  const chosenId = state.selectedSuppliers[session.thread_id] || rec.selected_supplier_id;
  const chosen = eligible.find((c) => c.supplier_id === chosenId);

  if (!chosen || chosen.supplier_id === rec.selected_supplier_id) {
    return {
      supplierId: rec.selected_supplier_id,
      supplierName: rec.selected_supplier_name,
      leadTimeDays: rec.expected_delivery_days,
      grandTotal: cost.grand_total,
      discountRate: Number(cost.discount_rate || 0),
      discountAmount: Number(cost.discount_amount || 0),
      currency,
      isOverride: false,
      originalSupplierName: rec.selected_supplier_name,
      originalGrandTotal: cost.grand_total,
      eligible,
    };
  }

  const qty = Number(rec.quantity || 0);
  const subtotal = Math.round(Number(chosen.unit_price) * qty * 100) / 100;
  const discRate = Number(chosen.discount_rate || 0);
  const discAmount = Math.round(subtotal * (discRate / 100) * 100) / 100;
  return {
    supplierId: chosen.supplier_id,
    supplierName: chosen.supplier_name,
    leadTimeDays: chosen.lead_time_days,
    grandTotal: chosen.grand_total,
    discountRate: discRate,
    discountAmount: discAmount,
    currency,
    isOverride: true,
    originalSupplierName: rec.selected_supplier_name,
    originalGrandTotal: cost.grand_total,
    eligible,
  };
}

function buildTradeoffHtml(rec, inv, activeSupplierId = null) {
  const compared = getEligibleSuppliers(rec);
  if (compared.length < 2) return "";
  const currency = rec.cost_breakdown?.currency || "TRY";
  const cheapest = [...compared].sort((a, b) => Number(a.grand_total) - Number(b.grand_total))[0];
  const fastest = [...compared].sort((a, b) => Number(a.lead_time_days) - Number(b.lead_time_days))[0];
  if (cheapest.supplier_id === fastest.supplier_id) return "";

  const currentId = activeSupplierId || rec.selected_supplier_id;
  const daysOut = inv?.days_until_stockout;
  const stockNote = (days) => {
    if (daysOut === null || daysOut === undefined) return "stok süresi bilinmiyor";
    return Number(days) > Number(daysOut) ? "stok bitebilir" : "stok yetişir";
  };
  const diff = Number(fastest.grand_total) - Number(cheapest.grand_total);
  const diffText = diff > 0 ? ` (+${formatMoneyTR(diff, currency)})` : "";

  return `
    <div class="tradeoff-row">
      <div class="tradeoff-pill ${cheapest.supplier_id === currentId ? "recommended" : ""}">
        <strong>Ucuz Seçenek:</strong> ${escapeHtml(cheapest.supplier_name)} — ${escapeHtml(cheapest.lead_time_days)} günde gelir, ${stockNote(cheapest.lead_time_days)} (${escapeHtml(formatMoneyTR(cheapest.grand_total, currency))})
      </div>
      <div class="tradeoff-pill ${fastest.supplier_id === currentId ? "recommended" : ""}">
        <strong>Hızlı Seçenek:</strong> ${escapeHtml(fastest.supplier_name)} — ${escapeHtml(fastest.lead_time_days)} günde gelir, ${stockNote(fastest.lead_time_days)}${escapeHtml(diffText)}
      </div>
    </div>`;
}

function openConfirmDecisionModal(session, decision) {
  if (!session || !session.recommendation) return;
  const rec = session.recommendation;
  const view = getSelectedSupplierView(session);
  const isApprove = decision === "approved";
  const needsOverrideReason = isApprove && view && view.isOverride;
  state.pendingConfirm = { threadId: session.thread_id, decision, session, view };

  els.confirmModalTitle.textContent = isApprove ? "Siparişi Onayla" : "Siparişi Reddet";
  els.confirmModalSubtitle.textContent = needsOverrideReason
    ? "Önerilen tedarikçi yerine farklı bir tedarikçi seçtiniz; gerekçe yazmanız zorunludur."
    : isApprove
    ? "Onayladığınızda resmi sipariş kaydı oluşturulacaktır."
    : "Reddetme için kısa bir gerekçe yazmanız zorunludur.";
  const origNote = needsOverrideReason
    ? `<div style="margin-top:4px; font-size:12px;" class="muted"><strong>İlk öneri:</strong> ${escapeHtml(view.originalSupplierName)} (${escapeHtml(formatMoneyTR(view.originalGrandTotal, view.currency))})</div>`
    : "";
  els.confirmModalSummary.innerHTML = `
    <div><strong>Ürün:</strong> ${escapeHtml(session.product_name || "Bilinmiyor")} (${rec.quantity ?? "Bilinmiyor"} adet)</div>
    <div><strong>Tedarikçi:</strong> ${escapeHtml(view?.supplierName || "Bilinmiyor")}</div>
    <div><strong>Teslim Süresi:</strong> ${view?.leadTimeDays !== null && view?.leadTimeDays !== undefined ? `${escapeHtml(view.leadTimeDays)} gün` : "Bilinmiyor"}</div>
    <div><strong>Toplam Tutar (KDV dahil):</strong> ${escapeHtml(view ? formatMoneyTR(view.grandTotal, view.currency) : "Bilinmiyor")}</div>
    ${origNote}
  `;
  els.confirmCommentLabel.textContent = !isApprove
    ? "Reddetme Gerekçesi (zorunlu)"
    : needsOverrideReason
    ? "Tedarikçi Değişiklik Gerekçesi (zorunlu)"
    : "Not (isteğe bağlı)";
  els.confirmDecisionComment.value = "";
  els.confirmDecisionComment.placeholder = !isApprove
    ? "Örn. Bu hafta bütçe donduruldu."
    : needsOverrideReason
    ? "Örn. Stok bitmeden hızlı teslimat için bu tedarikçi seçildi."
    : "İsteğe bağlı kısa bir not...";
  els.confirmModalError.classList.add("hidden");
  els.confirmModalError.textContent = "";
  els.confirmSubmitBtn.textContent = isApprove ? "Evet, Onayla" : "Evet, Reddet";
  els.confirmSubmitBtn.className = `btn ${isApprove ? "btn-success" : "btn-danger"}`;
  els.confirmSubmitBtn.disabled = false;
  els.confirmCancelBtn.disabled = false;
  els.confirmDecisionModal.classList.remove("hidden");
}

function closeConfirmDecisionModal() {
  if (state.decisionInFlight) return;
  state.pendingConfirm = null;
  els.confirmDecisionModal.classList.add("hidden");
}

function renderActiveSession() {
  const pendingSessions = state.sessions.filter((s) => s.status === "awaiting_approval");
  const canApproveRole = state.role === "approver" || state.role === "admin";
  const canSelfApproveDemo = state.demoMode && state.baseRole === "admin";

  if (!pendingSessions.length) {
    els.hitlStatusBadge.className = "badge badge-neutral";
    els.hitlStatusBadge.textContent = "Bekleyen Yok";
    els.hitlContainer.className = "empty-state";
    els.hitlContainer.textContent = "Şu anda onayınızı bekleyen sipariş yok.";
  } else {
    els.hitlStatusBadge.className = "badge badge-warning";
    els.hitlStatusBadge.textContent = `${pendingSessions.length} Talep Bekliyor`;
    els.hitlContainer.className = "";
    els.hitlContainer.innerHTML = pendingSessions
      .map((s) => {
        const rec = s.recommendation;
        const inv = s.inventory_analysis;
        const view = getSelectedSupplierView(s);
        const productName = s.product_name || inv?.product_name || "Bilinmiyor";
        const qtyText = rec?.quantity !== undefined && rec?.quantity !== null ? `${escapeHtml(rec.quantity)} adet` : "Bilinmiyor";
        const stockDays = inv?.days_until_stockout;
        const stockText = inv
          ? `${escapeHtml(inv.current_stock)} adet kaldı${stockDays !== null && stockDays !== undefined ? `, ~${String(stockDays).replace(".", ",")} günde bitecek` : " (tükenme süresi: Bilinmiyor)"}`
          : "Bilinmiyor";
        const supplierText = view?.supplierName
          ? `${escapeHtml(view.supplierName)}${view.leadTimeDays ? ` (${escapeHtml(view.leadTimeDays)} günde teslim)` : ""}`
          : "Bilinmiyor";
        const totalText = view ? formatMoneyTR(view.grandTotal, view.currency) : "Bilinmiyor";
        const savingText = view
          ? view.discountAmount > 0
            ? `${formatMoneyTR(view.discountAmount, view.currency)} tasarruf (%${String(view.discountRate).replace(".", ",")} sözleşme indirimi)`
            : "Ek indirim yok"
          : "Bilinmiyor";
        const rejectImpact =
          stockDays !== null && stockDays !== undefined
            ? `Sipariş açılmaz; ürün yaklaşık ${String(stockDays).replace(".", ",")} gün içinde tükenme riski taşır.`
            : "Sipariş açılmaz; stok durumu takip edilmelidir.";

        const isOutdated = s.verification_status === "outdated";
        const isCheckFailed = s.verification_status === "check_failed";
        const isVerified = s.verification_status === "verified";
        const verifyPillHtml = isVerified
          ? `<span class="verification-pill verified">✓ Kontrol edildi</span>`
          : isCheckFailed
          ? `<span class="verification-pill outdated">! Kontrol edilemedi</span>`
          : isOutdated
          ? `<span class="verification-pill outdated">! Yeniden kontrol gerekli</span>`
          : "";
        const outdatedBannerHtml = isCheckFailed
          ? `<div class="comparison-warning-box danger"><strong>Şu anda kontrol edilemedi:</strong> Güvenlik nedeniyle onay geçici olarak kapalıdır. Talep iptal edilmedi; lütfen daha sonra tekrar deneyin.</div>`
          : isOutdated
          ? `<div class="comparison-warning-box danger"><strong>Onay engellendi:</strong> ${escapeHtml(s.verification_message || "Teklif bilgileri değişti.")} Yeni karşılaştırma başlatın veya bu talebi reddedin.</div>`
          : "";
        const comparisonSnapshot = s.live_comparison || s.comparison_snapshot || (rec?.compared_suppliers ? {
          quantity: rec.quantity,
          max_lead_time_days: rec.max_lead_time_days,
          unit_budget_limit: rec.unit_budget_limit,
          max_total_budget: rec.max_total_budget,
          selection_rule: rec.selection_rule,
          compared_suppliers: rec.compared_suppliers,
        } : null);
        const comparisonHtml = comparisonSnapshot ? buildComparisonPanelHtml(comparisonSnapshot) : "";

        const isOwnBlocked = s.is_mine && !canSelfApproveDemo;
        const showButtons = canApproveRole && !isOwnBlocked && rec;
        const approveDisabled = state.decisionInFlight || isCheckFailed || (isOutdated && !(view && view.isOverride));
        const supplierSelectHtml =
          showButtons && view && view.eligible.length > 1
            ? `<div class="supplier-override-row">
                 <label class="muted" style="font-size:11px;">Tedarikçi seç:</label>
                 <select class="supplier-override-select" data-thread="${escapeHtml(s.thread_id)}" aria-label="Tedarikçi seçimi">
                   ${view.eligible
                     .map((c) => {
                       const tag = c.status === "selected" ? "Önerilen" : "Alternatif";
                       return `<option value="${escapeHtml(c.supplier_id)}" ${c.supplier_id === view.supplierId ? "selected" : ""}>${tag}: ${escapeHtml(c.supplier_name)} — ${escapeHtml(c.lead_time_days)} gün — ${escapeHtml(formatMoneyTR(c.grand_total, view.currency))}</option>`;
                     })
                     .join("")}
                 </select>
               </div>`
            : "";
        const overrideBadge =
          view && view.isOverride
            ? `<span class="badge badge-info" style="margin-left:6px;">Alternatif seçildi</span>`
            : "";
        const actionsHtml = showButtons
          ? `<div style="display:flex; gap:10px; flex-wrap:wrap;">
               <button class="btn btn-success card-approve-btn" type="button" data-thread="${escapeHtml(s.thread_id)}" ${approveDisabled ? "disabled" : ""}>Onayla</button>
               <button class="btn btn-danger card-reject-btn" type="button" data-thread="${escapeHtml(s.thread_id)}" ${state.decisionInFlight ? "disabled" : ""}>Reddet</button>
             </div>`
          : `<span class="muted" style="font-size:12.5px;">${
              canApproveRole && isOwnBlocked
                ? "Bu talebi siz başlattığınız için başka bir yetkili onaylamalıdır."
                : "Onay yetkisi yalnızca Onay Yetkilisi ve Yönetici rollerindedir."
            }</span>`;

        const actionNote = view && view.isOverride
          ? `İlk öneri ${escapeHtml(view.originalSupplierName)} (${escapeHtml(formatMoneyTR(view.originalGrandTotal, view.currency))}) yerine ${escapeHtml(view.supplierName)} seçildi; onayda gerekçe istenecektir.`
          : rec
          ? escapeHtml(rec.justification)
          : "Teklif özeti bulunmuyor.";

        return `
          <article class="approval-hero-card" data-thread="${escapeHtml(s.thread_id)}">
            <div class="approval-card-head">
              <div>
                <h3 class="approval-product-title">${escapeHtml(productName)}${overrideBadge}</h3>
                <div class="muted" style="font-size:12.5px;">${escapeHtml(s.is_mine ? "Başlattığınız talep onay bekliyor" : "Onayınızı bekleyen satın alma talebi")}</div>
              </div>
              <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                ${verifyPillHtml}
                <span class="badge badge-warning">Onay Bekliyor</span>
              </div>
            </div>

            ${outdatedBannerHtml}

            <div class="approval-facts-grid">
              <div class="approval-fact">
                <span class="approval-fact-label">Ne alınıyor?</span>
                <span class="approval-fact-value">${qtyText}</span>
              </div>
              <div class="approval-fact">
                <span class="approval-fact-label">Neden alınıyor?</span>
                <span class="approval-fact-value risk">${stockText}</span>
              </div>
              <div class="approval-fact">
                <span class="approval-fact-label">Kimden alınıyor?</span>
                <span class="approval-fact-value">${supplierText}</span>
                ${supplierSelectHtml}
              </div>
              <div class="approval-fact">
                <span class="approval-fact-label">Toplam tutar (KDV dahil)</span>
                <span class="approval-fact-value accent">${escapeHtml(totalText)}</span>
              </div>
              <div class="approval-fact">
                <span class="approval-fact-label">Tasarruf</span>
                <span class="approval-fact-value saving">${escapeHtml(savingText)}</span>
              </div>
              <div class="approval-fact">
                <span class="approval-fact-label">Reddedilirse ne olur?</span>
                <span class="approval-fact-value">${escapeHtml(rejectImpact)}</span>
              </div>
            </div>

            ${rec ? buildTradeoffHtml(rec, inv, view?.supplierId) : ""}

            ${comparisonHtml}

            <div class="approval-actions-bar">
              <span class="muted" style="font-size:12.5px;">${actionNote}</span>
              ${actionsHtml}
            </div>
          </article>`;
      })
      .join("");

    els.hitlContainer.querySelectorAll(".supplier-override-select").forEach((sel) => {
      sel.addEventListener("change", () => {
        state.selectedSuppliers[sel.dataset.thread] = sel.value;
        renderActiveSession();
      });
    });
    els.hitlContainer.querySelectorAll(".card-approve-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sess = pendingSessions.find((x) => x.thread_id === btn.dataset.thread);
        openConfirmDecisionModal(sess, "approved");
      });
    });
    els.hitlContainer.querySelectorAll(".card-reject-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sess = pendingSessions.find((x) => x.thread_id === btn.dataset.thread);
        openConfirmDecisionModal(sess, "rejected");
      });
    });
  }

  // Admin Teknik Detaylar (varsayılanı kapalı <details> içinde)
  const session = state.sessions.find((s) => s.thread_id === state.activeThreadId) || state.sessions[0];
  if (!session || state.role !== "admin") {
    els.traceSummaryBox.classList.add("hidden");
    els.spansContainer.className = "spans-list empty-state";
    els.spansContainer.textContent = "Henüz seçili bir çalışma kaydı yok.";
    els.auditList.innerHTML = `<li class="muted">Talep başlatıldığında teknik adımlar burada görünür.</li>`;
    return;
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

function updateFallbackBanner(payload) {
  if (!els.fallbackStatusBanner) return;
  if (payload && Object.prototype.hasOwnProperty.call(payload, "llm_fallback_active")) {
    state.lastLlmFallbackMessage = payload.llm_fallback_active
      ? (payload.llm_fallback_message || "")
      : "";
  }
  const msgs = [];
  if (payload && payload.embedding_fallback_active && payload.embedding_status_message) {
    msgs.push(payload.embedding_status_message);
  }
  if (state.lastLlmFallbackMessage) {
    msgs.push(state.lastLlmFallbackMessage);
  }
  if (msgs.length > 0) {
    els.fallbackStatusBanner.textContent = msgs.join(" • ");
    els.fallbackStatusBanner.classList.remove("hidden");
  } else {
    els.fallbackStatusBanner.textContent = "";
    els.fallbackStatusBanner.classList.add("hidden");
  }
}

async function loadContracts() {
  if (!state.token) return;
  const params = new URLSearchParams({
    active_only: String(els.ragActiveOnly.checked),
  });
  const q = els.ragQueryInput.value.trim();
  if (q) params.set("query", q);

  const data = await apiRequest(`/api/tenants/${state.tenantId}/contracts?${params.toString()}`);
  updateFallbackBanner(data);
  els.contractsCountBadge.textContent = `${data.contracts.length} Sözleşme`;

  els.contractsGrid.innerHTML = data.contracts
    .map(
      (c) => `
      <div class="contract-card" data-contract-id="${escapeHtml(c.contract_id)}" tabindex="0" role="button" aria-label="${escapeHtml(c.contract_id)} sözleşmesini aç">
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
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openContractModal(card.dataset.contractId);
      }
    });
  });

  if (!q) {
    const btnLabel = state.role === "admin" ? "RAG ile Ara" : "Ara";
    els.ragResultsContainer.innerHTML = `<div class="empty-state">Arama yapmak için bir sorgu yazıp "${btnLabel}" butonuna basın.</div>`;
  } else if (!data.search_results.length) {
    els.ragResultsContainer.innerHTML = `<div class="empty-state">Bu şirket ve filtre ayarlarıyla eşleşen aktif sözleşme maddesi bulunamadı.</div>`;
  } else {
    const isAdmin = state.role === "admin";
    els.ragResultsContainer.innerHTML = data.search_results
      .map(
        (r) => `
        <div class="rag-hit">
          <div class="rag-hit-head">
            <div>
              <strong>${escapeHtml(r.clause_number)} — ${escapeHtml(r.title)}</strong>
              ${isAdmin ? `<span class="citation-chip">${escapeHtml(r.citation)}</span>` : ""}
            </div>
            <div>${statusBadgeHtml(r.status)}${isAdmin ? ` <span class="badge badge-purple">RRF: ${escapeHtml(r.rrf_score)}</span>` : ""}</div>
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
    updateFallbackBanner(result);
    state.activeThreadId = result.thread_id;
    const productLabel = result.inventory_analysis?.product_name || "Seçili ürün";
    if (result.status === "failed") {
      const reason =
        result.failure_reason ||
        (result.errors || []).find((e) => !String(e).startsWith("Eskalasyon:")) ||
        "Uygun tedarikçi teklifi bulunamadı.";
      showDecisionFeedback(`${productLabel} için talep oluşturulamadı: ${reason}`, "error");
    } else if (result.status === "awaiting_approval") {
      showDecisionFeedback(`${productLabel} için satın alma talebi oluşturuldu (Onay Bekliyor).`, "warning");
    } else {
      showDecisionFeedback(`${productLabel} için işlem tamamlandı; yeni sipariş gerekmedi.`, "success");
    }
    await loadDashboard();
  } catch (err) {
    showAlert(err.message, "error");
  }
}

function historyBadgeHtml(action, label) {
  const clsMap = {
    workflow_started: "badge-info",
    workflow_approved: "badge-success",
    workflow_rejected: "badge-danger",
    supplier_changed: "badge-purple",
    order_received: "badge-success",
    workflow_stale_cancelled: "badge-warning",
    workflow_failed: "badge-danger",
    workflow_recovered_completed: "badge-info",
  };
  return `<span class="badge ${clsMap[action] || "badge-neutral"}">${escapeHtml(label)}</span>`;
}

function renderHistoryTable() {
  if (!els.historyTableBody) return;
  const filter = els.historyFilterSelect?.value || "all";
  const rows =
    filter === "all"
      ? state.historyEvents
      : state.historyEvents.filter((ev) => ev.action === filter);

  if (!rows.length) {
    els.historyTableBody.innerHTML = `<tr><td colspan="5" class="muted">Gösterilecek karar kaydı bulunamadı.</td></tr>`;
    return;
  }

  els.historyTableBody.innerHTML = rows
    .map((ev) => {
      const d = ev.details || {};
      const dateStr = formatDateTimeTR(ev.created_at);
      let detailParts = [];
      if (ev.action === "supplier_changed") {
        const origTotal = formatMoneyTR(d.original_grand_total, d.currency || "TRY");
        const newTotal = formatMoneyTR(d.new_grand_total, d.currency || "TRY");
        detailParts.push(
          `<div class="history-change-note">${escapeHtml(d.original_supplier_name || "Bilinmiyor")} (${escapeHtml(origTotal)}) → ${escapeHtml(d.selected_supplier_name || "Bilinmiyor")} (${escapeHtml(newTotal)})</div>`
        );
      } else if ((ev.action === "workflow_approved" || ev.action === "workflow_recovered_completed") && d.supplier_name) {
        const total = d.grand_total !== undefined ? ` — ${formatMoneyTR(d.grand_total, d.currency || "TRY")}` : "";
        const poNote = d.order_id ? ` (${d.order_id})` : "";
        detailParts.push(`<div><strong>${escapeHtml(d.supplier_name)}</strong>${escapeHtml(total)}${escapeHtml(poNote)}</div>`);
      }
      if (ev.reason) {
        detailParts.push(`<div class="${ev.action === "workflow_failed" ? "" : "muted"}" style="${ev.action === "workflow_failed" ? "color:var(--danger);" : ""}">${escapeHtml(ev.reason)}</div>`);
      }
      if (!detailParts.length) {
        detailParts.push(`<span class="muted">—</span>`);
      }
      const historyCompRow = d.comparison_snapshot?.compared_suppliers?.length
        ? `<tr class="history-comp-row"><td colspan="5">${buildComparisonPanelHtml(d.comparison_snapshot, {
            compact: true,
            summaryLabel: `Karşılaştırmayı göster (${d.comparison_snapshot.compared_suppliers.length} teklif)`,
          })}</td></tr>`
        : "";
      return `
        <tr>
          <td data-label="Tarih" class="muted" style="white-space:nowrap;">${escapeHtml(dateStr)}</td>
          <td data-label="İşlem">${historyBadgeHtml(ev.action, ev.action_label)}</td>
          <td data-label="Ürün"><strong>${escapeHtml(ev.product_name || "—")}</strong></td>
          <td data-label="İşlemi Yapan">${escapeHtml(ev.actor_name || "Sistem")}</td>
          <td data-label="Detay / Gerekçe">${detailParts.join("")}</td>
        </tr>${historyCompRow}`;
    })
    .join("");
}

async function loadHistory() {
  if (!state.token || (state.role !== "approver" && state.role !== "admin")) return;
  if (!els.historyTableBody) return;
  els.historyTableBody.innerHTML = `<tr><td colspan="5" class="muted">Karar geçmişi yükleniyor...</td></tr>`;
  try {
    const data = await apiRequest(`/api/tenants/${state.tenantId}/history`);
    state.historyEvents = data.events || [];
    renderHistoryTable();
  } catch (err) {
    els.historyTableBody.innerHTML = `<tr><td colspan="5" class="muted">${escapeHtml(humanizeErrorMessage(err.message))}</td></tr>`;
    showAlert(humanizeErrorMessage(err.message), "error");
  }
}

async function sendDecision(threadId, decision, comment, view = null) {
  if (state.decisionInFlight) return;
  clearDecisionFeedback();
  state.decisionInFlight = true;
  if (els.confirmSubmitBtn) {
    els.confirmSubmitBtn.disabled = true;
    els.confirmSubmitBtn.textContent = "İşleniyor...";
  }
  if (els.confirmCancelBtn) els.confirmCancelBtn.disabled = true;
  els.hitlContainer.querySelectorAll("button").forEach((b) => { b.disabled = true; });
  try {
    const body = {
      decision,
      comment: comment || null,
    };
    if (decision === "approved" && view) {
      body.selected_supplier_id = view.supplierId;
      body.expected_grand_total = Number(view.grandTotal);
      if (view.isOverride) {
        body.override_reason = comment || "";
      }
    }
    const result = await apiRequest(`/api/workflows/${threadId}/decision`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    delete state.selectedSuppliers[threadId];
    state.decisionInFlight = false;
    closeConfirmDecisionModal();
    showDecisionFeedback(
      decision === "approved"
        ? `Sipariş onaylandı ve oluşturuldu (${result.logistics_order?.order_id || "—"}). Tedarikçiye henüz iletilmedi.`
        : "Talep reddedildi; sipariş oluşturulmadı.",
      decision === "approved" ? "success" : "warning"
    );
    await loadDashboard();
  } catch (err) {
    state.decisionInFlight = false;
    closeConfirmDecisionModal();
    showDecisionFeedback(humanizeErrorMessage(err.message), "error");
    await loadDashboard().catch(() => {});
  } finally {
    state.decisionInFlight = false;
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

els.runEvalBtn.addEventListener("click", () => {
  clearAlert();
  runEvalSuiteUi().catch((e) => showAlert(e.message, "error"));
});

els.modalDownloadBtn.addEventListener("click", () => {
  if (state.activeContractId) {
    downloadContract(state.activeContractId, state.activeContractFile);
  }
});

if (els.confirmModalCloseBtn) els.confirmModalCloseBtn.addEventListener("click", closeConfirmDecisionModal);
if (els.confirmModalBackdrop) els.confirmModalBackdrop.addEventListener("click", closeConfirmDecisionModal);
if (els.confirmCancelBtn) els.confirmCancelBtn.addEventListener("click", closeConfirmDecisionModal);
if (els.confirmSubmitBtn) {
  els.confirmSubmitBtn.addEventListener("click", () => {
    if (!state.pendingConfirm) return;
    const { threadId, decision, view } = state.pendingConfirm;
    const comment = (els.confirmDecisionComment.value || "").trim();
    if (decision === "rejected" && !comment) {
      els.confirmModalError.textContent = "Siparişi reddetmek için lütfen kısa bir gerekçe yazın.";
      els.confirmModalError.classList.remove("hidden");
      return;
    }
    if (decision === "approved" && view && view.isOverride && !comment) {
      els.confirmModalError.textContent = "Farklı bir tedarikçi seçtiğinizde gerekçe yazmanız zorunludur.";
      els.confirmModalError.classList.remove("hidden");
      return;
    }
    sendDecision(threadId, decision, comment, view);
  });
}

if (els.historyFilterSelect) {
  els.historyFilterSelect.addEventListener("change", renderHistoryTable);
}
if (els.refreshHistoryBtn) {
  els.refreshHistoryBtn.addEventListener("click", () => {
    clearAlert();
    loadHistory();
  });
}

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
      clearSensitiveFormFields();
      state.userId = null;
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
if (els.mobileMenuToggleBtn) {
  els.mobileMenuToggleBtn.addEventListener("click", () => {
    const isOpen = els.appShell?.classList.contains("mobile-menu-open");
    setMobileMenuOpen(!isOpen);
  });
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeConfirmDecisionModal();
    closeContractModal();
    closePoModal();
    setMobileMenuOpen(false);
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
          if (state.route === "/history" && (state.role === "approver" || state.role === "admin")) return loadHistory();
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
