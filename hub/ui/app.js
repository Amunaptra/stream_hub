const app = document.querySelector("#app");
const MAX_PLAYLIST_STREAMS = 50;

const state = {
  devices: [],
  filter: "all",
  selected: null,
  config: null,
  streamHealth: [],
  commands: [],
  library: [],
  timer: null,
};

async function api(path, options = {}) {
  const response = await fetch(path, {
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!response.ok) {
    const message = await response.json().then(x => formatApiError(x.detail, response.status)).catch(() => `HTTP ${response.status}`);
    const error = new Error(message || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  if (response.status === 204) return null;
  return response.json();
}

function formatApiError(detail, status) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map(item => {
      const location = Array.isArray(item.loc) ? item.loc.filter(part => part !== "body").join(".") : "";
      return `${location ? `${location}: ` : ""}${item.msg || "Geçersiz değer"}`;
    }).join("; ");
  }
  if (detail && typeof detail === "object") return detail.message || detail.msg || JSON.stringify(detail);
  return `HTTP ${status}`;
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function formatBytes(value) {
  if (value === null || value === undefined) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = Number(value), index = 0;
  while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
  return `${size.toFixed(index > 1 ? 1 : 0)} ${units[index]}`;
}

function formatUptime(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  return days ? `${days}g ${hours}s` : `${hours}s`;
}

function formatAge(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const value = Math.max(0, Math.round(seconds));
  if (value < 90) return `${value} sn`;
  if (value < 5400) return `${Math.round(value / 60)} dk`;
  if (value < 129600) return `${Math.round(value / 3600)} sa`;
  return `${Math.round(value / 86400)} gün`;
}

const PLAYER_STATUS_LABELS = {
  playing: "Oynatıyor", starting: "Başlatılıyor", reconnecting: "Yeniden bağlanıyor",
  idle: "Oynatacak yayın yok", stopped: "Durdu", unknown: "Durum bilinmiyor",
};
const RESOURCE_LABELS = { disk: "disk dolu", temperature: "sıcaklık yüksek", logs: "günlük alanı dolu" };

function playerStatusLabel(status) {
  return PLAYER_STATUS_LABELS[status] || status || "Durum bilinmiyor";
}

// The Hub decides what counts as a problem; the panel only words it.
function issueText(issue) {
  switch (issue.code) {
    case "offline": return "Çevrimdışı";
    case "pending_approval": return "Onay bekliyor";
    case "player_service": return "Oynatıcı servisi çalışmıyor";
    case "not_playing": return playerStatusLabel(issue.detail);
    case "on_fallback": return "Yedek kaynakta";
    case "player_frozen": return issue.detail === "silent" ? "Oynatıcı yanıt vermiyor" : "Görüntü ilerlemiyor";
    case "sources_failing": return "Kaynak yanıt vermiyor";
    case "resources": {
      const parts = (issue.detail || "").split(", ").map(item => RESOURCE_LABELS[item] || item);
      const text = parts.join(", ");
      return text ? text.charAt(0).toUpperCase() + text.slice(1) : "Donanım uyarısı";
    }
    case "config_failed": return "Liste uygulanamadı";
    case "config_waiting": return "Liste cihaza ulaşmadı";
    case "clock": return "Cihaz saati yanlış";
    default: return issue.code;
  }
}

function attentionIssues(device) {
  return (device.health?.issues || []).filter(issue => issue.level !== "info");
}

function clockText(offsetSeconds) {
  if (offsetSeconds === null || offsetSeconds === undefined) return "—";
  if (Math.abs(offsetSeconds) < 120) return "Doğru";
  return `${formatAge(Math.abs(offsetSeconds))} ${offsetSeconds < 0 ? "geride" : "ileride"}`;
}

function deviceIssue(device) {
  const issue = attentionIssues(device)[0];
  if (issue) return issue.code;
  return device.approved ? null : "pending";
}

const COMMAND_LABELS = { player_restart: "Player restart", reboot: "Reboot", hub_url_change: "Hub adresi değişimi", update: "Güncelleme" };
const COMMAND_STATUS = {
  queued: ["Kuyrukta", "info"], delivered: ["Cihaza iletildi", "info"], completed: ["Tamamlandı", "ok"],
  failed: ["Başarısız", "bad"], expired: ["Süresi doldu", "warn"],
};
const COMMAND_REASONS = ["Siyah ekran", "Görüntü dondu", "Ses yok", "Yanlış yayın", "Ayar değişikliği sonrası", "Bakım"];

function commandReason(choice, note) {
  const text = [choice, (note || "").trim()].filter(Boolean).join(": ");
  return text ? text.slice(0, 200) : null;
}

function commandLine(record) {
  const [statusText, kind] = COMMAND_STATUS[record.status] || [record.status, ""];
  return {
    title: `${COMMAND_LABELS[record.command] || record.command}${record.update ? ` ${record.update.version}` : ""} · ${formatAge(record.age_seconds)} önce`,
    statusText, kind,
    note: [record.reason, commandOutcome(record)].filter(Boolean).join(" · "),
  };
}

function commandOutcome(record) {
  if (record.status === "failed") return record.result_message || null;
  if (record.status !== "expired") return null;
  return (record.result_message || "").includes("never reported")
    ? "Cihaz komutu aldı ama sonucu bildirmedi"
    : "Cihaz komutu zamanında almadı";
}

// With a single device there is no telling the source from the device.
function sourceVerdict(source) {
  const reporting = source.counts.ok + source.counts.failing + source.counts.standby;
  if (source.verdict === "down" && reporting === 1) return ["Ulaşılamıyor", "bad"];
  return SOURCE_VERDICT[source.verdict] || [source.verdict, ""];
}

// What one device's row says in the update window, and whether it can be picked.
function updateDeviceLine(item) {
  if (item.on_version) return { text: "Bu sürümde", kind: "ok", selectable: false, note: "" };
  if (item.command_status === "queued") return { text: "Kuyrukta", kind: "info", selectable: false, note: item.online ? "" : "Cihaz çevrimdışı; açılınca alır" };
  if (item.command_status === "delivered") return { text: "Kuruluyor", kind: "info", selectable: false, note: "Cihaz paketi kurup oynatmayı doğruluyor" };
  if (!item.capable) return { text: "Uzaktan güncellenemez", kind: "", selectable: false, note: `Sürüm ${item.agent_version}: önce 0.1.14 SSH ile kurulmalı` };
  if (item.command_status === "failed") return { text: "Başarısız", kind: "bad", selectable: true, note: item.command_message || "" };
  if (item.command_status === "expired") return { text: "Süresi doldu", kind: "warn", selectable: true, note: "Cihaz komutu zamanında almadı ya da sonucu bildirmedi" };
  return { text: `Sürüm ${item.agent_version}`, kind: "", selectable: true, note: item.online ? "" : "Çevrimdışı" };
}

function formatBytes(bytes) {
  return bytes >= 1048576 ? `${(bytes / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

const SOURCE_VERDICT = {
  down: ["Hiçbir cihaz ulaşamıyor", "bad"], partial: ["Bazı cihazlar ulaşamıyor", "warn"],
  unknown: ["Bilgi yok", ""], standby: ["Beklemede", "info"], ok: ["Sağlıklı", "ok"],
};

// Another device's list goes out with this device's own audio settings.
function copyPayload(targetConfig, streams) {
  return {
    default_seconds: targetConfig.default_seconds || 20,
    streams: streams.map(item => ({ ...item })),
    audio: targetConfig.audio || { enabled: false, volume: 50, output: "auto" },
  };
}

function deviceName(device) {
  return device.display_name || device.hostname;
}

function badge(text, kind = "") {
  return el("span", `badge ${kind}`, text);
}

function toast(message) {
  document.querySelector(".toast")?.remove();
  const node = el("div", "toast", message);
  document.body.append(node);
  setTimeout(() => node.remove(), 2600);
}

function renderLogin(message = "") {
  clearInterval(state.timer);
  app.innerHTML = "";
  const wrap = el("main", "login-wrap");
  const card = el("section", "login-card");
  card.append(el("div", "eyebrow", "Yerel yönetim"), el("h1", "", "Stream Hub"), el("p", "subtitle", "Odroid yayın cihazlarınızı tek noktadan yönetin."));
  const usernameField = el("div", "field");
  usernameField.append(el("label", "", "Kullanıcı adı"));
  const username = document.createElement("input");
  username.type = "text"; username.autocomplete = "username"; username.placeholder = "Kullanıcı adınız";
  usernameField.append(username);
  const passwordField = el("div", "field");
  passwordField.append(el("label", "", "Parola"));
  const password = document.createElement("input");
  password.type = "password"; password.autocomplete = "current-password"; password.placeholder = "Parolanız";
  passwordField.append(password);
  const button = el("button", "btn primary", "Giriş yap");
  button.style.marginTop = "14px";
  button.style.width = "100%";
  const error = el("div", "error", message);
  error.hidden = !message;
  async function login() {
    error.hidden = true; button.disabled = true;
    try {
      await api("/api/v1/session", { method: "POST", body: JSON.stringify({ username: username.value.trim(), password: password.value }) });
      await loadDevices();
    } catch (e) {
      error.textContent = "Kullanıcı adı veya parola hatalı."; error.hidden = false;
    } finally { button.disabled = false; }
  }
  button.onclick = login;
  username.addEventListener("keydown", event => { if (event.key === "Enter") password.focus(); });
  password.addEventListener("keydown", event => { if (event.key === "Enter") login(); });
  card.append(usernameField, passwordField, button, error); wrap.append(card); app.append(wrap); username.focus();
}

function renderDashboard() {
  app.innerHTML = `
    <div class="shell">
      <header class="topbar"><div class="topbar-inner">
        <div class="brand"><span class="brand-mark"></span><span>Stream Hub</span></div>
        <div class="top-actions"><button class="btn ghost" id="sources">Kaynaklar</button><button class="btn ghost" id="streamLibrary">Yayın kütüphanesi</button><button class="btn ghost" id="updates">Güncellemeler</button><button class="btn ghost" id="hubMigration">Hub adresi</button><button class="btn ghost" id="refresh">Yenile</button><button class="btn ghost" id="account">Hesap</button><button class="btn ghost" id="logout">Çıkış</button></div>
      </div></header>
      <main class="content">
        <div class="eyebrow">Merkezi yayın kontrolü</div>
        <h1>Cihaz filosu</h1>
        <p class="subtitle">Tüm Odroid oynatıcıların canlı durumu ve merkezi yönetimi.</p>
        <section class="summary" id="summary"></section>
        <div class="toolbar"><div class="filters" id="filters"></div><span class="last-update" id="updated"></span></div>
        <section class="panel"><div id="deviceList"></div></section>
      </main>
    </div>`;
  document.querySelector("#refresh").onclick = () => loadDevices(true);
  document.querySelector("#sources").onclick = openSources;
  document.querySelector("#streamLibrary").onclick = openStreamLibrary;
  document.querySelector("#updates").onclick = openUpdates;
  document.querySelector("#hubMigration").onclick = openHubMigration;
  document.querySelector("#account").onclick = openAccount;
  document.querySelector("#logout").onclick = async () => { await api("/api/v1/session", { method: "DELETE" }); renderLogin(); };
  renderSummary(); renderFilters(); renderDeviceList();
}

function parseLibraryText(filename, text) {
  const trimmed = text.trim();
  if (!trimmed) throw new Error("Dosya boş.");
  if (filename.toLowerCase().endsWith(".json") || trimmed.startsWith("[") || trimmed.startsWith("{")) {
    const parsed = JSON.parse(trimmed);
    const rows = Array.isArray(parsed) ? parsed : parsed.streams;
    if (!Array.isArray(rows)) throw new Error("JSON bir dizi veya streams dizisi içermeli.");
    return rows.map(item => ({ id: item.id ?? item.name ?? "", url: item.url ?? "", seconds: Number(item.seconds ?? 20) }));
  }
  let generated = 0;
  return trimmed.split(/\r?\n/).map(line => line.trim()).filter(line => line && !line.startsWith("#")).map(line => {
    const parts = line.includes("|") ? line.split("|").map(value => value.trim()) : [line];
    if (parts.length === 1) {
      generated += 1;
      return { id: `stream-${String(generated).padStart(3, "0")}`, url: parts[0], seconds: 20 };
    }
    return { id: parts[0], url: parts[1] || "", seconds: Number(parts[2] || 20) };
  });
}

async function openStreamLibrary() {
  const backdrop = el("div", "library-backdrop");
  const card = el("section", "library-card");
  const head = el("div", "drawer-head");
  const title = el("div"); title.append(el("div", "eyebrow", "Ortak kaynak havuzu"), el("h2", "", "Yayın kütüphanesi"));
  const close = el("button", "btn ghost", "Kapat"); close.onclick = () => backdrop.remove(); head.append(title, close); card.append(head);
  card.append(el("div", "notice", "Dosyadaki yayınlar yalnız Hub kütüphanesine kaydedilir; hiçbir Odroid playlist'i otomatik değişmez. TXT: id|url|süre veya satır başına yalnız URL. JSON: [{id, url, seconds}]."));
  const importArea = el("div", "library-import");
  const file = document.createElement("input"); file.type = "file"; file.accept = ".txt,.json,text/plain,application/json";
  const importButton = el("button", "btn primary", "Dosyayı içe aktar"); importButton.disabled = true;
  const preview = el("div", "library-preview", "Bir TXT veya JSON dosyası seçin.");
  let pending = [];
  file.onchange = async () => {
    importButton.disabled = true;
    try {
      const selectedFile = file.files[0];
      if (!selectedFile) throw new Error("Dosya seçilmedi.");
      pending = parseLibraryText(selectedFile.name, await selectedFile.text());
      if (!pending.length) throw new Error("Dosyada yayın bulunamadı.");
      preview.textContent = `${pending.length} yayın bulundu. İlk kayıt: ${pending[0].id} → ${pending[0].url}`;
      importButton.disabled = false;
    } catch (error) {
      pending = [];
      preview.textContent = `Dosya okunamadı: ${error.message}`;
    }
  };
  importArea.append(file, importButton, preview); card.append(importArea);
  const result = el("div", "library-result"); card.append(result);
  const libraryToolbar = el("div", "library-toolbar");
  const search = document.createElement("input"); search.type = "search"; search.placeholder = "Yayın ID veya URL ara"; search.autocomplete = "off";
  const selectVisible = el("button", "btn", "Görünenleri seç");
  const clearSelection = el("button", "btn ghost", "Seçimi temizle");
  const deleteSelected = el("button", "btn danger", "Seçilileri sil (0)"); deleteSelected.disabled = true;
  libraryToolbar.append(search, selectVisible, clearSelection, deleteSelected); card.append(libraryToolbar);
  const list = el("div", "library-list"); card.append(list);
  const selectedIds = new Set();

  const filteredLibrary = () => {
    const query = search.value.trim().toLocaleLowerCase("tr-TR");
    if (!query) return state.library;
    return state.library.filter(item => `${item.id} ${item.url}`.toLocaleLowerCase("tr-TR").includes(query));
  };

  const updateSelection = () => {
    deleteSelected.textContent = `Seçilileri sil (${selectedIds.size})`;
    deleteSelected.disabled = selectedIds.size === 0;
    clearSelection.disabled = selectedIds.size === 0;
  };

  const renderRows = () => {
    list.innerHTML = "";
    const visible = filteredLibrary();
    const heading = el("div", "section-title");
    heading.append(el("h3", "", `Kayıtlı yayınlar (${visible.length}/${state.library.length})`));
    list.append(heading);
    selectVisible.disabled = visible.length === 0;
    if (!visible.length) {
      list.append(el("div", "empty compact", state.library.length ? "Aramayla eşleşen yayın yok." : "Kütüphane henüz boş."));
      updateSelection();
      return;
    }
    visible.forEach(item => {
      const row = el("div", "library-row");
      const selected = document.createElement("input"); selected.type = "checkbox"; selected.checked = selectedIds.has(item.id); selected.title = "Toplu işlem için seç";
      selected.onchange = () => { selected.checked ? selectedIds.add(item.id) : selectedIds.delete(item.id); updateSelection(); };
      const info = el("div", "library-info"); info.append(el("strong", "", item.id), el("span", "", item.url));
      const duration = badge(item.seconds === 0 ? "Süresiz" : `${item.seconds} sn`, "info");
      const remove = el("button", "btn ghost remove", "×"); remove.title = "Kütüphaneden kaldır";
      remove.onclick = async () => {
        if (!confirm(`${item.id} kütüphaneden kaldırılsın mı? Cihaz playlist'leri etkilenmez.`)) return;
        await api(`/api/v1/stream-library/${encodeURIComponent(item.id)}`, { method: "DELETE" });
        selectedIds.delete(item.id);
        await renderList();
      };
      row.append(selected, info, duration, remove); list.append(row);
    });
    updateSelection();
  };

  const renderList = async () => {
    state.library = await api("/api/v1/stream-library");
    const validIds = new Set(state.library.map(item => item.id));
    [...selectedIds].forEach(id => { if (!validIds.has(id)) selectedIds.delete(id); });
    renderRows();
  };
  search.oninput = renderRows;
  selectVisible.onclick = () => { filteredLibrary().forEach(item => selectedIds.add(item.id)); renderRows(); };
  clearSelection.onclick = () => { selectedIds.clear(); renderRows(); };
  deleteSelected.onclick = async () => {
    const ids = [...selectedIds];
    if (!ids.length || !confirm(`${ids.length} yayın kütüphaneden silinsin mi? Cihaz playlist'leri etkilenmez.`)) return;
    deleteSelected.disabled = true;
    try {
      const response = await api("/api/v1/stream-library/bulk-delete", { method: "POST", body: JSON.stringify({ ids }) });
      selectedIds.clear();
      result.innerHTML = "";
      result.append(badge(`${response.deleted.length} yayın silindi`, "ok"));
      if (response.missing.length) result.append(document.createTextNode(" "), badge(`${response.missing.length} bulunamadı`, "warn"));
      await renderList();
    } catch (error) { result.innerHTML = ""; result.append(el("div", "error", error.message)); updateSelection(); }
  };
  importButton.onclick = async () => {
    importButton.disabled = true; result.innerHTML = "";
    try {
      const response = await api("/api/v1/stream-library/import", { method: "POST", body: JSON.stringify({ items: pending }) });
      result.append(badge(`${response.imported.length} aktarıldı`, "ok"));
      if (response.errors.length) {
        result.append(document.createTextNode(" "), badge(`${response.errors.length} hatalı`, "bad"));
        response.errors.forEach(item => result.append(el("div", "error", `Satır ${item.index + 1}${item.id ? ` (${item.id})` : ""}: ${item.message}`)));
      }
      await renderList();
    } catch (error) { result.append(el("div", "error", error.message)); }
    finally { importButton.disabled = false; }
  };
  backdrop.onclick = event => { if (event.target === backdrop) backdrop.remove(); };
  backdrop.append(card); document.body.append(backdrop);
  try { await renderList(); } catch (error) { result.append(el("div", "error", `Kütüphane alınamadı: ${error.message}`)); }
}

