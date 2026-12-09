const state = {
  token: localStorage.getItem("cierra_token") || "",
  user: null,
  authMode: "login",
  activeTab: "chat",
  speaker: null,
  speakerOnline: false,
  devices: [],
  messages: [],
  timers: [],
  musicStatus: null,
  lastSearchResults: [],
  hasGroqKey: false,
  pollTimer: null,
};

const $ = (id) => document.getElementById(id);

function showToast(msg, isError = false) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.toggle("error", isError);
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), isError ? 5500 : 3200);
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) headers["Authorization"] = `Bearer ${state.token}`;
  if (options.body && !(options.body instanceof FormData) && !(options.body instanceof Blob)) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(path, { ...options, headers });
  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = null;
  }
  if (!resp.ok) {
    if (resp.status === 401 && state.token) {
      logoutLocal();
    }
    throw new Error((data && data.detail) || `Eroare server (${resp.status})`);
  }
  return data;
}

function slugPreview(name) {
  return name
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_|_$/g, "")
    .slice(0, 15) || "dev";
}

function logoutLocal() {
  state.token = "";
  state.user = null;
  localStorage.removeItem("cierra_token");
  if (state.pollTimer) clearInterval(state.pollTimer);
  $("app-view").classList.add("hidden");
  $("auth-view").classList.remove("hidden");
}

// --- AUTH ---
function setAuthMode(mode) {
  state.authMode = mode;
  $("auth-tab-login").classList.toggle("active", mode === "login");
  $("auth-tab-register").classList.toggle("active", mode === "register");
  $("auth-submit").textContent = mode === "login" ? "Intră în cont" : "Creează cont";
}

$("auth-tab-login").addEventListener("click", () => setAuthMode("login"));
$("auth-tab-register").addEventListener("click", () => setAuthMode("register"));

$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errBox = $("auth-error");
  if (errBox) { errBox.textContent = ""; errBox.classList.add("hidden"); }
  const username = $("auth-username").value.trim();
  const password = $("auth-password").value;
  const endpoint = state.authMode === "login" ? "/api/auth/login" : "/api/auth/register";
  try {
    const res = await api(endpoint, { method: "POST", body: JSON.stringify({ username, password }) });
    state.token = res.token;
    state.user = { id: res.id, username: res.username };
    localStorage.setItem("cierra_token", state.token);
    await enterApp();
  } catch (err) {
    if (errBox) {
      errBox.textContent = `⚠️ ${err.message}`;
      errBox.classList.remove("hidden");
    }
    showToast(err.message, true);
    checkAuthStorageHealth();
  }
});

async function checkAuthStorageHealth() {
  const el = $("auth-storage-badge");
  if (!el) return;
  try {
    const h = await api("/api/health");
    const st = h && h.storage;
    el.classList.remove("ok", "err");
    if (!st) return;
    if (st.backend === "appwrite") {
      if (st.ready) {
        el.classList.add("ok");
        el.textContent = `✓ Appwrite conectat (${st.database_id})`;
      } else {
        el.classList.add("err");
        el.textContent = `⚠️ Appwrite neconectat (${st.endpoint}): ${st.error || "verifică variabilele Environment"}`;
      }
    } else {
      el.textContent = "Stocare locală SQLite (variabilele APPWRITE_* nu sunt detectate)";
    }
  } catch {}
}

$("logout-btn").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch {}
  logoutLocal();
});

// --- NAVIGATION ---
const TAB_TITLES = {
  chat: "Cierra AI",
  music: "YouTube Music",
  devices: "Dispozitive",
  speaker: "Boxă & Setări",
};

function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $(`tab-${tab}`).classList.add("active");
  $("topbar-title").textContent = TAB_TITLES[tab] || "Cierra";
  $("topbar-action").classList.toggle("hidden", tab !== "chat");
}

document.querySelectorAll(".nav-item").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

$("topbar-action").addEventListener("click", async () => {
  if (state.activeTab !== "chat") return;
  try {
    await api("/api/chat/history", { method: "DELETE" });
    state.messages = [];
    renderChat();
    showToast("Istoric chat șters.");
  } catch (err) {
    showToast(err.message, true);
  }
});

// --- RENDERING ---
function renderSpeaker() {
  const sp = state.speaker;
  const isOnline = Boolean(sp && (sp.cloud_connected || state.speakerOnline));
  const dot = $("speaker-status-dot");
  dot.classList.toggle("online", isOnline);

  if (!sp) {
    $("topbar-sub").textContent = "Nicio boxă conectată — configurează din Boxă";
    $("linked-speaker-card").classList.add("hidden");
    $("nav-ota-dot")?.classList.add("hidden");
    return;
  }

  const modeLabel = sp.cloud_connected ? "Cloud WS" : (sp.ip || "fără IP");
  $("topbar-sub").textContent = `${sp.name} • ${modeLabel}`;
  $("linked-speaker-card").classList.remove("hidden");
  $("sp-name").textContent = sp.name;
  $("sp-uuid").textContent = sp.uuid;
  $("sp-ip").textContent = sp.cloud_connected ? `Cloud (${sp.ip || "WSS"})` : (sp.ip || "necunoscut");
  const volSlider = $("sp-vol-slider");
  if (document.activeElement !== volSlider) {
    volSlider.value = sp.volume;
    $("sp-vol-label").textContent = `${sp.volume}%`;
  }
  const badge = $("sp-badge");
  badge.textContent = sp.cloud_connected ? "Online Cloud" : (state.speakerOnline ? "Online LAN" : "Offline");
  badge.classList.toggle("online", isOnline);

  // Versiuni firmware S3 & Hub C6
  const fwS3 = $("sp-fw-s3");
  const fwC6 = $("sp-fw-c6");
  if (fwS3) fwS3.textContent = sp.fw_version ? `v${sp.fw_version}` : "—";
  if (fwC6) fwC6.textContent = sp.c6_fw_version ? `v${sp.c6_fw_version}` : (sp.c6_online ? "Online" : "—");

  // Bannere update OTA disponibile (numai cu acordul utilizatorului!)
  const otaBox = $("ota-update-box");
  const otaDot = $("nav-ota-dot");
  const fu = sp.firmware_update || {};
  let hasUpdate = false;
  if (otaBox) {
    otaBox.innerHTML = "";
    const entries = [
      { key: "s3", title: "Boxa XIAO ESP32-S3", info: fu.s3 },
      { key: "c6", title: "Hub IoT XIAO ESP32-C6", info: fu.c6 },
    ];
    for (const item of entries) {
      if (item.info && item.info.update_available && item.info.has_binary) {
        hasUpdate = true;
        const card = document.createElement("div");
        card.className = "ota-banner";
        const tEl = document.createElement("div");
        tEl.className = "ota-banner-title";
        tEl.textContent = `⬆️ Update disponibil ${item.title}: v${item.info.latest}${item.info.installed ? ` (curent v${item.info.installed})` : ""}`;
        card.appendChild(tEl);
        if (item.info.notes) {
          const nEl = document.createElement("div");
          nEl.className = "ota-banner-notes";
          nEl.textContent = item.info.notes;
          card.appendChild(nEl);
        }
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn primary compact";
        btn.textContent = `Actualizează ${item.key.toUpperCase()} la v${item.info.latest}`;
        btn.disabled = !sp.cloud_connected;
        btn.addEventListener("click", () => triggerSpeakerOta(item.key, item.title, item.info.latest));
        card.appendChild(btn);
        otaBox.appendChild(card);
      }
    }
    otaBox.classList.toggle("hidden", !hasUpdate);
  }
  if (otaDot) otaDot.classList.toggle("hidden", !hasUpdate);

  // Bară progres live OTA
  const progBox = $("ota-progress-box");
  const st = sp.ota_status;
  if (progBox) {
    const showProg = Boolean(st && st.status && ["starting", "wifi_connecting", "downloading", "rebooting", "error"].includes(st.status));
    progBox.classList.toggle("hidden", !showProg);
    if (showProg) {
      const label = st.msg || `OTA ${(st.target || "s3").toUpperCase()}: ${st.status}`;
      $("ota-progress-label").textContent = st.status === "error" ? `⚠️ ${label}` : label;
      $("ota-progress-pct").textContent = `${st.pct || 0}%`;
      $("ota-bar-fill").style.width = `${st.pct || 0}%`;
    }
  }
}

