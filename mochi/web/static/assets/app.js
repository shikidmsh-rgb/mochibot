/* MochiBot Companion PWA — Shell, Auth, Theme, Room Bridge & Settings */
(function () {
  "use strict";

  const BOOT = window.__MOCHI_WEB_BOOT__ || {
    basePath: "/app",
    appName: "Mochi",
    authMode: "none",
    adminExtras: false,
  };
  const BASE = BOOT.basePath || "/app";
  const HEADER = { "X-Mochi-Web": "1" };
  const THEME_KEY = "mochi_web_theme_v1";

  const state = {
    authenticated: false,
    authMode: BOOT.authMode || "none",
    authConfigured: false,
    adminExtras: !!BOOT.adminExtras,
    page: "chat",
    themePref: "auto",
    resolvedTheme: "light",
    roomLoaded: false,
    settingsData: null,
    coreSha: "",
    coreMode: "edit",
    pushReg: null,
    pushSubscribed: false,
    pushEndpoint: "",
    pushBusy: false,
  };

  const qs = id => document.getElementById(id);

  function escapeHtml(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderMarkdown(raw) {
    const text = String(raw ?? "");
    const blocks = [];
    let idx = 0;
    const tokenized = text.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, _lang, code) => {
      const token = `\x00CODE${idx++}\x00`;
      blocks.push(`<pre><code>${escapeHtml(code.replace(/\n$/, ""))}</code></pre>`);
      return token;
    });

    const lines = tokenized.split(/\r?\n/);
    const out = [];
    let inList = false;
    const closeList = () => {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
    };
    const inline = s =>
      escapeHtml(s)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
        .replace(/\*([^*]+)\*/g, "<em>$1</em>")
        .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');

    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) {
        closeList();
        continue;
      }
      const codeMatch = trimmed.match(/^\x00CODE(\d+)\x00$/);
      if (codeMatch) {
        closeList();
        out.push(blocks[Number(codeMatch[1])] || "");
        continue;
      }
      if (/^[-*•]\s+/.test(trimmed)) {
        if (!inList) {
          out.push("<ul>");
          inList = true;
        }
        out.push(`<li>${inline(trimmed.replace(/^[-*•]\s+/, ""))}</li>`);
        continue;
      }
      closeList();
      if (/^###\s+/.test(trimmed)) {
        out.push(`<h4>${inline(trimmed.replace(/^###\s+/, ""))}</h4>`);
      } else if (/^##\s+/.test(trimmed)) {
        out.push(`<h3>${inline(trimmed.replace(/^##\s+/, ""))}</h3>`);
      } else if (/^#\s+/.test(trimmed)) {
        out.push(`<h2>${inline(trimmed.replace(/^#\s+/, ""))}</h2>`);
      } else {
        out.push(`<p>${inline(line)}</p>`);
      }
    }
    closeList();
    return out.join("").replace(/\x00CODE(\d+)\x00/g, (_, n) => blocks[Number(n)] || "");
  }

  let toastTimer = null;
  function flash(msg, ms = 2600) {
    const el = qs("toast");
    if (!el || !msg) return;
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.hidden = true;
    }, ms);
  }

  async function api(path, opts = {}) {
    const method = opts.method || "GET";
    const headers = { ...HEADER, ...(opts.headers || {}) };
    let body = opts.body;
    if (body !== undefined && !(body instanceof FormData) && typeof body !== "string") {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    const resp = await fetch(`${BASE}/api/${path}`, {
      method,
      credentials: "same-origin",
      headers,
      body,
    });
    if (resp.status === 401) {
      if (state.authenticated) {
        state.authenticated = false;
        showLogin();
      }
      const errData = await resp.json().catch(() => ({}));
      const err = new Error(errData.detail || "登录已失效，请重新登录。");
      err.status = 401;
      throw err;
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const err = new Error(data.detail || `请求失败 (${resp.status})`);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  // ── Theme engine + Room iframe sync ──────────────────────────────────────

  const mediaDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)");

  function applyTheme(pref) {
    state.themePref = pref || "auto";
    try {
      localStorage.setItem(THEME_KEY, state.themePref);
    } catch (_) {}
    const isDark =
      state.themePref === "dark" ||
      (state.themePref === "auto" && mediaDark && mediaDark.matches);
    state.resolvedTheme = isDark ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.resolvedTheme);
    const metaTheme = qs("meta-theme-color");
    if (metaTheme) metaTheme.content = isDark ? "#101220" : "#f4f5fb";
    const labelMap = { auto: "自动", light: "浅色", dark: "暗色" };
    const descMap = { auto: "跟随系统", light: "晨光浅色", dark: "星夜暗色" };
    if (qs("theme-label")) qs("theme-label").textContent = labelMap[state.themePref] || "自动";
    if (qs("theme-desc")) qs("theme-desc").textContent = descMap[state.themePref] || "跟随系统";
    document.querySelectorAll("#theme-segment button").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.setTheme === state.themePref);
    });
    postThemeToRoom();
  }

  function postThemeToRoom() {
    const frame = qs("room-frame");
    if (!frame || !frame.contentWindow) return;
    try {
      frame.contentWindow.postMessage(
        { type: "mochi:theme", theme: state.resolvedTheme, pref: state.themePref },
        window.location.origin
      );
    } catch (_) {}
  }

  function initTheme() {
    let saved = "auto";
    try {
      saved = localStorage.getItem(THEME_KEY) || "auto";
    } catch (_) {}
    applyTheme(saved);
    if (mediaDark && mediaDark.addEventListener) {
      mediaDark.addEventListener("change", () => {
        if (state.themePref === "auto") applyTheme("auto");
      });
    }
    qs("theme-toggle")?.addEventListener("click", () => {
      const order = ["auto", "light", "dark"];
      const next = order[(order.indexOf(state.themePref) + 1) % order.length];
      applyTheme(next);
    });
    document.querySelectorAll("#theme-segment button").forEach(btn => {
      btn.addEventListener("click", () => applyTheme(btn.dataset.setTheme));
    });
  }

  // ── Room iframe lifecycle ────────────────────────────────────────────────

  function loadRoom(forceReload = false) {
    const frame = qs("room-frame");
    if (!frame) return;
    if (!state.roomLoaded || forceReload) {
      const bust = forceReload ? `?t=${Date.now()}` : "";
      frame.src = `${BASE}/room/${bust}`;
      state.roomLoaded = true;
    } else {
      postThemeToRoom();
    }
  }

  window.addEventListener("message", ev => {
    if (ev.origin !== window.location.origin || !ev.data || typeof ev.data !== "object") return;
    if (ev.data.type === "mochi:open_chat") {
      openPage("chat");
      if (typeof ev.data.text === "string" && ev.data.text.trim()) {
        const input = qs("chat-input");
        if (input) {
          input.value = ev.data.text.trim();
          input.dispatchEvent(new Event("input"));
          input.focus();
        }
      }
    } else if (ev.data.type === "mochi:room_ready") {
      postThemeToRoom();
    } else if (ev.data.type === "mochi:toast" && typeof ev.data.message === "string") {
      flash(ev.data.message);
    }
  });

  // ── Navigation ───────────────────────────────────────────────────────────

  const ROOT_TABS = new Set(["chat", "room", "settings"]);

  function openPage(name, pushHash = true) {
    const target = qs(`page-${name}`) ? name : "chat";
    state.page = target;
    document.querySelectorAll(".page").forEach(el => {
      el.classList.toggle("active", el.id === `page-${target}`);
    });
    const navTab = ROOT_TABS.has(target) ? target : "settings";
    document.querySelectorAll("#bottom-nav button").forEach(btn => {
      const active = btn.dataset.page === navTab;
      btn.classList.toggle("active", active);
      if (active) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });

    document.body.classList.toggle("chat-mode", target === "chat");
    document.body.classList.toggle("room-mode", target === "room");
    if (qs("room-refresh-btn")) qs("room-refresh-btn").hidden = target !== "room";

    if (pushHash && ROOT_TABS.has(target)) {
      const desired = `#${target}`;
      if (window.location.hash !== desired) {
        history.replaceState(null, "", desired);
      }
    }

    if (target === "room") {
      loadRoom(false);
    } else if (target === "settings") {
      loadSettingsOverview();
      refreshPushStatus();
    } else if (target === "schedule") {
      loadSettingsOverview().then(renderSchedulePage);
    } else if (target === "skills") {
      loadSettingsOverview().then(renderSkillsPage);
    } else if (target === "core") {
      loadCorePage();
    } else if (target === "models") {
      loadModelsPage();
    } else if (target === "usage") {
      loadUsagePage();
    }

    if (window.MochiChat && typeof window.MochiChat.onPageChange === "function") {
      window.MochiChat.onPageChange(target);
    }
  }

  // ── Lightbox ─────────────────────────────────────────────────────────────

  function openLightbox(src) {
    const box = qs("lightbox");
    const img = qs("lightbox-img");
    if (!box || !img) return;
    img.src = src;
    box.hidden = false;
  }

  function initLightbox() {
    const box = qs("lightbox");
    qs("lightbox-close")?.addEventListener("click", () => {
      box.hidden = true;
    });
    box?.addEventListener("click", e => {
      if (e.target === box) box.hidden = true;
    });
  }

  // ── Auth flow ────────────────────────────────────────────────────────────

  function showLogin(errorText = "") {
    qs("app-shell").hidden = true;
    qs("bottom-nav").hidden = true;
    qs("auth-gate").hidden = false;
    const isPin = state.authMode === "pin";
    qs("auth-pin-wrap").hidden = !isPin;
    qs("auth-pw-wrap").hidden = isPin;
    qs("auth-sub").textContent = isPin ? "请输入 4 位进入码" : "请输入访问密码";
    qs("auth-error").textContent = errorText;
    setTimeout(() => {
      (isPin ? qs("auth-pin-input") : qs("auth-pw-input"))?.focus();
    }, 60);
  }

  function showShell() {
    qs("auth-gate").hidden = true;
    qs("app-shell").hidden = false;
    qs("bottom-nav").hidden = false;
    qs("logout-wrap").hidden = !state.authConfigured;
    qs("admin-extras-group").hidden = !state.adminExtras;

    const hashPage = (window.location.hash || "").replace(/^#/, "");
    openPage(ROOT_TABS.has(hashPage) ? hashPage : "chat", false);

    if (window.MochiChat && typeof window.MochiChat.start === "function") {
      window.MochiChat.start();
    }
    initPushSubsystem();
  }

  async function tryMagicLoginFromHash() {
    const hash = window.location.hash || "";
    const match = hash.match(/^#login=([A-Za-z0-9_-]{20,256})$/);
    if (!match) return false;
    const token = match[1];
    history.replaceState(null, "", window.location.pathname + window.location.search + "#chat");
    try {
      await api("auth/magic-login", { method: "POST", body: { token } });
      return true;
    } catch (err) {
      showLogin(err.message || "免密链接已失效，请重新登录。");
      return false;
    }
  }

  async function bootstrapAuth() {
    await tryMagicLoginFromHash();
    try {
      const status = await api("auth/status");
      state.authMode = status.auth_mode || "none";
      state.authConfigured = !!status.auth_configured;
      state.adminExtras = !!status.admin_extras;
      state.authenticated = !!status.authenticated;
      if (state.authenticated) {
        if (state.authConfigured) {
          api("auth/session", { method: "POST" }).catch(() => {});
        }
        showShell();
      } else {
        showLogin();
      }
    } catch (err) {
      showLogin(err.message || "无法连接服务，请稍后刷新。");
    }
  }

  function initAuthForm() {
    const form = qs("auth-form");
    const pinInput = qs("auth-pin-input");
    const pwInput = qs("auth-pw-input");
    const submitBtn = qs("auth-submit");
    const errEl = qs("auth-error");

    const doSubmit = async () => {
      errEl.textContent = "";
      submitBtn.disabled = true;
      try {
        const body =
          state.authMode === "pin"
            ? { pin: (pinInput.value || "").trim() }
            : { password: pwInput.value || "" };
        await api("auth/login", { method: "POST", body });
        pinInput.value = "";
        pwInput.value = "";
        state.authenticated = true;
        showShell();
      } catch (err) {
        errEl.textContent = err.message || "登录失败";
        if (state.authMode === "pin") {
          pinInput.value = "";
          pinInput.focus();
        }
      } finally {
        submitBtn.disabled = false;
      }
    };

    form?.addEventListener("submit", e => {
      e.preventDefault();
      doSubmit();
    });

    pinInput?.addEventListener("input", () => {
      pinInput.value = pinInput.value.replace(/\D/g, "");
      if (pinInput.value.length === 4 && state.authMode === "pin") {
        doSubmit();
      }
    });

    qs("logout-btn")?.addEventListener("click", async () => {
      try {
        await api("auth/logout", { method: "POST" });
      } catch (_) {}
      state.authenticated = false;
      state.roomLoaded = false;
      if (window.MochiChat && typeof window.MochiChat.stop === "function") {
        window.MochiChat.stop();
      }
      showLogin();
    });
  }

  // ── Web Push subsystem ───────────────────────────────────────────────────

  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(base64);
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function updatePushUI(info = {}) {
    const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
    const pill = qs("push-status-pill");
    const meta = qs("push-meta");
    const toggleBtn = qs("push-toggle-btn");
    const testBtn = qs("push-test-btn");
    const chatPushBtn = qs("chat-push-btn");

    if (!supported) {
      if (pill) pill.textContent = "不支持";
      const isIOS = /iPhone|iPad|iPod/i.test(navigator.userAgent);
      if (meta) {
        meta.textContent = isIOS
          ? "在 Safari 中点击「分享 → 添加到主屏幕」后，从桌面图标打开即可开启 iOS 通知推送。"
          : "当前浏览器环境不支持 Web Push（需要 HTTPS 和 Service Worker）。";
      }
      if (toggleBtn) toggleBtn.disabled = true;
      if (testBtn) testBtn.hidden = true;
      if (chatPushBtn) chatPushBtn.hidden = true;
      return;
    }

    if (chatPushBtn) {
      chatPushBtn.hidden = false;
      chatPushBtn.classList.toggle("on", state.pushSubscribed);
      chatPushBtn.textContent = state.pushSubscribed ? "推送已开" : "开启推送";
    }
    if (pill) {
      pill.textContent = state.pushSubscribed ? "已开启" : "未开启";
      pill.className = "status-pill" + (state.pushSubscribed ? " ok" : "");
    }
    if (meta) {
      const count = info.subscription_count || 0;
      meta.textContent = state.pushSubscribed
        ? `本机已订阅离线推送（共 ${count} 台设备）。锁屏或切出页面也能收到提醒与回复。`
        : "锁屏或切出页面时，主动关心、提醒和回复会推到本机通知栏。";
    }
    if (toggleBtn) {
      toggleBtn.disabled = state.pushBusy;
      toggleBtn.textContent = state.pushSubscribed ? "关闭本机推送" : "开启本机推送";
      toggleBtn.className = state.pushSubscribed ? "btn-ghost" : "btn-primary";
    }
    if (testBtn) testBtn.hidden = !state.pushSubscribed;
  }

  async function refreshPushStatus() {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      updatePushUI();
      return;
    }
    try {
      if (!state.pushReg) {
        state.pushReg = await navigator.serviceWorker.register(`${BASE}/sw.js`, { scope: BASE });
      }
      const sub = await state.pushReg.pushManager.getSubscription();
      state.pushSubscribed = !!sub;
      state.pushEndpoint = sub ? sub.endpoint : "";
      const info = await api("push/status");
      updatePushUI(info);
    } catch (_) {
      updatePushUI();
    }
  }

  async function togglePush() {
    if (state.pushBusy) return;
    state.pushBusy = true;
    updatePushUI();
    try {
      if (!state.pushReg) {
        state.pushReg = await navigator.serviceWorker.register(`${BASE}/sw.js`, { scope: BASE });
      }
      if (state.pushSubscribed) {
        const sub = await state.pushReg.pushManager.getSubscription();
        if (sub) {
          await api("push/unsubscribe", { method: "POST", body: { endpoint: sub.endpoint } }).catch(() => {});
          await sub.unsubscribe().catch(() => {});
        }
        state.pushSubscribed = false;
        state.pushEndpoint = "";
        flash("已关闭本机推送");
      } else {
        const perm = await Notification.requestPermission();
        if (perm !== "granted") {
          flash("浏览器未授予通知权限");
          return;
        }
        const info = await api("push/status");
        const sub = await state.pushReg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(info.vapid_public_key),
        });
        const json = sub.toJSON();
        await api("push/subscribe", {
          method: "POST",
          body: { endpoint: sub.endpoint, keys: json.keys },
        });
        state.pushSubscribed = true;
        state.pushEndpoint = sub.endpoint;
        flash("离线推送已开启 ✨");
      }
    } catch (err) {
      flash(err.message || "推送设置失败");
    } finally {
      state.pushBusy = false;
      await refreshPushStatus();
    }
  }

  function initPushSubsystem() {
    refreshPushStatus();
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.addEventListener("message", ev => {
        if (ev.data && ev.data.type === "open_chat") openPage("chat");
      });
    }
  }

  // ── Settings Pages ───────────────────────────────────────────────────────

  async function loadSettingsOverview() {
    try {
      const data = await api("settings/overview");
      state.settingsData = data;
      renderRoomCard(data.room);
      return data;
    } catch (err) {
      flash(err.message || "读取设置失败");
      return null;
    }
  }

  function renderRoomCard(room) {
    if (!room) return;
    const pill = qs("room-mode-pill");
    if (pill) {
      pill.textContent = room.mode === "custom" ? "Mochi 自定义" : "官方默认";
      pill.className = "status-pill " + (room.mode === "custom" ? "accent" : "ok");
    }
    const toggle = qs("toggle-room-edit");
    if (toggle) toggle.checked = !!room.edit_enabled;
    if (qs("room-rollback-btn")) qs("room-rollback-btn").hidden = !room.has_previous;
    if (qs("room-reset-btn")) qs("room-reset-btn").hidden = room.mode !== "custom";
  }

  function renderSchedulePage() {
    const root = qs("schedule-root");
    const data = state.settingsData;
    if (!root || !data) return;
    root.innerHTML = data.runtime
      .map(item => {
        const min = item.constraints?.minimum ?? "";
        const max = item.constraints?.maximum ?? "";
        const step = item.key === "timezone_offset_hours" ? "0.5" : "1";
        return `
          <div class="field-row">
            <label for="rt-${escapeHtml(item.key)}">
              <strong>${escapeHtml(item.name)}</strong>
              <small>${escapeHtml(item.description)}</small>
            </label>
            <input
              class="field-input"
              id="rt-${escapeHtml(item.key)}"
              data-rt-key="${escapeHtml(item.key)}"
              type="number"
              min="${min}"
              max="${max}"
              step="${step}"
              value="${escapeHtml(item.value)}"
            >
          </div>
        `;
      })
      .join("");
  }

  function renderSkillsPage() {
    const root = qs("skills-root");
    const data = state.settingsData;
    if (!root || !data) return;
    const devRow = `
      <div class="toggle-row">
        <div>
          <strong>个人扩展开发</strong>
          <small>允许 Mochi 编写、运行和激活本地个人扩展</small>
        </div>
        <label class="switch">
          <input type="checkbox" data-skill-toggle="development" ${data.development_enabled ? "checked" : ""}>
          <span class="slider"></span>
        </label>
      </div>
    `;
    const rows = data.skills
      .map(s => {
        const warn = s.config_missing?.length
          ? ` · 缺少配置: ${s.config_missing.join(", ")}`
          : s.load_error
          ? ` · 加载异常`
          : "";
        return `
          <div class="toggle-row">
            <div>
              <strong>${escapeHtml(s.name)}</strong>
              <small>${escapeHtml(s.description || s.source)}${escapeHtml(warn)}</small>
            </div>
            <label class="switch">
              <input type="checkbox" data-skill-toggle="${escapeHtml(s.name)}" ${s.enabled ? "checked" : ""}>
              <span class="slider"></span>
            </label>
          </div>
        `;
      })
      .join("");
    root.innerHTML = devRow + rows;
    root.querySelectorAll("input[data-skill-toggle]").forEach(input => {
      input.addEventListener("change", async () => {
        const name = input.dataset.skillToggle;
        input.disabled = true;
        try {
          state.settingsData = await api(`settings/skills/${encodeURIComponent(name)}`, {
            method: "PUT",
            body: { enabled: input.checked },
          });
          flash(`${name} 已${input.checked ? "开启" : "关闭"}`);
        } catch (err) {
          input.checked = !input.checked;
          flash(err.message || "更新失败");
        } finally {
          input.disabled = false;
        }
      });
    });
  }

  async function loadCorePage() {
    const editor = qs("core-content");
    const saveBtn = qs("core-save");
    const status = qs("core-status");
    const count = qs("core-count");
    const fill = qs("core-token-fill");
    status.textContent = "正在读取 Core……";
    editor.disabled = true;
    saveBtn.disabled = true;
    try {
      const data = await api("settings/core");
      state.coreSha = data.sha256;
      editor.value = data.content;
      editor.disabled = false;
      saveBtn.disabled = false;
      const pct = Math.min(100, Math.round(((data.tokens || 0) / Math.max(1, data.max_tokens || 1400)) * 100));
      count.textContent = `${data.tokens} / ${data.max_tokens} tokens`;
      fill.style.width = `${pct}%`;
      status.textContent = "";
      qs("core-preview").innerHTML = renderMarkdown(data.content);
    } catch (err) {
      status.textContent = err.message || "读取失败";
    }
  }

  async function loadModelsPage() {
    const root = qs("models-root");
    if (!root) return;
    root.textContent = "正在读取模型配置……";
    try {
      const data = await api("settings/models");
      const opts = data.models
        .map(m => {
          const label = m.model && m.model !== m.name ? `${m.name} (${m.model})` : m.name;
          return `<option value="${escapeHtml(m.name)}">${escapeHtml(label)}</option>`;
        })
        .join("");
      root.innerHTML = ["main", "lite"]
        .map(tier => {
          const cur = data.tiers?.[tier] || "";
          return `
            <div class="field-row">
              <label><strong>${tier === "main" ? "Main 主模型" : "Lite 轻量模型"}</strong><small>当前: ${escapeHtml(cur || "未分配")}</small></label>
              <select class="field-select" data-tier-select="${tier}">${opts}</select>
            </div>
          `;
        })
        .join("");
      root.querySelectorAll("select[data-tier-select]").forEach(sel => {
        const tier = sel.dataset.tierSelect;
        const prev = data.tiers?.[tier] || "";
        if (prev) sel.value = prev;
        sel.addEventListener("change", async () => {
          const next = sel.value;
          sel.disabled = true;
          try {
            await api(`settings/models/${tier}`, { method: "PUT", body: { model_name: next } });
            flash(`已将 ${tier === "main" ? "主模型" : "轻量模型"} 切换为 ${next}`);
            loadModelsPage();
          } catch (err) {
            sel.value = prev;
            sel.disabled = false;
            flash(err.message || "切换失败");
          }
        });
      });
    } catch (err) {
      root.textContent = err.message || "读取失败";
    }
  }

  async function loadUsagePage() {
    const root = qs("usage-root");
    if (!root) return;
    root.textContent = "正在读取用量……";
    try {
      const data = await api("settings/usage");
      const renderBlock = (title, period) => {
        const rows = Object.entries(period.by_model || {})
          .map(
            ([m, d]) =>
              `<div class="field-row"><label><strong>${escapeHtml(m)}</strong><small>in ${d.prompt.toLocaleString()} · out ${d.completion.toLocaleString()}</small></label><span>${(d.prompt + d.completion).toLocaleString()}</span></div>`
          )
          .join("") || '<p class="card-meta">暂无记录</p>';
        return `<div class="section-head" style="margin-top:8px"><h2>${title}</h2><span>${(period.total || 0).toLocaleString()} tokens</span></div>${rows}`;
      };
      root.innerHTML = renderBlock("今日", data.today) + renderBlock("本月", data.month);
    } catch (err) {
      root.textContent = err.message || "读取失败";
    }
  }

  function initSettingsBindings() {
    qs("push-toggle-btn")?.addEventListener("click", togglePush);
    qs("chat-push-btn")?.addEventListener("click", togglePush);
    qs("push-test-btn")?.addEventListener("click", async () => {
      try {
        await api("push/test", {
          method: "POST",
          body: { endpoint: state.pushEndpoint || null, delay_seconds: 4 },
        });
        flash("已预约测试推送，4 秒后送达，现在可以锁屏测试~");
      } catch (err) {
        flash(err.message || "测试推送失败");
      }
    });

    qs("toggle-room-edit")?.addEventListener("change", async e => {
      const input = e.target;
      input.disabled = true;
      try {
        state.settingsData = await api("settings/skills/room_edit", {
          method: "PUT",
          body: { enabled: input.checked },
        });
        renderRoomCard(state.settingsData.room);
        flash(input.checked ? "已允许 Mochi 自主装修小屋" : "已暂停 Mochi 修改小屋");
      } catch (err) {
        input.checked = !input.checked;
        flash(err.message || "保存失败");
      } finally {
        input.disabled = false;
      }
    });

    qs("room-rollback-btn")?.addEventListener("click", async () => {
      if (!confirm("确认将小屋回退到上一版吗？")) return;
      try {
        const res = await api("settings/room/rollback", { method: "POST" });
        renderRoomCard(res.room);
        loadRoom(true);
        flash("小屋已回退到上一版");
      } catch (err) {
        flash(err.message || "回退失败");
      }
    });

    qs("room-reset-btn")?.addEventListener("click", async () => {
      if (!confirm("确认恢复为官方默认小屋吗？（当前版本会保留到上一版，仍可回退）")) return;
      try {
        const res = await api("settings/room/reset", { method: "POST" });
        renderRoomCard(res.room);
        loadRoom(true);
        flash("已恢复为官方默认小屋");
      } catch (err) {
        flash(err.message || "恢复失败");
      }
    });

    qs("schedule-save")?.addEventListener("click", async () => {
      const payload = {};
      document.querySelectorAll("#schedule-root input[data-rt-key]").forEach(el => {
        const k = el.dataset.rtKey;
        const v = Number(el.value);
        if (!Number.isNaN(v)) payload[k] = k === "timezone_offset_hours" ? v : Math.trunc(v);
      });
      try {
        state.settingsData = await api("settings/runtime", { method: "PUT", body: payload });
        renderSchedulePage();
        flash("作息设置已保存 ✨");
      } catch (err) {
        flash(err.message || "保存失败");
      }
    });

    qs("skills-reload")?.addEventListener("click", () => loadSettingsOverview().then(renderSkillsPage));
    qs("core-reload")?.addEventListener("click", loadCorePage);
    qs("models-reload")?.addEventListener("click", loadModelsPage);
    qs("usage-reload")?.addEventListener("click", loadUsagePage);

    document.querySelectorAll("button[data-core-mode]").forEach(btn => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.coreMode;
        state.coreMode = mode;
        document.querySelectorAll("button[data-core-mode]").forEach(b => b.classList.toggle("active", b === btn));
        qs("core-content").hidden = mode !== "edit";
        qs("core-preview").hidden = mode !== "preview";
        if (mode === "preview") {
          qs("core-preview").innerHTML = renderMarkdown(qs("core-content").value);
        }
      });
    });

    qs("core-save")?.addEventListener("click", async () => {
      const btn = qs("core-save");
      const status = qs("core-status");
      btn.disabled = true;
      status.textContent = "正在保存……";
      try {
        const data = await api("settings/core", {
          method: "PUT",
          body: { content: qs("core-content").value, sha256: state.coreSha },
        });
        state.coreSha = data.sha256;
        qs("core-content").value = data.content;
        qs("core-count").textContent = `${data.tokens} / ${data.max_tokens} tokens`;
        status.textContent = "已保存";
        flash("Core 已保存 ✨");
      } catch (err) {
        status.textContent = err.message || "保存失败";
      } finally {
        btn.disabled = false;
      }
    });
  }

  // ── Init ─────────────────────────────────────────────────────────────────

  function init() {
    initTheme();
    initLightbox();
    initAuthForm();
    initSettingsBindings();

    document.querySelectorAll("#bottom-nav button").forEach(btn => {
      btn.addEventListener("click", () => openPage(btn.dataset.page));
    });
    document.querySelectorAll("[data-open-page]").forEach(btn => {
      btn.addEventListener("click", () => openPage(btn.dataset.openPage));
    });
    qs("room-refresh-btn")?.addEventListener("click", () => {
      loadRoom(true);
      flash("已刷新小屋");
    });
    qs("room-frame")?.addEventListener("load", () => {
      postThemeToRoom();
    });
    window.addEventListener("hashchange", () => {
      if (!state.authenticated) return;
      const hashPage = (window.location.hash || "").replace(/^#/, "");
      if (ROOT_TABS.has(hashPage) && hashPage !== state.page) {
        openPage(hashPage, false);
      }
    });

    bootstrapAuth();
  }

  window.MochiWeb = {
    basePath: BASE,
    appName: BOOT.appName || "Mochi",
    api,
    escapeHtml,
    renderMarkdown,
    flash,
    openPage,
    openLightbox,
    reloadRoom: () => loadRoom(true),
    showLogin,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