async function openLibraryPicker(playlist) {
  let items;
  try { items = await api("/api/v1/stream-library"); }
  catch (error) { toast(`Kütüphane alınamadı: ${error.message}`); return; }
  const existingIds = new Set([...playlist.querySelectorAll(".stream-id")].map(input => input.value.trim()));
  const existingUrls = new Set([...playlist.querySelectorAll(".stream-url")].map(input => input.value.trim()));
  const backdrop = el("div", "library-backdrop picker");
  const card = el("section", "library-card picker-card");
  const head = el("div", "drawer-head");
  const title = el("div"); title.append(el("div", "eyebrow", "Playlist planlama"), el("h2", "", "Kütüphaneden yayın ekle"));
  const close = el("button", "btn ghost", "Kapat"); close.onclick = () => backdrop.remove(); head.append(title, close); card.append(head);
  card.append(el("div", "notice", "Seçilen yayınlar bu cihazın formuna pasif eklenir. Oynatmak istediklerinizi etkinleştirip Kaydet ve gönder düğmesine basın."));
  const choices = el("div", "library-choices");
  items.forEach(item => {
    const disabled = existingIds.has(item.id) || existingUrls.has(item.url);
    const label = el("label", `library-choice${disabled ? " disabled" : ""}`);
    const checkbox = document.createElement("input"); checkbox.type = "checkbox"; checkbox.disabled = disabled; checkbox.dataset.id = item.id;
    const info = el("span", "library-info"); info.append(el("strong", "", item.id), el("span", "", disabled ? `${item.url} · zaten listede` : item.url));
    label.append(checkbox, info); choices.append(label);
  });
  if (!items.length) choices.append(el("div", "empty compact", "Kütüphane boş."));
  const addSelected = el("button", "btn primary", "Seçilileri pasif ekle");
  addSelected.onclick = () => {
    const selected = [...choices.querySelectorAll("input:checked")].map(input => items.find(item => item.id === input.dataset.id));
    if (playlist.children.length + selected.length > MAX_PLAYLIST_STREAMS) { toast(`Cihaz listesi ${MAX_PLAYLIST_STREAMS} yayın sınırını aşamaz`); return; }
    selected.forEach(item => playlist.append(streamRow({ id: item.id, url: item.url, seconds: item.seconds, enabled: false })));
    backdrop.remove(); toast(`${selected.length} yayın forma pasif eklendi`);
  };
  card.append(choices, addSelected); backdrop.append(card); document.body.append(backdrop);
}