function renderTimers() {
  const bar = $("timers-bar");
  if (!bar) return;
  const list = state.timers || [];
  if (!list.length) {
    bar.classList.add("hidden");
    bar.innerHTML = "";
    return;
  }
  bar.classList.remove("hidden");
  bar.innerHTML = "";
  for (const t of list) {
    const mins = Math.floor((t.remaining_sec || 0) / 60);
    const secs = (t.remaining_sec || 0) % 60;
    const remTxt = mins > 0 ? `${mins}m ${String(secs).padStart(2, "0")}s` : `${secs}s`;
    const pill = document.createElement("span");
    pill.className = "timer-pill";
    const txt = document.createElement("span");
    txt.textContent = `⏱ ${t.label} • ${remTxt}`;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.title = "Anulează timer";
    btn.textContent = "✕";
    btn.addEventListener("click", async () => {
      try {
        const res = await api(`/api/timers/${encodeURIComponent(t.id)}`, { method: "DELETE" });
        state.timers = res.timers || [];
        renderTimers();
        showToast(`Timer anulat: ${t.label}`);
      } catch (err) {
        showToast(err.message, true);
      }
    });
    pill.appendChild(txt);
    pill.appendChild(btn);
    bar.appendChild(pill);
  }
}

function renderDevices() {
  const grid = $("devices-grid");
  if (!state.devices.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1">Nu ai încă dispozitive anexe asociate.<br/>Alimentează lampa XIAO ESP32-C6 și apasă <strong>Scanează</strong> pentru asociere rapidă cu 1 tap.</div>`;
    return;
  }
  grid.innerHTML = "";
  for (const dev of state.devices) {
    const tile = document.createElement("div");
    tile.className = `device-tile ${dev.state ? "on" : ""}`;
    tile.innerHTML = `
      <div class="tile-top">
        <span class="tile-state">${dev.state ? "APRINS" : "STINS"}</span>
        <button class="icon-btn" style="width:28px;height:28px;font-size:0.75rem" data-del="${dev.id}" title="Șterge">✕</button>
      </div>
      <div>
        <div class="tile-name"></div>
        <div class="tile-slug">ESP-NOW: ${dev.slug}${dev.mac_address ? ` • ${dev.mac_address.slice(-5)}` : ""}</div>
      </div>
      <div class="tile-actions">
        <button class="btn ${dev.state ? "ghost" : "primary"} compact" data-toggle="${dev.id}">
          ${dev.state ? "Stinge" : "Aprinde"}
        </button>
      </div>
    `;
    tile.querySelector(".tile-name").textContent = dev.name;
    tile.querySelector(`[data-toggle="${dev.id}"]`).addEventListener("click", () => toggleDevice(dev.id));
    tile.querySelector(`[data-del="${dev.id}"]`).addEventListener("click", () => removeDevice(dev.id, dev.name));
    grid.appendChild(tile);
  }
}

function renderChat() {
  const list = $("chat-list");
  if (!state.messages.length) {
    list.innerHTML = `<div class="empty-state">Salut! Sunt <strong>Cierra</strong>.<br/>Îmi poți cere să pun muzică, să reglez volumul, să aprind sau sting lampa, ori mă poți întreba despre vreme, oră și orice subiect general.</div>`;
    return;
  }
  list.innerHTML = "";
  for (const msg of state.messages) {
    const div = document.createElement("div");
    div.className = `msg ${msg.isError ? "error-bubble" : msg.role}`;
    const textEl = document.createElement("div");
    textEl.textContent = msg.content;
    div.appendChild(textEl);

    if (msg.actions && msg.actions.length) {
      const actWrap = document.createElement("div");
      actWrap.className = "msg-actions";
      for (const a of msg.actions) {
        const pill = document.createElement("span");
        pill.className = `action-pill ${a.ok ? "" : "fail"}`;
        pill.textContent = `⚡ ${a.label}`;
        actWrap.appendChild(pill);
      }
      div.appendChild(actWrap);
    }

    if (msg.role === "assistant" && msg.tts_clip_id) {
      const replay = document.createElement("button");
      replay.className = "tts-replay";
      replay.type = "button";
      replay.textContent = "🔊 Ascultă pe telefon";
      replay.addEventListener("click", () => {
        const audio = new Audio(`/api/tts/${msg.tts_clip_id}`);
        audio.play().catch(() => showToast("Clipul audio a expirat.", true));
      });
      div.appendChild(replay);
    }
    list.appendChild(div);
  }
  list.scrollTop = list.scrollHeight;
}

