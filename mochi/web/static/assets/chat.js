/* MochiBot Companion PWA — Real-Time WebSocket Chat Client */
(function () {
  "use strict";

  const PAGE_SIZE = 40;
  const PING_INTERVAL_MS = 18000;
  const IMG_COMPRESS_BYTES = 350 * 1024;
  const IMG_MAX_DIM = 1600;

  const clientId = (() => {
    const k = "mochi_web_client_id";
    try {
      let v = sessionStorage.getItem(k);
      if (!v) {
        v = "web-" + Math.random().toString(36).slice(2, 10);
        sessionStorage.setItem(k, v);
      }
      return v;
    } catch (_) {
      return "web-" + Math.random().toString(36).slice(2, 10);
    }
  })();

  const state = {
    started: false,
    activePage: "chat",
    ws: null,
    wsState: "offline",
    reconnectTimer: null,
    reconnectAttempt: 0,
    pingTimer: null,
    loading: false,
    hasMore: false,
    oldestId: null,
    latestId: null,
    items: [],
    itemKeys: new Set(),
    liveStatus: "",
    pendingMedia: null, // { kind: 'image'|'file', media_id, previewUrl, filename }
    uploading: false,
    sending: false,
    baseViewportHeight: Math.max(window.innerHeight || 0, (window.visualViewport && window.visualViewport.height) || 0),
  };

  const qs = id => document.getElementById(id);
  const app = () => window.MochiWeb;

  function ensureSlots() {
    const tl = qs("chat-timeline");
    if (!tl) return null;
    if (!qs("chat-messages-list")) {
      tl.innerHTML =
        '<div class="chat-load-more-slot" id="chat-load-more-slot"></div>' +
        '<div class="chat-messages-list" id="chat-messages-list"></div>' +
        '<div class="chat-live-slot" id="chat-live-slot"></div>';
    }
    return {
      timeline: tl,
      loadMore: qs("chat-load-more-slot"),
      list: qs("chat-messages-list"),
      live: qs("chat-live-slot"),
    };
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const now = new Date();
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    if (d.toDateString() === now.toDateString()) return `${hh}:${mm}`;
    return `${d.getMonth() + 1}/${d.getDate()} ${hh}:${mm}`;
  }

  function isNearBottom() {
    const tl = qs("chat-timeline");
    if (!tl) return true;
    return tl.scrollHeight - tl.scrollTop - tl.clientHeight < 96;
  }

  function scrollToBottom(smooth = false) {
    const tl = qs("chat-timeline");
    if (!tl) return;
    tl.scrollTo({ top: tl.scrollHeight, behavior: smooth ? "smooth" : "auto" });
    if (qs("chat-scroll-btn")) qs("chat-scroll-btn").hidden = true;
  }

  function setConnState(wsState, label) {
    state.wsState = wsState;
    const btn = qs("chat-conn");
    const lbl = qs("chat-conn-label");
    if (btn) btn.dataset.state = wsState;
    if (lbl) lbl.textContent = label;
  }

  function renderBubbleNode(item) {
    const row = document.createElement("div");
    row.className = `chat-row ${item.role}`;
    row.dataset.key = item.key;

    const bubbles =
      item.role === "assistant" && Array.isArray(item.bubbles) && item.bubbles.length
        ? item.bubbles
        : item.content
        ? [item.content]
        : [];

    for (const part of bubbles) {
      const bubble = document.createElement("div");
      bubble.className = "chat-bubble";
      if (item.role === "assistant") {
        bubble.innerHTML = app().renderMarkdown(part);
      } else {
        bubble.innerHTML = app().escapeHtml(part).replace(/\n/g, "<br>");
      }
      row.appendChild(bubble);
    }

    if (Array.isArray(item.media) && item.media.length) {
      const grid = document.createElement("div");
      grid.className = "chat-media-grid";
      for (const m of item.media) {
        if (m.kind === "image") {
          const img = document.createElement("img");
          img.className = "chat-media-img";
          img.src = m.url;
          img.alt = m.filename || "图片";
          img.loading = "lazy";
          img.addEventListener("click", () => app().openLightbox(m.url));
          grid.appendChild(img);
        } else {
          const chip = document.createElement("span");
          chip.className = "chat-file-chip";
          chip.textContent = `📎 ${m.filename || "文件"}`;
          grid.appendChild(chip);
        }
      }
      row.appendChild(grid);
    }

    const t = formatTime(item.created_at);
    if (t) {
      const meta = document.createElement("div");
      meta.className = "chat-time";
      meta.textContent = t;
      row.appendChild(meta);
    }
    return row;
  }

  function renderLoadMore() {
    const slots = ensureSlots();
    if (!slots) return;
    slots.loadMore.innerHTML = "";
    if (!state.hasMore) return;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chat-mini-btn";
    btn.textContent = state.loading ? "读取中…" : "加载更早消息";
    btn.disabled = state.loading;
    btn.addEventListener("click", loadOlderMessages);
    slots.loadMore.appendChild(btn);
  }

  function renderLiveStatus() {
    const slots = ensureSlots();
    if (!slots) return;
    slots.live.innerHTML = "";
    if (!state.liveStatus) return;
    const pill = document.createElement("div");
    pill.className = "chat-status-pill";
    pill.innerHTML = `<span class="chat-status-dots"></span><span>${app().escapeHtml(state.liveStatus)}</span>`;
    slots.live.appendChild(pill);
    if (isNearBottom()) scrollToBottom();
  }

  function renderAllMessages(keepScrollBottom = true) {
    const slots = ensureSlots();
    if (!slots) return;
    slots.list.innerHTML = "";
    if (!state.items.length) {
      slots.list.innerHTML = `<div class="chat-empty">和 ${app().escapeHtml(app().appName)} 开始聊天吧 ✨</div>`;
    } else {
      const frag = document.createDocumentFragment();
      for (const item of state.items) {
        frag.appendChild(renderBubbleNode(item));
      }
      slots.list.appendChild(frag);
    }
    renderLoadMore();
    renderLiveStatus();
    if (keepScrollBottom) scrollToBottom();
  }

  function appendItem(item) {
    if (state.itemKeys.has(item.key)) return false;
    state.itemKeys.add(item.key);
    state.items.push(item);
    const slots = ensureSlots();
    if (!slots) return true;
    const empty = slots.list.querySelector(".chat-empty");
    if (empty) empty.remove();
    const stick = isNearBottom();
    slots.list.appendChild(renderBubbleNode(item));
    if (stick || item.role === "user") {
      scrollToBottom();
    } else if (qs("chat-scroll-btn")) {
      qs("chat-scroll-btn").hidden = false;
    }
    return true;
  }

  function canonicalKey(msg) {
    return `id:${msg.id}`;
  }

  async function loadInitialMessages() {
    if (state.loading) return;
    state.loading = true;
    try {
      const data = await app().api(`chat/messages?limit=${PAGE_SIZE}`);
      state.items = [];
      state.itemKeys.clear();
      for (const m of data.messages || []) {
        const item = { ...m, key: canonicalKey(m) };
        state.itemKeys.add(item.key);
        state.items.push(item);
      }
      state.hasMore = !!data.has_more;
      state.oldestId = state.items.length ? state.items[0].id : null;
      state.latestId = data.latest_id || (state.items.length ? state.items[state.items.length - 1].id : null);
      renderAllMessages(true);
    } catch (err) {
      if (err.status !== 401) app().flash(err.message || "读取消息失败");
    } finally {
      state.loading = false;
      renderLoadMore();
    }
  }

  async function loadOlderMessages() {
    if (state.loading || !state.hasMore || !state.oldestId) return;
    state.loading = true;
    renderLoadMore();
    const tl = qs("chat-timeline");
    const prevHeight = tl ? tl.scrollHeight : 0;
    try {
      const data = await app().api(`chat/messages?limit=${PAGE_SIZE}&before_id=${state.oldestId}`);
      const older = (data.messages || []).map(m => ({ ...m, key: canonicalKey(m) }));
      const fresh = older.filter(item => !state.itemKeys.has(item.key));
      for (const item of fresh) state.itemKeys.add(item.key);
      state.items = [...fresh, ...state.items];
      state.hasMore = !!data.has_more;
      if (fresh.length) state.oldestId = fresh[0].id;
      renderAllMessages(false);
      if (tl) tl.scrollTop = tl.scrollHeight - prevHeight;
    } catch (err) {
      app().flash(err.message || "加载更早消息失败");
    } finally {
      state.loading = false;
      renderLoadMore();
    }
  }

  async function catchUpMessages() {
    if (!state.latestId) {
      await loadInitialMessages();
      return;
    }
    try {
      const data = await app().api(`chat/messages?limit=80&after_id=${state.latestId}`);
      const msgs = data.messages || [];
      if (msgs.length) {
        // Reconcile optimistic/live items with canonical rows cleanly.
        const keep = state.items.filter(it => !it.ephemeral);
        state.items = keep;
        state.itemKeys = new Set(keep.map(it => it.key));
        for (const m of msgs) {
          const item = { ...m, key: canonicalKey(m) };
          if (!state.itemKeys.has(item.key)) {
            state.itemKeys.add(item.key);
            state.items.push(item);
          }
        }
        state.latestId = data.latest_id || msgs[msgs.length - 1].id;
        renderAllMessages(isNearBottom());
      }
    } catch (_) {}
  }

  // ── WebSocket ────────────────────────────────────────────────────────────

  function sendVisibility() {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return;
    const visible = document.visibilityState === "visible" && state.activePage === "chat";
    try {
      state.ws.send(JSON.stringify({ type: "visibility", visible }));
    } catch (_) {}
  }

  function scheduleReconnect() {
    if (!state.started) return;
    clearTimeout(state.reconnectTimer);
    const delay = Math.min(15000, 1000 * Math.pow(1.6, state.reconnectAttempt++));
    state.reconnectTimer = setTimeout(connectWs, delay);
  }

  function handleWsEvent(ev) {
    if (!ev || typeof ev !== "object") return;
    if (ev.type === "hello") {
      setConnState("online", "已连接");
      state.reconnectAttempt = 0;
      sendVisibility();
      return;
    }
    if (ev.type === "pong") return;

    if (ev.type === "status") {
      state.liveStatus = ev.state === "idle" ? "" : ev.label || "思考中…";
      renderLiveStatus();
      return;
    }
    if (ev.type === "user_message") {
      if (ev.client_id === clientId && state.itemKeys.has(`c:${ev.client_msg_id}`)) return;
      appendItem({
        key: `c:${ev.client_msg_id}`,
        ephemeral: true,
        role: "user",
        content: ev.content || "",
        media: ev.media || [],
        created_at: ev.created_at,
      });
      return;
    }
    if (ev.type === "assistant_message" || ev.type === "proactive_message") {
      state.liveStatus = "";
      renderLiveStatus();
      appendItem({
        key: `live:${ev.turn_id || ev.created_at}:${Math.random().toString(36).slice(2, 6)}`,
        ephemeral: true,
        role: "assistant",
        content: ev.content || "",
        bubbles: ev.bubbles || [],
        media: [],
        created_at: ev.created_at,
      });
      setTimeout(catchUpMessages, 400);
      return;
    }
    if (ev.type === "image" && ev.media) {
      appendItem({
        key: `img:${ev.media.media_id}`,
        ephemeral: true,
        role: ev.role || "assistant",
        content: "",
        media: [ev.media],
        created_at: ev.created_at,
      });
      setTimeout(catchUpMessages, 600);
      return;
    }
    if (ev.type === "system_message") {
      state.liveStatus = "";
      renderLiveStatus();
      appendItem({
        key: `sys:${Date.now()}:${Math.random()}`,
        ephemeral: false,
        role: "system",
        content: ev.content || "",
        created_at: ev.created_at,
      });
      return;
    }
    if (ev.type === "room_updated") {
      app().reloadRoom();
      app().flash(`${app().appName} 更新了小屋 ✨`);
      return;
    }
    if (ev.type === "error" && ev.detail) {
      state.liveStatus = "";
      renderLiveStatus();
      app().flash(ev.detail, 4000);
    }
  }

  function connectWs() {
    if (!state.started) return;
    if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    setConnState("connecting", "连接中…");
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}${app().basePath}/api/chat/ws?client_id=${encodeURIComponent(clientId)}`;
    const ws = new WebSocket(url);
    state.ws = ws;

    ws.addEventListener("open", () => {
      clearInterval(state.pingTimer);
      state.pingTimer = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, PING_INTERVAL_MS);
    });
    ws.addEventListener("message", msg => {
      try {
        handleWsEvent(JSON.parse(msg.data));
      } catch (_) {}
    });
    ws.addEventListener("close", ev => {
      clearInterval(state.pingTimer);
      if (state.ws === ws) state.ws = null;
      if (ev.code === 4401) {
        setConnState("offline", "需重新登录");
        app().showLogin();
        return;
      }
      setConnState("offline", "已断开");
      scheduleReconnect();
    });
    ws.addEventListener("error", () => {
      setConnState("offline", "连接异常");
    });
  }

  // ── Composer & Uploads ───────────────────────────────────────────────────

  function updateSendButton() {
    const input = qs("chat-input");
    const btn = qs("chat-send-btn");
    if (!btn || !input) return;
    const hasContent = Boolean((input.value || "").trim() || state.pendingMedia);
    btn.disabled = !hasContent || state.sending || state.uploading;
  }

  function renderPendingAttachment() {
    const wrap = qs("chat-pending-attachments");
    if (!wrap) return;
    wrap.innerHTML = "";
    const p = state.pendingMedia;
    if (!p) {
      updateSendButton();
      return;
    }
    const chip = document.createElement("div");
    chip.className = "pending-chip";
    if (p.kind === "image" && p.previewUrl) {
      const img = document.createElement("img");
      img.src = p.previewUrl;
      img.alt = "待发图片";
      chip.appendChild(img);
    }
    const label = document.createElement("span");
    label.textContent = p.kind === "image" ? "待发图片" : `📎 ${p.filename}`;
    chip.appendChild(label);

    const rm = document.createElement("button");
    rm.type = "button";
    rm.className = "pending-remove";
    rm.textContent = "×";
    rm.addEventListener("click", () => {
      state.pendingMedia = null;
      renderPendingAttachment();
    });
    chip.appendChild(rm);
    wrap.appendChild(chip);
    updateSendButton();
  }

  async function compressImageIfNeeded(file) {
    if (!file || file.size <= IMG_COMPRESS_BYTES || file.type === "image/gif") return file;
    return new Promise(resolve => {
      const img = new Image();
      const url = URL.createObjectURL(file);
      img.onload = () => {
        URL.revokeObjectURL(url);
        let { width, height } = img;
        if (Math.max(width, height) > IMG_MAX_DIM) {
          const ratio = IMG_MAX_DIM / Math.max(width, height);
          width = Math.round(width * ratio);
          height = Math.round(height * ratio);
        }
        const canvas = document.createElement("canvas");
        canvas.width = width;
        canvas.height = height;
        canvas.getContext("2d").drawImage(img, 0, 0, width, height);
        canvas.toBlob(
          blob => {
            resolve(blob && blob.size < file.size ? new File([blob], "photo.jpg", { type: "image/jpeg" }) : file);
          },
          "image/jpeg",
          0.84
        );
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        resolve(file);
      };
      img.src = url;
    });
  }

  async function handleImageSelected(file) {
    if (!file || state.uploading) return;
    state.uploading = true;
    updateSendButton();
    try {
      const ready = await compressImageIfNeeded(file);
      const fd = new FormData();
      fd.append("file", ready, ready.name || "photo.jpg");
      const res = await app().api("chat/uploads/image", { method: "POST", body: fd });
      state.pendingMedia = {
        kind: "image",
        media_id: res.media_id,
        previewUrl: res.url,
        filename: res.filename || "image",
      };
      renderPendingAttachment();
    } catch (err) {
      app().flash(err.message || "图片上传失败");
    } finally {
      state.uploading = false;
      updateSendButton();
    }
  }

  async function handleFileSelected(file) {
    if (!file || state.uploading) return;
    state.uploading = true;
    updateSendButton();
    try {
      const fd = new FormData();
      fd.append("file", file, file.name);
      const res = await app().api("chat/uploads/file", { method: "POST", body: fd });
      state.pendingMedia = {
        kind: "file",
        media_id: res.media_id,
        filename: res.filename || file.name,
        url: res.url,
      };
      renderPendingAttachment();
    } catch (err) {
      app().flash(err.message || "文件上传失败");
    } finally {
      state.uploading = false;
      updateSendButton();
    }
  }

  async function sendMessage() {
    const input = qs("chat-input");
    if (!input || state.sending || state.uploading) return;
    const text = (input.value || "").trim();
    const pending = state.pendingMedia;
    if (!text && !pending) return;

    const clientMsgId = `m-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    state.sending = true;
    input.value = "";
    input.style.height = "auto";
    state.pendingMedia = null;
    renderPendingAttachment();

    const optimisticMedia = pending
      ? [
          {
            media_id: pending.media_id,
            kind: pending.kind,
            filename: pending.filename,
            url: pending.previewUrl || pending.url,
          },
        ]
      : [];
    appendItem({
      key: `c:${clientMsgId}`,
      ephemeral: true,
      role: "user",
      content: text || (pending?.kind === "image" ? "[图片]" : `[文件] ${pending?.filename || ""}`),
      media: optimisticMedia,
      created_at: new Date().toISOString(),
    });

    try {
      await app().api("chat/messages", {
        method: "POST",
        body: {
          text,
          media_id: pending?.kind === "image" ? pending.media_id : null,
          file_id: pending?.kind === "file" ? pending.media_id : null,
          client_msg_id: clientMsgId,
          client_id: clientId,
        },
      });
    } catch (err) {
      app().flash(err.message || "发送失败");
    } finally {
      state.sending = false;
      updateSendButton();
    }
  }

  // ── Viewport keyboard awareness (iOS Safari PWA) ─────────────────────────

  function syncViewport() {
    if (!window.visualViewport) return;
    const vv = window.visualViewport;
    document.documentElement.style.setProperty("--vvh", `${Math.round(vv.height)}px`);
    document.documentElement.style.setProperty("--vv-top", `${Math.round(vv.offsetTop)}px`);
    const keyboardOpen = state.baseViewportHeight - vv.height > 130;
    document.body.classList.toggle("keyboard-open", keyboardOpen);
    if (keyboardOpen) scrollToBottom();
  }

  // ── Bindings ─────────────────────────────────────────────────────────────

  let bound = false;
  function bindOnce() {
    if (bound) return;
    bound = true;

    const input = qs("chat-input");
    input?.addEventListener("input", () => {
      input.style.height = "auto";
      input.style.height = Math.min(124, input.scrollHeight) + "px";
      updateSendButton();
    });
    input?.addEventListener("keydown", e => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendMessage();
      }
    });
    qs("chat-send-btn")?.addEventListener("click", sendMessage);

    qs("chat-photo-btn")?.addEventListener("click", () => qs("chat-photo-input")?.click());
    qs("chat-photo-input")?.addEventListener("change", e => {
      const f = e.target.files?.[0];
      e.target.value = "";
      if (f) handleImageSelected(f);
    });

    qs("chat-file-btn")?.addEventListener("click", () => qs("chat-file-input")?.click());
    qs("chat-file-input")?.addEventListener("change", e => {
      const f = e.target.files?.[0];
      e.target.value = "";
      if (f) handleFileSelected(f);
    });

    qs("chat-conn")?.addEventListener("click", () => {
      state.reconnectAttempt = 0;
      connectWs();
      catchUpMessages();
    });
    qs("chat-reload")?.addEventListener("click", () => {
      catchUpMessages();
      app().flash("已同步消息");
    });
    qs("chat-scroll-btn")?.addEventListener("click", () => scrollToBottom(true));
    qs("chat-timeline")?.addEventListener("scroll", () => {
      if (qs("chat-scroll-btn")) qs("chat-scroll-btn").hidden = isNearBottom();
    });

    document.addEventListener("visibilitychange", () => {
      sendVisibility();
      if (document.visibilityState === "visible" && state.started) {
        connectWs();
        catchUpMessages();
      }
    });
    if (window.visualViewport) {
      window.visualViewport.addEventListener("resize", syncViewport);
      window.visualViewport.addEventListener("scroll", syncViewport);
    }
  }

  window.MochiChat = {
    start() {
      bindOnce();
      state.started = true;
      loadInitialMessages();
      connectWs();
    },
    stop() {
      state.started = false;
      clearTimeout(state.reconnectTimer);
      clearInterval(state.pingTimer);
      if (state.ws) {
        try {
          state.ws.close();
        } catch (_) {}
        state.ws = null;
      }
    },
    onPageChange(page) {
      state.activePage = page;
      sendVisibility();
      if (page === "chat" && state.started) {
        catchUpMessages();
      }
    },
  };
})();