async function openSources() {
  let sources;
  try { sources = await api("/api/v1/sources"); }
  catch (error) { toast(`Kaynak durumu alınamadı: ${error.message}`); return; }
  const backdrop = el("div", "library-backdrop");
  const card = el("section", "library-card");
  const head = el("div", "drawer-head");
  const title = el("div"); title.append(el("div", "eyebrow", "Kaynak bakışı"), el("h2", "", "Kaynaklar"));
  const close = el("button", "btn ghost", "Kapat"); close.onclick = () => backdrop.remove(); head.append(title, close); card.append(head);
  card.append(el("div", "notice", "Her kaynağı, onu kullanan cihazların kendi yoklamasına göre gösterir. Hiçbir cihaz ulaşamıyorsa sorun kaynaktadır; yalnız bazıları ulaşamıyorsa o cihazlara ya da ağlarına bakın."));
  const list = el("div", "library-list");
  sources.forEach(source => {
    const [text, kind] = sourceVerdict(source);
    const row = el("div", "source-row");
    const info = el("span", "library-info"); info.append(el("strong", "", source.ids.join(", ")), el("span", "", source.url));
    const usage = el("span", "source-usage", `${source.device_count} cihaz · ${source.playing_count} oynatıyor`);
    row.append(info, usage, badge(text, kind));
    const failing = source.devices.filter(item => item.state === "failing");
    if (failing.length) row.append(el("small", "", `Ulaşamayan: ${failing.map(item => item.name).join(", ")}`));
    const fallback = source.devices.filter(item => item.on_fallback);
    if (fallback.length) row.append(el("small", "", `Yedekten oynatan: ${fallback.map(item => item.name).join(", ")}`));
    if (source.counts.standby && source.verdict !== "standby") row.append(el("small", "", `${source.counts.standby} cihazda öncelikli kaynak, yayında değil`));
    const quiet = source.counts.offline + source.counts.stale + source.counts.unknown;
    if (quiet) row.append(el("small", "", `${quiet} cihazdan güncel bilgi yok`));
    list.append(row);
  });
  if (!sources.length) list.append(el("div", "empty compact", "Onaylı cihazlarda etkin kaynak yok."));
  card.append(list); backdrop.append(card); document.body.append(backdrop);
}