function renderMusicStatus() {
  const st = state.musicStatus;
  const active = Boolean(st && st.track);
  const errEl = $("music-error");
  if (errEl && st && st.error) {
    errEl.textContent = `⚠️ ${st.error}`;
    errEl.classList.remove("hidden");
  }
  $("now-card")?.classList.toggle("hidden", !active);
  $("music-now-card").classList.toggle("hidden", !active);
  $("mini-player").classList.toggle("hidden", !active);
  if (!active) return;

  const t = st.track;
  const hasQueue = Number(st.queue_len || 0) > 0;
  const subLabel = st.queued
    ? "Pornește după răspunsul vocal..."
    : (st.paused ? "În pauză" : `${t.artist}${hasQueue ? ` • +${st.queue_len} în coadă` : ""}`);
  $("now-thumb").src = t.thumbnail || "";
  $("now-title").textContent = t.title;
  $("now-artist").textContent = st.queued ? subLabel : t.artist;
  $("now-toggle-btn").textContent = st.paused ? "▶" : "❚❚";
  $("now-next-btn")?.classList.toggle("hidden", !hasQueue);

  $("mini-thumb").src = t.thumbnail || "";
  $("mini-title").textContent = t.title;
  $("mini-artist").textContent = subLabel;
  $("mini-toggle").textContent = st.paused ? "▶" : "❚❚";
  $("mini-next")?.classList.toggle("hidden", !hasQueue);
}

// --- LIVE GROQ FREE MODELS ---
function renderGroqModels(models, selectedModel, source, keyValid, errorMsg) {
  const sel = $("set-groq-model");
  const meta = $("groq-models-meta");
  const list = Array.isArray(models) && models.length ? models : [];
  sel.innerHTML = "";
  for (const m of list) {
    const opt = document.createElement("option");
    opt.value = m.id;
    opt.textContent = m.label || m.id;
    sel.appendChild(opt);
  }
  if (selectedModel && list.some((m) => m.id === selectedModel)) {
    sel.value = selectedModel;
  } else if (list.length) {
    sel.value = list[0].id;
  }

  meta.classList.remove("ok", "err");
  if (source === "groq_live" && keyValid) {
    meta.classList.add("ok");
    meta.textContent = `✓ ${list.length} modele gratuite încărcate live de pe Groq (cele mai noi primele)`;
  } else if (errorMsg) {
    meta.classList.add("err");
    meta.textContent = errorMsg;
  } else {
    meta.textContent = "Listă implicită — salvează cheia Groq API pentru lista live.";
  }
}