async function openUpdates() {
  const backdrop = el("div", "library-backdrop");
  const card = el("section", "library-card");
  const head = el("div", "drawer-head");
  const title = el("div"); title.append(el("div", "eyebrow", "Cihaz yazılımı"), el("h2", "", "Güncellemeler"));
  const close = el("button", "btn ghost", "Kapat");
  let timer = null; let selected = null;
  const dismiss = () => { clearInterval(timer); backdrop.remove(); };
  close.onclick = dismiss; head.append(title, close); card.append(head);
  card.append(el("div", "notice", "Yeni sürüm önce tek cihaza gönderilir; o cihaz yeni sürümü çalıştırmadan diğerlerine gönderilemez. Cihaz güncellemeden sonra oynatmayı doğrulayamazsa kendiliğinden eski sürüme döner. Güncelleme sırasında ekran birkaç saniye kararır."));
  const uploadRow = el("div", "library-import");
  const file = document.createElement("input"); file.type = "file"; file.accept = ".gz,.tgz,application/gzip";
  const upload = el("button", "btn", "Paketi yükle");
  uploadRow.append(file, upload); card.append(uploadRow);
  const packages = el("div", "library-list");
  const devicesTitle = el("h3", "update-devices-title", "");
  const devices = el("div", "library-choices");
  const send = el("button", "btn primary", "Seçili cihazlara gönder"); send.hidden = true;
  card.append(packages, devicesTitle, devices, send);

  async function showDevices() {
    if (!selected) { devicesTitle.textContent = ""; devices.replaceChildren(); send.hidden = true; return; }
    let rows;
    try { rows = await api(`/api/v1/updates/${encodeURIComponent(selected)}/devices`); }
    catch (error) { selected = null; return showDevices(); }
    const picked = new Set([...devices.querySelectorAll("input:checked")].map(input => input.dataset.id));
    devicesTitle.textContent = `${selected} sürümü için cihazlar`;
    devices.replaceChildren();
    rows.forEach(item => {
      const view = updateDeviceLine(item);
      const label = el("label", `library-choice update-choice${view.selectable ? "" : " disabled"}`);
      const input = document.createElement("input"); input.type = "checkbox"; input.dataset.id = item.device_id;
      input.disabled = !view.selectable; input.checked = view.selectable && picked.has(item.device_id);
      const info = el("span", "library-info"); info.append(el("strong", "", item.name));
      if (view.note) info.append(el("span", "", view.note));
      label.append(input, info, badge(view.text, view.kind)); devices.append(label);
    });
    if (!rows.length) devices.append(el("div", "empty compact", "Onaylı cihaz yok."));
    send.hidden = !rows.length;
  }

  async function showPackages() {
    let items;
    try { items = await api("/api/v1/updates"); }
    catch (error) { toast(`Güncellemeler alınamadı: ${error.message}`); return; }
    packages.replaceChildren();
    items.forEach(item => {
      const row = el("div", "source-row");
      const info = el("span", "library-info");
      info.append(el("strong", "", `Sürüm ${item.version}`), el("span", "", `${formatBytes(item.size)} · ${item.file_count} dosya · SHA-256 ${item.sha256.slice(0, 12)}…${item.commit ? ` · commit ${item.commit.slice(0, 7)}` : ""}`));
      const usage = el("span", "source-usage", `${item.devices_on_version}/${item.devices_total} cihaz bu sürümde`);
      const rowActions = el("span", "actions");
      const choose = el("button", `btn${selected === item.version ? " primary" : ""}`, "Cihazlar");
      choose.onclick = async () => { selected = item.version; await showPackages(); await showDevices(); };
      const remove = el("button", "btn danger", "Sil");
      remove.onclick = async () => {
        if (!confirm(`${item.version} paketi Hub'dan silinsin mi? Cihazlardaki kurulu sürüm değişmez.`)) return;
        try { await api(`/api/v1/updates/${encodeURIComponent(item.version)}`, { method: "DELETE" }); if (selected === item.version) selected = null; await showPackages(); await showDevices(); }
        catch (error) { toast(`Silinemedi: ${error.message}`); }
      };
      rowActions.append(choose, remove); row.append(info, usage, rowActions); packages.append(row);
    });
    if (!items.length) packages.append(el("div", "empty compact", "Yüklü güncelleme paketi yok."));
  }

  upload.onclick = async () => {
    if (!file.files.length) { toast("Önce paket dosyasını seçin"); return; }
    upload.disabled = true;
    try {
      const saved = await api("/api/v1/updates", { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file.files[0] });
      toast(`Sürüm ${saved.version} paketi yüklendi`); file.value = ""; selected = saved.version;
      await showPackages(); await showDevices();
    } catch (error) { toast(error.message); }
    finally { upload.disabled = false; }
  };
  send.onclick = async () => {
    const ids = [...devices.querySelectorAll("input:checked")].map(input => input.dataset.id);
    if (!ids.length) { toast("Önce cihaz seçin"); return; }
    if (!confirm(`${ids.length} cihaz ${selected} sürümüne güncellenecek. Devam edilsin mi?`)) return;
    send.disabled = true;
    try {
      const results = await api(`/api/v1/updates/${encodeURIComponent(selected)}/rollout`, { method: "POST", body: JSON.stringify({ device_ids: ids }) });
      const refused = results.filter(item => !item.ok);
      toast(refused.length ? `${results.length - refused.length} cihaza gönderildi, ${refused.length} cihaz atlandı` : `${results.length} cihaza gönderildi`);
      devices.querySelectorAll("input:checked").forEach(input => { input.checked = false; });
    } catch (error) { toast(error.message); }
    finally { send.disabled = false; await showPackages(); await showDevices(); }
  };
  backdrop.append(card); document.body.append(backdrop);
  await showPackages();
  timer = setInterval(async () => { if (!document.body.contains(backdrop)) { clearInterval(timer); return; } if (selected) { await showPackages(); await showDevices(); } }, 5000);
}

function devicePicker({ eyebrow, heading, notice, exclude, multiple, actionLabel, onChoose }) {
  const backdrop = el("div", "library-backdrop picker");
  const card = el("section", "library-card picker-card");
  const head = el("div", "drawer-head");
  const title = el("div"); title.append(el("div", "eyebrow", eyebrow), el("h2", "", heading));
  const close = el("button", "btn ghost", "Kapat"); close.onclick = () => backdrop.remove(); head.append(title, close); card.append(head);
  card.append(el("div", "notice", notice));
  const choices = el("div", "library-choices");
  const candidates = state.devices.filter(item => item.approved && item.device_id !== exclude);
  candidates.forEach(item => {
    const label = el("label", "library-choice");
    const input = document.createElement("input"); input.type = multiple ? "checkbox" : "radio"; input.name = "device-pick"; input.dataset.id = item.device_id;
    const info = el("span", "library-info"); info.append(el("strong", "", deviceName(item)), el("span", "", `${item.hostname}${item.online ? "" : " · çevrimdışı"}`));
    label.append(input, info); choices.append(label);
  });
  if (!candidates.length) choices.append(el("div", "empty compact", "Başka onaylı cihaz yok."));
  const action = el("button", "btn primary", actionLabel);
  const results = el("div", "migration-results");
  action.onclick = async () => {
    const picked = [...choices.querySelectorAll("input:checked")].map(input => candidates.find(item => item.device_id === input.dataset.id));
    if (!picked.length) { toast("Önce cihaz seçin"); return; }
    action.disabled = true;
    try { await onChoose(picked, { backdrop, results }); }
    finally { action.disabled = false; }
  };
  card.append(choices, action, results); backdrop.append(card); document.body.append(backdrop);
}

function readPlaylistForm(playlist) {
  return [...playlist.querySelectorAll(".stream-row")].map(row => ({
    id: row.querySelector(".stream-id").value.trim(),
    enabled: row.querySelector(".stream-enabled").checked,
    priority: row.querySelector(".stream-priority").checked,
    fallback_enabled: row.querySelector(".stream-fallback-enabled").checked,
    fallback_url: row.querySelector(".stream-fallback-url").value.trim() || null,
    seconds: Number(row.querySelector(".stream-seconds").value),
    url: row.querySelector(".stream-url").value.trim(),
  })).filter(item => item.id || item.url);
}

function openCopyFrom(device, playlist) {
  devicePicker({
    eyebrow: "Liste kopyalama", heading: "Başka cihazın listesini al", exclude: device.device_id, multiple: false, actionLabel: "Listeyi forma al",
    notice: "Seçilen cihazın listesi bu cihazın formuna yazılır; ses ayarları değişmez. Kaydet ve gönder'e basana kadar cihaza hiçbir şey gitmez.",
    onChoose: async ([source], { backdrop }) => {
      try {
        const config = await api(`/api/v1/devices/${encodeURIComponent(source.device_id)}/config`);
        playlist.replaceChildren(...(config.streams || []).map(item => streamRow(item)));
        if (!playlist.children.length) playlist.append(streamRow());
        backdrop.remove(); toast(`${deviceName(source)} listesi forma alındı. Kaydet ve gönder ile uygulanır.`);
      } catch (error) { toast(`Liste alınamadı: ${error.message}`); }
    },
  });
}

function openCopyTo(device, playlist) {
  devicePicker({
    eyebrow: "Liste kopyalama", heading: "Bu listeyi başka cihazlara gönder", exclude: device.device_id, multiple: true, actionLabel: "Seçili cihazlara gönder",
    notice: "Formdaki liste seçilen cihazlara gönderilir; her cihaz kendi ses ayarını korur. Çevrimdışı cihaz listeyi açıldığında alır. Bu işlemin geri alması yoktur.",
    onChoose: async (targets, { results }) => {
      const streams = readPlaylistForm(playlist);
      if (!streams.length) { toast("Gönderilecek yayın yok"); return; }
      if (!confirm(`${targets.length} cihazın oynatma listesi değiştirilecek:\n${targets.map(deviceName).join("\n")}`)) return;
      results.replaceChildren();
      for (const target of targets) {
        const line = el("div", "migration-result"); line.append(el("strong", "", deviceName(target)));
        try {
          const path = `/api/v1/devices/${encodeURIComponent(target.device_id)}/config`;
          const saved = await api(path, { method: "PUT", body: JSON.stringify(copyPayload(await api(path), streams)) });
          line.append(badge(`Revision ${saved.revision}`, "ok"));
        } catch (error) { line.append(badge("Gönderilemedi", "bad"), el("small", "", error.message)); }
        results.append(line);
      }
      await loadDevices();
    },
  });
}

async function openHubMigration() {
  const backdrop = el("div", "drawer-backdrop");
  const card = el("section", "account-card hub-migration-card");
  const head = el("div", "drawer-head");
  const title = el("div");
  title.append(el("div", "eyebrow", "Filo bağlantısı"), el("h2", "", "Hub adresini değiştir"));
  const close = el("button", "btn ghost", "Kapat");
  let pollTimer = null;
  const dismiss = () => { clearInterval(pollTimer); backdrop.remove(); };
  close.onclick = dismiss; head.append(title, close); card.append(head);
  card.append(el("div", "notice", "Odroidlerin erişebildiği LAN adresini yazın. Her cihaz önce yeni Hub'ı test eder; başarılı olursa adresi kalıcı kaydeder. Player yeniden başlamaz."));
  const field = el("div", "field"); field.append(el("label", "", "Yeni Hub adresi"));
  const input = document.createElement("input"); input.placeholder = "http://192.168.100.200:8788"; input.autocomplete = "off"; input.spellcheck = false; field.append(input); card.append(field);
  const send = el("button", "btn primary", "Test et ve tüm cihazlara gönder"); send.style.marginTop = "18px"; send.style.width = "100%";
  const error = el("div", "error"); error.hidden = true;
  const results = el("div", "migration-results");
  card.append(send, error, results);
  send.onclick = async () => {
    const hubUrl = input.value.trim().replace(/\/$/, "");
    if (!confirm(`${hubUrl} adresi tüm onaylı Odroidlere gönderilsin mi?`)) return;
    send.disabled = true; error.hidden = true; results.innerHTML = "";
    try {
      const queued = await api("/api/v1/fleet/hub-url", { method: "POST", body: JSON.stringify({ hub_url: hubUrl }) });
      const tracked = new Map(queued.map(item => [item.device_id, item.command_id]));
      const renderStatus = async () => {
        const rows = await Promise.all([...tracked].map(async ([deviceId, commandId]) => {
          const commands = await api(`/api/v1/devices/${encodeURIComponent(deviceId)}/commands`);
          return commands.find(item => item.command_id === commandId);
        }));
        results.innerHTML = "";
        rows.forEach(item => {
          const device = state.devices.find(entry => entry.device_id === item.device_id);
          const row = el("div", "migration-result");
          const kind = item.status === "completed" ? "ok" : item.status === "failed" ? "bad" : "info";
          row.append(el("span", "", device ? deviceName(device) : item.device_id), badge(item.status, kind));
          if (item.result_message) row.append(el("small", "", item.result_message));
          results.append(row);
        });
        if (rows.every(item => ["completed", "failed"].includes(item.status))) clearInterval(pollTimer);
      };
      await renderStatus(); pollTimer = setInterval(() => renderStatus().catch(() => {}), 3000);
      toast(`${queued.length} cihaza Hub adresi komutu gönderildi`);
    } catch (e) { error.textContent = e.message; error.hidden = false; send.disabled = false; }
  };
  backdrop.onclick = event => { if (event.target === backdrop) dismiss(); };
  backdrop.append(card); document.body.append(backdrop); input.focus();
}