async function loadGroqModels(forceRefresh = false, showFeedback = false) {
  const btn = $("refresh-groq-models");
  if (btn) btn.disabled = true;
  try {
    const res = await api(`/api/groq/models?refresh=${forceRefresh ? "true" : "false"}`);
    renderGroqModels(res.models, res.selected_model, res.source, res.key_valid, res.error);
    if (showFeedback) {
      if (res.source === "groq_live") {
        showToast(`Actualizat: ${res.models.length} modele gratuite live de pe Groq!`);
      } else if (res.error) {
        showToast(res.error, true);
      }
    }
  } catch (err) {
    if (showFeedback) showToast(err.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- DATA LOADING ---
async function refreshAll() {
  const [spRes, devRes, chatRes, setRes, musRes, timRes] = await Promise.all([
    api("/api/speakers"),
    api("/api/devices"),
    api("/api/chat/history"),
    api("/api/settings"),
    api("/api/music/status"),
    api("/api/timers"),
  ]);

  state.speaker = spRes.speakers[0] || null;
  state.devices = devRes.devices || [];
  state.messages = chatRes.messages || [];
  state.timers = timRes.timers || [];
  state.musicStatus = musRes.status;
  state.hasGroqKey = Boolean(setRes.has_groq_key);

  $("groq-key-status").textContent = setRes.has_groq_key ? `(activă: ${setRes.groq_key_preview})` : "(neconfigurată)";
  $("set-tts-voice").value = setRes.tts_voice || "ro-RO-AlinaNeural";
  $("set-tts-enabled").checked = Boolean(setRes.tts_enabled);

  const stEl = $("storage-status");
  if (stEl && setRes.storage) {
    stEl.classList.remove("ok", "err");
    if (setRes.storage.backend === "appwrite") {
      if (setRes.storage.ready) {
        stEl.classList.add("ok");
        stEl.textContent = `✓ Stocare Appwrite (${setRes.storage.database_id}) — date persistente`;
      } else {
        stEl.classList.add("err");
        stEl.textContent = `⚠️ Appwrite: ${setRes.storage.error || "neconectat"}`;
      }
    } else {
      stEl.textContent = "Stocare SQLite locală (setează APPWRITE_* în Dokploy pentru persistență)";
    }
  }

  renderSpeaker();
  renderDevices();
  renderTimers();
  renderChat();
  renderMusicStatus();

  loadGroqModels(false, false);

  if (state.speaker) {
    pingSpeaker(true);
  }
}

async function pingSpeaker(silent = false) {
  if (!state.speaker) return;
  try {
    const res = await api(`/api/speakers/${state.speaker.id}/ping`, { method: "POST" });
    state.speakerOnline = Boolean(res.online);
    if (res.speaker) state.speaker = res.speaker;
    renderSpeaker();
    if (!silent) showToast(res.online ? `Boxa este online (${state.speaker.ip})` : "Boxa nu răspunde pe Wi-Fi.", !res.online);
  } catch (err) {
    if (!silent) showToast(err.message, true);
  }
}

// --- CHAT EVENTS ---
async function sendChatMessage(text) {
  const msg = text.trim();
  if (!msg) return;
  $("chat-input").value = "";
  state.messages.push({ role: "user", content: msg, actions: [] });
  const pendingIdx = state.messages.length;
  state.messages.push({ role: "assistant", content: "Cierra se gândește...", actions: [] });
  renderChat();

  try {
    const res = await api("/api/chat/send", { method: "POST", body: JSON.stringify({ message: msg }) });
    state.messages[pendingIdx - 1] = res.user_message;
    state.messages[pendingIdx] = res.assistant_message;
    if (res.used_model && $("set-groq-model").value !== res.used_model) {
      const sel = $("set-groq-model");
      if ([...sel.options].some((o) => o.value === res.used_model)) {
        sel.value = res.used_model;
      }
    }
    if (res.devices) {
      state.devices = res.devices;
      renderDevices();
    }
    if (res.speaker) {
      state.speaker = res.speaker;
      renderSpeaker();
    }
    if (res.timers) {
      state.timers = res.timers;
      renderTimers();
    }
    if (res.music_status) {
      state.musicStatus = res.music_status;
      renderMusicStatus();
    }
    renderChat();
    if (res.tts_sent_to_speaker) {
      showToast("Răspuns redat audio pe boxa Cierra.");
    } else if (res.tts_error) {
      showToast(`TTS: ${res.tts_error}`, true);
    }
  } catch (err) {
    state.messages[pendingIdx] = {
      role: "assistant",
      content: `⚠️ ${err.message}`,
      actions: [],
      isError: true,
    };
    renderChat();
    showToast(err.message, true);
  }
}

$("chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  sendChatMessage($("chat-input").value);
});

document.querySelectorAll("#quick-chips .chip").forEach((c) => {
  c.addEventListener("click", () => sendChatMessage(c.dataset.prompt));
});

// Universal voice dictation: Groq Whisper (whisper-large-v3-turbo, works on iPhone + Android + Desktop) with Web Speech fallback
const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
let mediaRec = null;
let mediaChunks = [];
let mediaStream = null;
let mediaAutoStop = null;

function startFallbackSpeechRec() {
  if (!SpeechRec) {
    showToast("Dictarea vocală necesită microfon pe HTTPS.", true);
    return;
  }
  const rec = new SpeechRec();
  rec.lang = "ro-RO";
  rec.interimResults = false;
  $("mic-btn").classList.add("listening");
  rec.onresult = (e) => {
    const transcript = e.results[0]?.[0]?.transcript || "";
    $("mic-btn").classList.remove("listening");
    if (transcript) sendChatMessage(transcript);
  };
  rec.onerror = () => $("mic-btn").classList.remove("listening");
  rec.onend = () => $("mic-btn").classList.remove("listening");
  rec.start();
}

async function stopWhisperRecording() {
  if (mediaAutoStop) {
    clearTimeout(mediaAutoStop);
    mediaAutoStop = null;
  }
  if (mediaRec && mediaRec.state !== "inactive") {
    mediaRec.stop();
  }
}

$("mic-btn").addEventListener("click", async () => {
  // Dacă deja înregistrează cu Groq Whisper -> oprește și trimite la transcriere
  if (mediaRec && mediaRec.state === "recording") {
    await stopWhisperRecording();
    return;
  }

  const canWhisper = Boolean(
    state.hasGroqKey &&
    navigator.mediaDevices &&
    navigator.mediaDevices.getUserMedia &&
    typeof MediaRecorder !== "undefined"
  );
  if (!canWhisper) {
    startFallbackSpeechRec();
    return;
  }

  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const mimeType = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
      ? "audio/webm;codecs=opus"
      : (MediaRecorder.isTypeSupported("audio/webm") ? "audio/webm" : (MediaRecorder.isTypeSupported("audio/mp4") ? "audio/mp4" : ""));
    mediaChunks = [];
    mediaRec = mimeType ? new MediaRecorder(mediaStream, { mimeType }) : new MediaRecorder(mediaStream);
    const ext = mimeType.includes("mp4") ? "m4a" : "webm";
    const baseMime = mimeType ? mimeType.split(";")[0] : "audio/webm";

    mediaRec.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) mediaChunks.push(ev.data);
    };
    mediaRec.onstop = async () => {
      $("mic-btn").classList.remove("listening");
      if (mediaStream) {
        mediaStream.getTracks().forEach((t) => t.stop());
        mediaStream = null;
      }
      const blob = new Blob(mediaChunks, { type: baseMime });
      mediaChunks = [];
      mediaRec = null;
      if (blob.size < 512) return;

      showToast("Transcriu comanda vocală (Whisper)...");
      try {
        const res = await api(`/api/chat/transcribe?filename=voice.${ext}`, {
          method: "POST",
          headers: { "Content-Type": baseMime },
          body: blob,
        });
        const text = (res.text || "").trim();
        if (text) {
          sendChatMessage(text);
        } else {
          showToast("Nu am auzit nicio comandă.", true);
        }
      } catch (err) {
        showToast(err.message, true);
      }
    };

    mediaRec.start();
    $("mic-btn").classList.add("listening");
    showToast("Ascult... apasă din nou pe microfon când termini.");
    mediaAutoStop = setTimeout(() => stopWhisperRecording(), 20000);
  } catch {
    startFallbackSpeechRec();
  }
});

// --- YOUTUBE MUSIC EVENTS ---
async function searchMusic(query) {
  const q = query.trim();
  if (!q) return;
  $("music-query").value = q;
  $("music-results").innerHTML = `<div class="empty-state">Caut pe YouTube Music...</div>`;
  try {
    const res = await api(`/api/music/search?q=${encodeURIComponent(q)}`);
    const items = res.results || [];
    state.lastSearchResults = items;
    if (!items.length) {
      $("music-results").innerHTML = `<div class="empty-state">Nu am găsit melodii pentru „${q}”.</div>`;
      return;
    }
    $("music-results").innerHTML = "";
    items.forEach((item, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "track-row";
      btn.innerHTML = `
        <img src="${item.thumbnail || ""}" alt="" loading="lazy" />
        <div class="track-meta">
          <div class="track-title"></div>
          <div class="track-sub"></div>
        </div>
        <span class="track-dur">${item.duration || ""}</span>
      `;
      btn.querySelector(".track-title").textContent = item.title;
      btn.querySelector(".track-sub").textContent = item.artist;
      btn.addEventListener("click", () => {
        const upcoming = items.slice(idx + 1, idx + 8);
        playTrack(item, upcoming);
      });
      $("music-results").appendChild(btn);
    });
  } catch (err) {
    $("music-results").innerHTML = `<div class="empty-state">${err.message}</div>`;
  }
}