async function openAccount() {
  let profile;
  try { profile = await api("/api/v1/admin/profile"); }
  catch (e) { toast(`Hesap bilgisi alınamadı: ${e.message}`); return; }
  const backdrop = el("div", "drawer-backdrop");
  const card = el("section", "account-card");
  const head = el("div", "drawer-head");
  const title = el("div"); title.append(el("div", "eyebrow", "Yönetici hesabı"), el("h2", "", "Giriş bilgilerini değiştir"));
  const close = el("button", "btn ghost", "Kapat"); close.onclick = () => backdrop.remove(); head.append(title, close); card.append(head);
  const usernameField = el("div", "field"); usernameField.append(el("label", "", "Kullanıcı adı"));
  const username = document.createElement("input"); username.value = profile.username; username.autocomplete = "username"; usernameField.append(username);
  const currentField = el("div", "field"); currentField.append(el("label", "", "Mevcut parola"));
  const current = document.createElement("input"); current.type = "password"; current.autocomplete = "current-password"; currentField.append(current);
  const passwordField = el("div", "field"); passwordField.append(el("label", "", "Yeni parola (en az 8 karakter)"));
  const password = document.createElement("input"); password.type = "password"; password.autocomplete = "new-password"; passwordField.append(password);
  const repeatField = el("div", "field"); repeatField.append(el("label", "", "Yeni parola tekrar"));
  const repeat = document.createElement("input"); repeat.type = "password"; repeat.autocomplete = "new-password"; repeatField.append(repeat);
  const error = el("div", "error"); error.hidden = true;
  const save = el("button", "btn primary", "Bilgileri değiştir"); save.style.marginTop = "18px"; save.style.width = "100%";
  save.onclick = async () => {
    error.hidden = true;
    if (password.value !== repeat.value) { error.textContent = "Yeni parolalar eşleşmiyor."; error.hidden = false; return; }
    save.disabled = true;
    try {
      await api("/api/v1/admin/credentials", { method: "PUT", body: JSON.stringify({ current_password: current.value, username: username.value.trim(), new_password: password.value }) });
      backdrop.remove(); renderLogin(); toast("Bilgiler değiştirildi. Yeni bilgilerinizle giriş yapın.");
    } catch (e) { error.textContent = e.message; error.hidden = false; save.disabled = false; }
  };
  card.append(usernameField, currentField, passwordField, repeatField, save, error);
  backdrop.onclick = event => { if (event.target === backdrop) backdrop.remove(); };
  backdrop.append(card); document.body.append(backdrop); current.focus();
}

function renderSummary() {
  const summary = document.querySelector("#summary");
  if (!summary) return;
  const total = state.devices.length;
  const online = state.devices.filter(x => x.online).length;
  const pending = state.devices.filter(x => !x.approved).length;
  const issues = state.devices.filter(x => deviceIssue(x) && deviceIssue(x) !== "pending").length;
  summary.innerHTML = "";
  [["Toplam cihaz", total], ["Online", online], ["Onay bekleyen", pending], ["Dikkat gereken", issues]].forEach(([label, value]) => {
    const card = el("article", "metric"); card.append(el("div", "metric-label", label), el("div", "metric-value", value)); summary.append(card);
  });
}

function renderFilters() {
  const filters = document.querySelector("#filters");
  if (!filters) return;
  filters.innerHTML = "";
  [["all", "Tümü"], ["online", "Online"], ["pending", "Onay bekleyen"], ["issues", "Sorunlu"]].forEach(([id, label]) => {
    const button = el("button", `filter ${state.filter === id ? "active" : ""}`, label);
    button.onclick = () => { state.filter = id; renderFilters(); renderDeviceList(); };
    filters.append(button);
  });
}

function filteredDevices() {
  if (state.filter === "online") return state.devices.filter(x => x.online);
  if (state.filter === "pending") return state.devices.filter(x => !x.approved);
  if (state.filter === "issues") return state.devices.filter(x => deviceIssue(x));
  return state.devices;
}

function renderDeviceList() {
  const host = document.querySelector("#deviceList");
  if (!host) return;
  host.innerHTML = "";
  const devices = filteredDevices();
  if (!devices.length) { host.append(el("div", "empty", "Bu filtrede cihaz bulunmuyor.")); return; }
  const table = el("table", "device-table");
  table.innerHTML = "<thead><tr><th>Cihaz</th><th>Durum</th><th>Aktif yayın</th><th>Sağlık</th><th>Config</th><th></th></tr></thead>";
  const body = document.createElement("tbody");
  devices.forEach(device => {
    const row = el("tr", "device-row");
    const name = el("td"); name.append(el("div", "device-name", deviceName(device)), el("div", "device-id", `${device.hostname} · ${device.device_id}`));
    const statusCell = el("td"); statusCell.append(device.online ? badge("Online", "ok") : badge("Offline", "bad"));
    if (!device.approved) statusCell.append(document.createTextNode(" "), badge("Onay bekliyor", "warn"));
    if (!device.online) statusCell.append(el("div", "device-id", `Son temas ${formatAge(device.health?.seconds_since_heartbeat)} önce`));
    const stream = el("td", "stream-name", device.current_stream_id || "—");
    if (device.current_source_role) stream.append(el("div", "", device.current_source_role === "fallback" ? "Yedek kaynak" : "Ana kaynak"));
    const health = el("td", "health-cell");
    const problems = device.online ? attentionIssues(device) : [];
    problems.slice(0, 2).forEach(issue => health.append(badge(issueText(issue), issue.level === "bad" ? "bad" : "warn")));
    if (problems.length > 2) health.append(badge(`+${problems.length - 2}`, "warn"));
    if (!problems.length) health.append(badge(device.online ? "Sorun yok" : "Bilinmiyor", device.online ? "ok" : ""));
    if (device.online && device.health?.streams_standby) health.append(el("div", "device-id", `${device.health.streams_standby} öncelikli kaynak beklemede`));
    const sync = el("td");
    const syncText = device.config_sync_status || "reported";
    sync.append(badge(syncText, syncText === "failed" ? "bad" : syncText === "applied" ? "ok" : "info"));
    const action = el("td"); const open = el("button", "btn", "Yönet"); open.onclick = () => openDevice(device.device_id); action.append(open);
    row.append(name, statusCell, stream, health, sync, action); body.append(row);
  });
  table.append(body); host.append(table);
}

async function loadDevices(showToast = false) {
  try {
    state.devices = await api("/api/v1/devices");
    if (!document.querySelector(".shell")) renderDashboard();
    else { renderSummary(); renderDeviceList(); }
    const updated = document.querySelector("#updated");
    if (updated) updated.textContent = `Son güncelleme ${new Date().toLocaleTimeString()}`;
    if (showToast) toast("Cihaz listesi güncellendi");
    clearInterval(state.timer); state.timer = setInterval(() => loadDevices(), 10000);
  } catch (e) {
    if (e.status === 401) renderLogin(); else if (showToast) toast("Cihaz listesi alınamadı");
  }
}

async function openDevice(deviceId) {
  const [device, config, streamHealth] = await Promise.all([
    api(`/api/v1/devices/${encodeURIComponent(deviceId)}`),
    api(`/api/v1/devices/${encodeURIComponent(deviceId)}/config`),
    api(`/api/v1/devices/${encodeURIComponent(deviceId)}/stream-health`),
  ]);
  state.selected = device; state.config = config; state.streamHealth = streamHealth;
  state.commands = device.approved ? await api(`/api/v1/devices/${encodeURIComponent(deviceId)}/commands`).catch(() => []) : [];
  renderDrawer();
}

function detailStat(label, value) {
  const node = el("div", "detail-stat"); node.append(el("span", "", label), el("strong", "", value)); return node;
}