async function playTrack(item, queue = []) {
  const errEl = $("music-error");
  if (errEl) { errEl.textContent = ""; errEl.classList.add("hidden"); }
  showToast(`Pornesc ${item.title} pe boxă...`);
  try {
    const res = await api("/api/music/play", {
      method: "POST",
      body: JSON.stringify({ ...item, queue }),
    });
    state.musicStatus = res.status;
    renderMusicStatus();
  } catch (err) {
    if (errEl) {
      errEl.textContent = `⚠️ ${err.message}`;
      errEl.classList.remove("hidden");
    }
    showToast(err.message, true);
  }
}

async function nextMusicTrack() {
  showToast("Trec la următoarea piesă...");
  try {
    const res = await api("/api/music/next", { method: "POST" });
    state.musicStatus = res.status;
    renderMusicStatus();
    if (res.track) showToast(`Redă: ${res.track.title}`);
  } catch (err) {
    showToast(err.message, true);
  }
}

async function toggleMusicPause() {
  const paused = state.musicStatus?.paused;
  const res = await api(paused ? "/api/music/resume" : "/api/music/pause", { method: "POST" });
  state.musicStatus = res.status;
  renderMusicStatus();
}

async function stopMusic() {
  const res = await api("/api/music/stop", { method: "POST" });
  state.musicStatus = res.status;
  renderMusicStatus();
}

$("music-search-form").addEventListener("submit", (e) => {
  e.preventDefault();
  searchMusic($("music-query").value);
});
document.querySelectorAll(".music-chip").forEach((c) => c.addEventListener("click", () => searchMusic(c.dataset.q)));
$("now-toggle-btn").addEventListener("click", toggleMusicPause);
$("mini-toggle").addEventListener("click", toggleMusicPause);
$("now-next-btn")?.addEventListener("click", nextMusicTrack);
$("mini-next")?.addEventListener("click", nextMusicTrack);
$("now-stop-btn").addEventListener("click", stopMusic);
$("mini-stop").addEventListener("click", stopMusic);

// --- DEVICES EVENTS & 1-TAP ESP-NOW DISCOVERY ---
function openDeviceModalWithNode(node = null) {
  $("add-device-form").reset();
  $("modal-discovered-list").classList.add("hidden");
  $("modal-discovered-list").innerHTML = "";
  if (node) {
    const niceName = node.slug && node.slug !== "lampa"
      ? node.slug.replace(/[_-]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase())
      : "Lampă";
    $("dev-name").value = niceName;
    $("dev-type").value = "lamp";
    $("dev-slug").value = "";
    $("dev-slug").placeholder = slugPreview(niceName);
    $("dev-mac").value = node.mac || "";
  }
  $("device-modal").classList.remove("hidden");
  setTimeout(() => $("dev-name").focus(), 120);
}

async function scanNearbyAccessoryNodes(targetListEl, inModal = false) {
  if (!inModal) {
    $("discovered-devices-card").classList.remove("hidden");
  }
  targetListEl.classList.remove("hidden");
  targetListEl.innerHTML = `<div class="muted">Scanez nodurile XIAO ESP32-C6 din cameră prin boxa Cierra...</div>`;

  try {
    const res = await api("/api/devices/discover", { method: "POST" });
    const nodes = res.nodes || [];
    if (!nodes.length) {
      targetListEl.innerHTML = `<div class="muted">Nu am detectat nicio lampă XIAO ESP32-C6 în apropiere. Asigură-te că lampa este alimentată și că boxa Cierra este online.</div>`;
      return;
    }

    targetListEl.innerHTML = "";
    for (const node of nodes) {
      const row = document.createElement("div");
      row.className = "disc-item";
      const info = document.createElement("div");
      info.style.minWidth = "0";
      const title = document.createElement("div");
      title.style.fontSize = "0.86rem";
      title.style.fontWeight = "700";
      title.textContent = node.already_paired
        ? `${node.paired_device_name} (asociat)`
        : `Lampă XIAO C6 (${node.slug || "lampa"})`;
      const sub = document.createElement("div");
      sub.className = "tile-slug";
      sub.textContent = `${node.mac || "MAC auto"} • ${node.state ? "APRINS" : "STINS"}`;
      info.appendChild(title);
      info.appendChild(sub);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `btn ${node.already_paired ? "ghost" : "primary"} compact`;
      btn.textContent = node.already_paired ? "Resincronizează" : (inModal ? "Selectează" : "Asociază");
      btn.addEventListener("click", async () => {
        if (node.already_paired && node.paired_device_id) {
          try {
            await api(`/api/devices/${node.paired_device_id}/pair`, { method: "POST" });
            showToast(`Pairing retrimis către „${node.paired_device_name}”.`);
          } catch (err) {
            showToast(err.message, true);
          }
          return;
        }
        if (inModal) {
          if (!$("dev-name").value.trim()) $("dev-name").value = "Lampă";
          $("dev-mac").value = node.mac || "";
          $("dev-slug").placeholder = slugPreview($("dev-name").value);
          showToast(`Selectat nod ${node.mac || node.slug} — apasă Asociază.`);
        } else {
          openDeviceModalWithNode(node);
        }
      });

      row.appendChild(info);
      row.appendChild(btn);
      targetListEl.appendChild(row);
    }
  } catch (err) {
    targetListEl.innerHTML = `<div class="muted">⚠️ ${err.message}</div>`;
    showToast(err.message, true);
  }
}

$("scan-devices-btn").addEventListener("click", () => {
  scanNearbyAccessoryNodes($("discovered-devices-list"), false);
});
$("close-discovered-devices").addEventListener("click", () => {
  $("discovered-devices-card").classList.add("hidden");
});
$("modal-scan-devices-btn").addEventListener("click", () => {
  scanNearbyAccessoryNodes($("modal-discovered-list"), true);
});
$("open-add-device").addEventListener("click", () => openDeviceModalWithNode(null));
$("close-device-modal").addEventListener("click", () => $("device-modal").classList.add("hidden"));
$("dev-name").addEventListener("input", (e) => {
  $("dev-slug").placeholder = slugPreview(e.target.value);
});

$("add-device-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await api("/api/devices", {
      method: "POST",
      body: JSON.stringify({
        name: $("dev-name").value.trim(),
        device_type: $("dev-type").value,
        slug: $("dev-slug").value.trim() || null,
        mac_address: $("dev-mac").value.trim(),
      }),
    });
    state.devices.push(res.device);
    renderDevices();
    $("add-device-form").reset();
    $("device-modal").classList.add("hidden");
    $("discovered-devices-card").classList.add("hidden");
    if (res.paired_over_air) {
      showToast(`Asociat prin ESP-NOW și salvat în lampă (${res.device.slug})!`);
    } else if (res.synced_to_speaker) {
      showToast(`Adăugat și sincronizat cu boxa (${res.device.slug}).`);
    } else {
      showToast(`Adăugat (${res.device.slug}).`);
    }
  } catch (err) {
    showToast(err.message, true);
  }
});

async function toggleDevice(id) {
  try {
    const res = await api(`/api/devices/${id}/toggle`, { method: "POST", body: JSON.stringify({}) });
    const idx = state.devices.findIndex((d) => d.id === id);
    if (idx >= 0) state.devices[idx] = res.device;
    renderDevices();
    if (!res.sent) showToast("Stare salvată, dar boxa nu are IP activ.", true);
  } catch (err) {
    showToast(err.message, true);
  }
}

async function removeDevice(id, name) {
  if (!confirm(`Ștergi dispozitivul „${name}”?`)) return;
  try {
    await api(`/api/devices/${id}`, { method: "DELETE" });
    state.devices = state.devices.filter((d) => d.id !== id);
    renderDevices();
    showToast("Dispozitiv șters.");
  } catch (err) {
    showToast(err.message, true);
  }
}

// --- SPEAKER & SETTINGS EVENTS ---
$("discover-btn").addEventListener("click", async () => {
  const list = $("discovered-list");
  list.classList.remove("hidden");
  list.innerHTML = `<div class="muted">Scanez rețeaua Wi-Fi (UDP 4444)...</div>`;
  try {
    const res = await api("/api/speakers/discover");
    const items = res.discovered || [];
    if (!items.length) {
      list.innerHTML = `<div class="muted">Nu am găsit nicio boxă Cierra pe Wi-Fi. Asigură-te că S3 e pornit pe aceeași rețea.</div>`;
      return;
    }
    list.innerHTML = "";
    for (const sp of items) {
      const row = document.createElement("div");
      row.className = "disc-item";
      row.innerHTML = `
        <div style="min-width:0">
          <div style="font-size:0.84rem;font-weight:700">${sp.ip}</div>
          <div class="tile-slug">${sp.uuid}</div>
        </div>
        <button class="btn primary compact" type="button">Alege</button>
      `;
      row.querySelector("button").addEventListener("click", () => {
        $("link-uuid").value = sp.uuid;
        $("link-ip").value = sp.ip;
        showToast("UUID și IP completate — apasă Asociază.");
      });
      list.appendChild(row);
    }
  } catch (err) {
    list.innerHTML = `<div class="muted">${err.message}</div>`;
  }
});

$("link-speaker-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await api("/api/speakers/link", {
      method: "POST",
      body: JSON.stringify({
        uuid: $("link-uuid").value.trim(),
        name: $("link-name").value.trim() || "Boxa Cierra",
        ip: $("link-ip").value.trim(),
      }),
    });
    state.speaker = res.speaker;
    renderSpeaker();
    showToast("Boxa Cierra a fost asociată în cont!");
    pingSpeaker(true);
  } catch (err) {
    showToast(err.message, true);
  }
});

$("sp-ping-btn").addEventListener("click", () => pingSpeaker(false));

$("sp-vol-slider").addEventListener("input", (e) => {
  $("sp-vol-label").textContent = `${e.target.value}%`;
});
$("sp-vol-slider").addEventListener("change", async (e) => {
  if (!state.speaker) return;
  try {
    const res = await api(`/api/speakers/${state.speaker.id}/volume`, {
      method: "POST",
      body: JSON.stringify({ volume: Number(e.target.value) }),
    });
    state.speaker = res.speaker;
  } catch (err) {
    showToast(err.message, true);
  }
});

document.querySelectorAll(".tone-btn").forEach((btn) => {
  btn.addEventListener("click", async () => {
    if (!state.speaker) return;
    try {
      await api(`/api/speakers/${state.speaker.id}/tone`, {
        method: "POST",
        body: JSON.stringify({ tone: btn.dataset.tone }),
      });
      showToast(`Ton trimis: ${btn.textContent}`);
    } catch (err) {
      showToast(err.message, true);
    }
  });
});

$("sp-unlink-btn").addEventListener("click", async () => {
  if (!state.speaker || !confirm("Deconectezi această boxă din cont?")) return;
  try {
    await api(`/api/speakers/${state.speaker.id}`, { method: "DELETE" });
    state.speaker = null;
    state.speakerOnline = false;
    renderSpeaker();
    showToast("Boxă deconectată.");
  } catch (err) {
    showToast(err.message, true);
  }
});

$("sp-setup-mode-btn").addEventListener("click", async () => {
  if (!state.speaker || !confirm("Trimiți boxa în Setup Mode (Bluetooth + Wi-Fi) pentru reconfigurare?")) return;
  try {
    await api(`/api/speakers/${state.speaker.id}/setup_mode`, { method: "POST" });
    showToast("Boxa intră în Setup Mode — deschid configuratorul.");
    openSetupWizard();
  } catch (err) {
    showToast(err.message, true);
  }
});

// --- ZERO-UUID SETUP WIZARD (WEB BLUETOOTH + SOFTAP FALLBACK) ---
const CIERRA_BLE_SVC_UUID  = "c1e44a00-0001-4000-8000-00805f9b34fb";
const CIERRA_BLE_INFO_UUID = "c1e44a00-0002-4000-8000-00805f9b34fb";
const CIERRA_BLE_SCAN_UUID = "c1e44a00-0003-4000-8000-00805f9b34fb";
const CIERRA_BLE_CFG_UUID  = "c1e44a00-0004-4000-8000-00805f9b34fb";

const wiz = {
  bleDevice: null,
  bleCfgChr: null,
  claimCode: "",
  pollTimer: null,
};

function stopWizardPoll() {
  if (wiz.pollTimer) {
    clearInterval(wiz.pollTimer);
    wiz.pollTimer = null;
  }
}

function closeSetupWizard() {
  stopWizardPoll();
  if (wiz.bleDevice && wiz.bleDevice.gatt && wiz.bleDevice.gatt.connected) {
    try { wiz.bleDevice.gatt.disconnect(); } catch {}
  }
  wiz.bleDevice = null;
  wiz.bleCfgChr = null;
  $("setup-wizard-modal").classList.add("hidden");
}