function streamHealthView(stream, health) {
  const wrap = el("div", "stream-health");
  if (!stream.enabled) {
    wrap.append(badge("Devre dışı"));
    return wrap;
  }
  if (!health) {
    wrap.append(badge("Kontrol bekliyor"));
    return wrap;
  }
  const view = {
    ok: ["Sağlıklı", "ok"], failing: ["Hatalı", "bad"],
    standby: ["Beklemede", "info"], stale: ["Kontrol eski", "warn"],
  }[health.state] || (health.ok ? ["Sağlıklı", "ok"] : ["Hatalı", "bad"]);
  wrap.append(badge(view[0], view[1]));
  const details = health.state === "standby"
    ? "Öncelikli kaynak şu an yayında değil"
    : health.ok
      ? `${health.status_code ?? "—"} · ${health.latency_ms} ms`
      : `${health.status_code ?? "—"} · ${health.error || "Kaynak yanıt vermiyor"}`;
  // The device clock may be months off; the Hub works the age out itself.
  wrap.append(el("small", "", details), el("small", "", `Son kontrol ${formatAge(health.age_seconds)} önce`));
  return wrap;
}

function streamRow(stream = { id: "", enabled: true, seconds: 20, url: "" }, health = null) {
  const row = el("div", "stream-row");
  const enabled = document.createElement("input"); enabled.type = "checkbox"; enabled.checked = stream.enabled; enabled.className = "stream-enabled"; enabled.title = "Aktif";
  const priority = document.createElement("input"); priority.type = "checkbox"; priority.checked = !!stream.priority; priority.className = "stream-priority";
  const priorityLabel = el("label", "priority-choice", "Öncelikli"); priorityLabel.prepend(priority);
  priorityLabel.title = "Cihaz başına tek öncelikli yayın. Aktif ve sağlıklıyken normal listeyi askıya alır; kapanınca listeye dönülür.";
  priority.onchange = () => {
    if (priority.checked) row.closest(".playlist")?.querySelectorAll(".stream-priority").forEach(other => { if (other !== priority) other.checked = false; });
  };
  const id = document.createElement("input"); id.value = stream.id; id.placeholder = "Yayın ID"; id.className = "stream-id";
  const seconds = document.createElement("input"); seconds.type = "number"; seconds.min = "0"; seconds.max = "86400"; seconds.value = stream.seconds; seconds.className = "stream-seconds";
  const url = document.createElement("input"); url.value = stream.url; url.placeholder = "http(s), rtmp(s), rtsp(s), udp veya rtp://239.x.x.x:port"; url.className = "stream-url"; url.autocomplete = "off"; url.spellcheck = false;
  const remove = el("button", "btn ghost remove", "×"); remove.title = "Yayını kaldır"; remove.onclick = () => row.remove();
  const fallbackEditor = el("div", "fallback-editor");
  const fallback = document.createElement("input"); fallback.type = "checkbox"; fallback.className = "stream-fallback-enabled"; fallback.checked = !!stream.fallback_enabled;
  const fallbackLabel = el("label", "priority-choice", "Fallback"); fallbackLabel.prepend(fallback);
  const fallbackUrl = document.createElement("input"); fallbackUrl.className = "stream-fallback-url"; fallbackUrl.value = stream.fallback_url || ""; fallbackUrl.placeholder = "Yedek yayın adresi"; fallbackUrl.autocomplete = "off"; fallbackUrl.spellcheck = false; fallbackUrl.hidden = !fallback.checked;
  fallbackUrl.title = "Ana adres kesilirse bu adres kullanılır. Ana adres kararlı geri geldiğinde otomatik dönülür.";
  const suggestions = document.createElement("datalist"); suggestions.id = `fallback-${Date.now()}-${Math.random().toString(36).slice(2)}`; fallbackUrl.setAttribute("list", suggestions.id);
  fallbackUrl.onfocus = async () => {
    try {
      const items = await api("/api/v1/stream-library"); suggestions.replaceChildren();
      items.forEach(item => { const option = document.createElement("option"); option.value = item.url; option.label = item.id; suggestions.append(option); });
    } catch (e) { toast(`Kaynak havuzu okunamadı: ${e.message}`); }
  };
  fallback.onchange = () => { fallbackUrl.hidden = !fallback.checked; if (fallback.checked) fallbackUrl.focus(); };
  fallbackEditor.append(fallbackLabel, fallbackUrl, suggestions);
  row.append(enabled, id, seconds, url, priorityLabel, streamHealthView(stream, health), remove, fallbackEditor); return row;
}