function setWizardMode(mode) {
  const isBle = mode === "ble";
  $("wiz-mode-ble").classList.toggle("active", isBle);
  $("wiz-mode-ap").classList.toggle("active", !isBle);
  $("wiz-ble-pane").classList.toggle("hidden", !isBle);
  $("wiz-ap-pane").classList.toggle("hidden", isBle);
  $("wiz-waiting").classList.add("hidden");

  if (!isBle) {
    prepareHotspotClaim();
  } else {
    stopWizardPoll();
    const hasBle = Boolean(navigator.bluetooth);
    $("wiz-ble-note").textContent = hasBle
      ? "Web Bluetooth detectat (Chrome/Android) — asocierea se face automat."
      : "Browserul tău (ex. Safari pe iPhone) nu suportă Web Bluetooth. Folosește tab-ul Hotspot Wi-Fi de sus.";
  }
}

async function startClaimPolling(code) {
  stopWizardPoll();
  wiz.claimCode = code;
  wiz.pollTimer = setInterval(async () => {
    try {
      const st = await api(`/api/setup/claim/${encodeURIComponent(code)}`);
      if (st.claimed && st.speaker) {
        stopWizardPoll();
        state.speaker = st.speaker;
        state.speakerOnline = true;
        renderSpeaker();
        $("wiz-ble-pane").classList.add("hidden");
        $("wiz-ap-pane").classList.add("hidden");
        $("wiz-waiting").classList.remove("hidden");
        $("wiz-spinner").classList.add("done");
        $("wiz-wait-title").textContent = "Boxa Cierra este conectată!";
        $("wiz-wait-sub").textContent = `Asociată automat ca „${st.speaker.name}” în contul tău.`;
        $("wiz-done-btn").classList.remove("hidden");
        showToast("Boxa Cierra a fost configurată și asociată!");
      } else if (st.expired) {
        stopWizardPoll();
        showToast("Codul de asociere a expirat. Încearcă din nou.", true);
      }
    } catch {}
  }, 1500);
}

async function prepareHotspotClaim() {
  const host = window.location.hostname;
  $("wiz-host-label").textContent = host;
  $("wiz-ap-code").textContent = "...";
  try {
    const res = await api("/api/setup/claim", {
      method: "POST",
      body: JSON.stringify({ speaker_name: $("wiz-ap-name").value.trim() || "Boxa Cierra" }),
    });
    $("wiz-ap-code").textContent = res.code;
    startClaimPolling(res.code);
  } catch (err) {
    showToast(err.message, true);
  }
}

function openSetupWizard() {
  stopWizardPoll();
  $("wiz-ble-step1").classList.remove("hidden");
  $("wiz-ble-step2").classList.add("hidden");
  $("wiz-waiting").classList.add("hidden");
  $("wiz-spinner").classList.remove("done");
  $("wiz-done-btn").classList.add("hidden");
  $("setup-wizard-modal").classList.remove("hidden");
  setWizardMode(navigator.bluetooth ? "ble" : "ap");
}

$("open-setup-wizard").addEventListener("click", openSetupWizard);
$("close-setup-wizard").addEventListener("click", closeSetupWizard);
$("wiz-done-btn").addEventListener("click", () => {
  closeSetupWizard();
  switchTab("chat");
});
$("wiz-mode-ble").addEventListener("click", () => setWizardMode("ble"));
$("wiz-mode-ap").addEventListener("click", () => setWizardMode("ap"));

$("wiz-copy-code").addEventListener("click", () => {
  if (wiz.claimCode && navigator.clipboard) {
    navigator.clipboard.writeText(wiz.claimCode);
    showToast("Cod copiat!");
  }
});
$("wiz-copy-host").addEventListener("click", () => {
  if (navigator.clipboard) {
    navigator.clipboard.writeText(window.location.hostname);
    showToast("Server copiat!");
  }
});

$("wiz-wifi-select").addEventListener("change", (e) => {
  if (e.target.value) $("wiz-wifi-ssid").value = e.target.value;
});

$("wiz-ble-scan").addEventListener("click", async () => {
  if (!navigator.bluetooth) {
    showToast("Acest browser nu suportă Web Bluetooth — folosește tab-ul Hotspot Wi-Fi.", true);
    setWizardMode("ap");
    return;
  }
  try {
    const device = await navigator.bluetooth.requestDevice({
      filters: [{ services: [CIERRA_BLE_SVC_UUID] }, { namePrefix: "Cierra-" }],
      optionalServices: [CIERRA_BLE_SVC_UUID],
    });
    wiz.bleDevice = device;
    showToast(`Conectare Bluetooth la ${device.name || "Cierra"}...`);

    const server = await device.gatt.connect();
    const service = await server.getPrimaryService(CIERRA_BLE_SVC_UUID);
    const infoChr = await service.getCharacteristic(CIERRA_BLE_INFO_UUID);
    const scanChr = await service.getCharacteristic(CIERRA_BLE_SCAN_UUID);
    wiz.bleCfgChr = await service.getCharacteristic(CIERRA_BLE_CFG_UUID);

    const dec = new TextDecoder();
    let bleName = device.name || "Cierra";
    try {
      const infoRaw = dec.decode(await infoChr.readValue());
      const info = JSON.parse(infoRaw);
      if (info.name) bleName = info.name;
    } catch {}

    // Populează rețelele Wi-Fi scanate de ESP32-S3
    const sel = $("wiz-wifi-select");
    sel.innerHTML = `<option value="">-- Alege rețeaua Wi-Fi găsită --</option>`;
    try {
      const scanRaw = dec.decode(await scanChr.readValue());
      const ssids = JSON.parse(scanRaw);
      if (Array.isArray(ssids) && ssids.length) {
        for (const s of ssids) {
          const opt = document.createElement("option");
          opt.value = s;
          opt.textContent = s;
          sel.appendChild(opt);
        }
        sel.classList.remove("hidden");
        $("wiz-wifi-ssid").value = ssids[0];
      } else {
        sel.classList.add("hidden");
      }
    } catch {
      sel.classList.add("hidden");
    }

    $("wiz-ble-found").textContent = `Boxă conectată prin Bluetooth: ${bleName}`;
    $("wiz-ble-step1").classList.add("hidden");
    $("wiz-ble-step2").classList.remove("hidden");
  } catch (err) {
    if (err.name !== "NotFoundError") {
      showToast(`Bluetooth: ${err.message}`, true);
    }
  }
});