function renderDrawer() {
  document.querySelector(".drawer-backdrop")?.remove();
  const device = state.selected, config = state.config, streamHealth = state.streamHealth;
  const backdrop = el("div", "drawer-backdrop");
  const drawer = el("aside", "drawer");
  const head = el("div", "drawer-head");
  const title = el("div"); title.append(el("div", "eyebrow", `${device.hostname} · ${device.device_id}`), el("h2", "", deviceName(device)), device.online ? badge("Online", "ok") : badge("Offline", "bad"));
  const close = el("button", "btn ghost", "Kapat"); close.onclick = () => backdrop.remove(); head.append(title, close); drawer.append(head);
  const nameSection = el("section", "device-name-editor");
  const nameField = el("div", "field"); nameField.append(el("label", "", "Hub üzerindeki cihaz adı"));
  const nameInput = document.createElement("input"); nameInput.value = device.display_name || ""; nameInput.maxLength = 80; nameInput.placeholder = device.hostname; nameField.append(nameInput);
  const nameSave = el("button", "btn primary", "Adı kaydet");
  nameSave.onclick = async () => {
    nameSave.disabled = true;
    try {
      await api(`/api/v1/devices/${encodeURIComponent(device.device_id)}/name`, { method: "PUT", body: JSON.stringify({ display_name: nameInput.value.trim() || null }) });
      toast("Cihaz adı kaydedildi"); await loadDevices(); await openDevice(device.device_id);
    } catch (e) { toast(`Cihaz adı kaydedilemedi: ${e.message}`); nameSave.disabled = false; }
  };
  nameInput.addEventListener("keydown", event => { if (event.key === "Enter") nameSave.click(); });
  nameSection.append(nameField, nameSave); drawer.append(nameSection);
  const grid = el("div", "detail-grid");
  grid.append(
    detailStat("IP", device.ip_addresses[0] || "—"),
    detailStat("CPU / RAM", `${device.cpu_percent ?? "—"}% / ${device.memory_percent ?? "—"}%`),
    detailStat("Disk boş", formatBytes(device.disk_free_bytes)),
    detailStat("Sıcaklık", device.temperature_c === null ? "—" : `${device.temperature_c}°C`),
    detailStat("Log kullanımı", formatBytes(device.log_usage_bytes)),
    detailStat("Uptime", formatUptime(device.uptime_seconds)),
    detailStat("Player", device.player_service),
    detailStat("Revision", `${device.config_revision} → ${device.desired_revision ?? device.config_revision}`),
    detailStat("Son temas", `${formatAge(device.health?.seconds_since_heartbeat)} önce`),
    detailStat("Oynatıcı durumu", `${playerStatusLabel(device.health?.player_status)} · ${formatAge(device.health?.player_state_age_seconds)} önce yazıldı`),
    detailStat("Cihaz saati", clockText(device.health?.clock_offset_seconds)),
    detailStat("Ajan sürümü", device.agent_version)
  );
  drawer.append(grid);
  const problems = device.online ? attentionIssues(device) : [];
  if (problems.length) {
    const issueBox = el("div", "issue-list");
    problems.forEach(issue => {
      const line = el("div", "issue-line");
      line.append(badge(issueText(issue), issue.level === "bad" ? "bad" : "warn"));
      if (issue.code === "sources_failing" || issue.code === "on_fallback") line.append(el("small", "", issue.detail || ""));
      issueBox.append(line);
    });
    drawer.append(issueBox);
  }
  if (!device.approved) {
    const notice = el("div", "notice", "Bu cihaz otomatik keşfedildi. Config veya sistem komutu göndermeden önce cihazı onaylayın.");
    const approve = el("button", "btn primary", "Cihazı onayla"); approve.style.marginTop = "10px";
    approve.onclick = async () => { await api(`/api/v1/devices/${encodeURIComponent(device.device_id)}/approve`, { method: "POST" }); toast("Cihaz onaylandı"); await loadDevices(); await openDevice(device.device_id); };
    notice.append(document.createElement("br"), approve); drawer.append(notice);
  }
  const audioSection = el("section", "section");
  audioSection.append(el("h3", "", "Ses ayarları"));
  const audio = config.audio || { enabled: false, volume: 50, output: "auto" };
  const audioEnabled = document.createElement("input"); audioEnabled.type = "checkbox"; audioEnabled.checked = audio.enabled;
  const audioLabel = el("label", "", " Ses açık"); audioLabel.prepend(audioEnabled);
  const audioOutput = document.createElement("select");
  for (const [value, label] of [["auto", "Varsayılan çıkış"], ["hdmi", "HDMI"], ["usb", "USB ses kartı"]]) {
    const option = document.createElement("option"); option.value = value; option.textContent = label; audioOutput.append(option);
  }
  audioOutput.value = audio.output;
  const audioVolume = document.createElement("input"); audioVolume.type = "range"; audioVolume.min = "0"; audioVolume.max = "100"; audioVolume.value = audio.volume;
  const volumeLabel = el("span", "", `%${audio.volume}`); audioVolume.oninput = () => { volumeLabel.textContent = `%${audioVolume.value}`; };
  audioSection.append(audioLabel, audioOutput, audioVolume, volumeLabel,
    el("small", "", "Kaydet ve gönder ile uygulanır. USB/HDMI seçiliyse kart bağlı olmalıdır. Başlangıçta düşük ses kullanın."));
  drawer.append(audioSection);
  const playlistSection = el("section", "section");
  const sectionTitle = el("div", "section-title"); sectionTitle.append(el("h3", "", "Oynatma listesi"));
  const countState = name => streamHealth.filter(item => item.state === name).length;
  const healthyCount = countState("ok"), unhealthyCount = countState("failing"), standbyCount = countState("standby");
  const healthSummary = el("div", "playlist-health-summary");
  healthSummary.append(badge(`${healthyCount} sağlıklı`, "ok"), badge(`${unhealthyCount} hatalı`, unhealthyCount ? "bad" : ""));
  if (standbyCount) healthSummary.append(badge(`${standbyCount} beklemede`, "info"));
  sectionTitle.append(healthSummary);
  const actions = el("div", "actions"); const add = el("button", "btn", "+ Yayın"); const addLibrary = el("button", "btn", "+ Kütüphaneden"); const send = el("button", "btn primary", "Kaydet ve gönder");
  const copyFrom = el("button", "btn", "Başka cihazdan al"); const copyTo = el("button", "btn", "Diğer cihazlara gönder");
  copyFrom.disabled = copyTo.disabled = !device.approved;
  actions.append(add, addLibrary, copyFrom, copyTo, send); sectionTitle.append(actions); playlistSection.append(sectionTitle);
  const healthById = new Map(streamHealth.map(item => [item.id, item]));
  const playlist = el("div", "playlist"); (config.streams || []).forEach(item => playlist.append(streamRow(item, healthById.get(item.id)))); if (!config.streams?.length) playlist.append(streamRow());
  playlistSection.append(el("small", "", "Her cihazda yalnız bir öncelikli yayın seçilebilir. Aktif ve sağlıklıyken süre sınırı olmadan oynar; kapanınca normal listeye dönülür."));
  add.onclick = () => {
    if (playlist.children.length >= MAX_PLAYLIST_STREAMS) {
      toast(`Bir oynatma listesi en fazla ${MAX_PLAYLIST_STREAMS} yayın içerebilir`);
      return;
    }
    playlist.append(streamRow());
  };
  addLibrary.onclick = () => openLibraryPicker(playlist);
  copyFrom.onclick = () => openCopyFrom(device, playlist);
  copyTo.onclick = () => openCopyTo(device, playlist);
  send.disabled = !device.approved;
  send.onclick = async () => {
    const streams = readPlaylistForm(playlist);
    send.disabled = true;
    try {
      const result = await api(`/api/v1/devices/${encodeURIComponent(device.device_id)}/config`, { method: "PUT", body: JSON.stringify({ default_seconds: config.default_seconds || 20, streams, audio: { enabled: audioEnabled.checked, volume: Number(audioVolume.value), output: audioOutput.value } }) });
      toast(`Config revision ${result.revision} gönderim kuyruğunda`); await loadDevices();
    } catch (e) { toast(`Config kaydedilemedi: ${e.message}`); }
    finally { send.disabled = false; }
  };
  playlistSection.append(playlist); drawer.append(playlistSection);
  const commands = el("section", "section"); commands.append(el("h3", "", "Cihaz komutları"));
  const commandActions = el("div", "command-actions");
  const restart = el("button", "btn", "Player restart"); const reboot = el("button", "btn danger", "Cihazı reboot et");
  restart.disabled = reboot.disabled = !device.approved;
  const reasonChoice = document.createElement("select"); reasonChoice.className = "command-reason";
  [["", "Neden (isteğe bağlı)"], ...COMMAND_REASONS.map(item => [item, item])].forEach(([value, label]) => { const option = document.createElement("option"); option.value = value; option.textContent = label; reasonChoice.append(option); });
  const reasonNote = document.createElement("input"); reasonNote.className = "command-note"; reasonNote.maxLength = 160; reasonNote.placeholder = "Not";
  const history = el("div", "command-history");
  const showHistory = records => {
    history.replaceChildren();
    records.slice(0, 8).forEach(record => {
      const view = commandLine(record); const line = el("div", "migration-result");
      line.append(el("strong", "", view.title), badge(view.statusText, view.kind));
      if (view.note) line.append(el("small", "", view.note));
      history.append(line);
    });
  };
  const run = async (command, message) => {
    const sent = await queueCommand(device.device_id, command, message, commandReason(reasonChoice.value, reasonNote.value));
    if (!sent) return;
    reasonChoice.value = ""; reasonNote.value = "";
    showHistory(await api(`/api/v1/devices/${encodeURIComponent(device.device_id)}/commands`).catch(() => state.commands));
  };
  restart.onclick = () => run("player_restart", "Player restart kuyruğa alındı");
  reboot.onclick = async () => { if (confirm(`${deviceName(device)} yeniden başlatılsın mı?`)) await run("reboot", "Reboot kuyruğa alındı"); };
  commandActions.append(reasonChoice, reasonNote, restart, reboot); commands.append(commandActions);
  commands.append(el("small", "", "Cihaz komutu zamanında almazsa komut iptal edilir; cihaz sonradan açıldığında kendiliğinden çalışmaz."));
  showHistory(state.commands); commands.append(history); drawer.append(commands);
  backdrop.onclick = event => { if (event.target === backdrop) backdrop.remove(); };
  backdrop.append(drawer); document.body.append(backdrop);
}

async function queueCommand(deviceId, command, message, reason = null) {
  try {
    await api(`/api/v1/devices/${encodeURIComponent(deviceId)}/commands`, { method: "POST", body: JSON.stringify({ command, reason }) });
    toast(message); return true;
  } catch (error) { toast(`Komut gönderilemedi: ${error.message}`); return false; }
}

loadDevices();