$("wiz-ble-step2").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!wiz.bleCfgChr) {
    showToast("Conexiunea Bluetooth s-a întrerupt. Scanează din nou.", true);
    return;
  }
  const speakerName = $("wiz-speaker-name").value.trim() || "Boxa Cierra";
  const ssid = $("wiz-wifi-ssid").value.trim();
  const pass = $("wiz-wifi-pass").value;
  if (!ssid) return;

  try {
    const claimRes = await api("/api/setup/claim", {
      method: "POST",
      body: JSON.stringify({ speaker_name: speakerName }),
    });
    const isHttps = window.location.protocol === "https:";
    const cloudPort = window.location.port ? Number(window.location.port) : (isHttps ? 443 : 80);

    const payloadObj = {
      ssid,
      pass,
      cloud_host: window.location.hostname,
      cloud_port: cloudPort,
      cloud_tls: isHttps,
      claim_code: claimRes.code,
    };
    const encoded = new TextEncoder().encode(JSON.stringify(payloadObj) + "\n");

    // Trimite în bucăți de 20 bytes pentru compatibilitate garantată cu orice telefon/MTU
    for (let off = 0; off < encoded.length; off += 20) {
      const chunk = encoded.slice(off, off + 20);
      await wiz.bleCfgChr.writeValue(chunk);
    }

    $("wiz-ble-pane").classList.add("hidden");
    $("wiz-waiting").classList.remove("hidden");
    $("wiz-wait-title").textContent = "Se conectează boxa la Wi-Fi...";
    $("wiz-wait-sub").textContent = `Datele au fost trimise spre boxă. Aștept conectarea automată (cod ${claimRes.code})...`;
    startClaimPolling(claimRes.code);
  } catch (err) {
    showToast(`Eroare trimitere BLE: ${err.message}`, true);
  }
});

$("refresh-groq-models").addEventListener("click", () => loadGroqModels(true, true));

$("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    groq_model: $("set-groq-model").value || undefined,
    tts_voice: $("set-tts-voice").value,
    tts_enabled: $("set-tts-enabled").checked,
  };
  const keyVal = $("set-groq-key").value.trim();
  if (keyVal) payload.groq_api_key = keyVal;
  try {
    const res = await api("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
    $("set-groq-key").value = "";
    state.hasGroqKey = Boolean(res.has_groq_key);
    $("groq-key-status").textContent = res.has_groq_key ? `(activă: ${res.groq_key_preview})` : "(neconfigurată)";
    if (Array.isArray(res.models)) {
      renderGroqModels(res.models, res.groq_model, res.models_source, res.key_valid, res.models_error);
    }
    if (res.has_groq_key && res.key_valid === false && res.models_error) {
      showToast(res.models_error, true);
    } else if (res.models_source === "groq_live") {
      showToast(`Setări salvate! Încărcate ${res.models.length} modele gratuite live.`);
    } else {
      showToast("Setări salvate!");
    }
  } catch (err) {
    showToast(err.message, true);
  }
});

// --- OTA UPDATES (USER-APPROVED S3 & C6 HUB) ---
async function triggerSpeakerOta(target, title, version) {
  if (!state.speaker) return;
  if (!confirm(`Instalezi update-ul v${version} pe ${title}? Placa va descărca firmware-ul și va reporni automat (~20 secunde).`)) {
    return;
  }
  try {
    const res = await api(`/api/speakers/${state.speaker.id}/ota`, {
      method: "POST",
      body: JSON.stringify({ target }),
    });
    if (res.speaker) {
      state.speaker = res.speaker;
      renderSpeaker();
    }
    showToast(`Actualizare ${target.toUpperCase()} v${version} pornită!`);
  } catch (err) {
    showToast(err.message, true);
  }
}

$("ota-upload-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const target = $("ota-up-target").value;
  const version = $("ota-up-version").value.trim();
  const notes = $("ota-up-notes").value.trim();
  const fileInput = $("ota-up-file");
  const file = fileInput.files && fileInput.files[0];
  if (!file || !version) {
    showToast("Alege un fișier .bin și introdu versiunea.", true);
    return;
  }
  const btn = $("ota-up-submit");
  btn.disabled = true;
  btn.textContent = "Se încarcă .bin...";
  try {
    const qs = new URLSearchParams({ target, version, notes });
    const res = await api(`/api/firmware/upload?${qs.toString()}`, {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: file,
    });
    if (res.speaker) {
      state.speaker = res.speaker;
      renderSpeaker();
    }
    $("ota-upload-form").reset();
    showToast(`Firmware ${target.toUpperCase()} v${res.release.version} publicat! Acum poți apăsa Actualizează.`);
  } catch (err) {
    showToast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "Publică update OTA";
  }
});

// --- BOOTSTRAP & LIVE POLLING SYNC ---
async function pollLiveState() {
  if (!state.token) return;
  try {
    const live = await api("/api/live/state");
    if (live.music_status) {
      state.musicStatus = live.music_status;
      renderMusicStatus();
    }
    if (live.speaker) {
      state.speaker = live.speaker;
      if (live.speaker.cloud_connected) state.speakerOnline = true;
      renderSpeaker();
    }
    if (Array.isArray(live.devices)) {
      const prevSig = JSON.stringify(state.devices.map((d) => [d.id, d.state, d.name]));
      const nextSig = JSON.stringify(live.devices.map((d) => [d.id, d.state, d.name]));
      if (prevSig !== nextSig) {
        state.devices = live.devices;
        renderDevices();
      }
    }
    if (Array.isArray(live.timers)) {
      state.timers = live.timers;
      renderTimers();
    }
  } catch {}
}

async function enterApp() {
  $("auth-view").classList.add("hidden");
  $("app-view").classList.remove("hidden");
  $("account-username").textContent = state.user.username;
  switchTab("chat");
  await refreshAll();

  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = setInterval(pollLiveState, 3000);
}

(async function init() {
  checkAuthStorageHealth();
  if (!state.token) return;
  try {
    state.user = await api("/api/auth/me");
    await enterApp();
  } catch {
    logoutLocal();
  }
})();
