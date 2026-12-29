"use strict";
// Панель заявок: таблица в духе Google-таблицы «Брони» + форма новой заявки + расписание.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const DOW = ["воскресенье", "понедельник", "вторник", "среда", "четверг", "пятница", "суббота"];
const FLAG_COLORS = { overdue: "--f-overdue-b", new: "--f-new-b", today: "--f-today-b", nostep: "--f-nostep-b", soon: "--f-soon-b", review: "--f-review-b" };
const CLOSED = new Set(["отказ", "Далеко", "нецелевой лид", "просто покататься", "другое"]);

const state = { me: null, meta: null, leads: [], byId: new Map(), counters: {}, flag: "", editing: null, lastNow: null, calMonth: null };

async function api(path, opts = {}) {
  const o = { headers: {}, credentials: "same-origin", ...opts };
  if (o.body && typeof o.body !== "string") { o.body = JSON.stringify(o.body); o.headers["Content-Type"] = "application/json"; }
  const r = await fetch(path, o);
  if (r.status === 401 && path !== "/api/login") { showLogin(); throw new Error("Нужно войти"); }
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : null;
  // «бронь оплачена», а у клиента уже есть оплаченная бронь — спрашиваем; подтвердили — сохраняем ещё раз
  if (r.status === 409 && data?.detail?.code === "duplicate_paid") {
    const ok = await new Promise((res) => {
      toast(`⚠️ ${esc(data.detail.text)}<br><b>Это другой праздник — нажмите сюда, чтобы всё равно отметить.</b>`, () => res(true));
      setTimeout(() => res(false), 8000);
    });
    if (!ok) throw new Error("Не отмечено: похоже на дубль");
    const body = typeof opts.body === "string" ? JSON.parse(opts.body) : opts.body;
    return api(path, { ...opts, body: { ...body, confirm_duplicate: true } });
  }
  // оплаченную бронь сняли (статус, сумма, «снять бронь») — вместо этого окно «отмена с возвратом или без» (Андрей 27.12.2026)
  if (r.status === 409 && data?.detail?.code === "cancel_booking") {
    const { lead } = await api(`/api/leads/${data.detail.lead_id}`);
    toast(esc(data.detail.text));
    cancelDialog(lead, (nl) => { if (typeof updateRow === "function") updateRow(nl); openLead.flush = null; openLead(nl.id); },
      () => { openLead.flush = null; if ($("#dlg-lead")?.open) openLead(lead.id); else if (typeof loadLeads === "function") loadLeads(); });
    throw new Error("Сначала выберите: отмена с возвратом предоплаты или без");
  }
  if (!r.ok) throw new Error((data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) || r.statusText);
  return data;
}

function toast(text, onClick) {
  const t = document.createElement("div");
  t.className = "toast";
  t.innerHTML = text;
  t.onclick = () => { onClick?.(); t.remove(); };
  $("#toasts").append(t);
  setTimeout(() => t.remove(), 8000);
}
const isMobile = () => matchMedia("(max-width: 760px)").matches;
// роли: owner — разработчик, director — директор (всё); admin — администратор; senior — старший банкетный менеджер
// (заявки как менеджер + ведёт расписание); manager — банкетный менеджер
const isStaff = () => !!state.me && ["owner", "director", "admin"].includes(state.me.role);
const isManager = () => !!state.me && ["manager", "senior"].includes(state.me.role);
// тариф дня: по календарю тарифов, иначе по дню недели (сб, вс — выходной)
const isWeekendDay = (iso) => { const k = state.meta?.tariff_days?.[iso]; return k ? k === "weekend" : [0, 6].includes(parseISO(iso).getDay()); };
const canSchedule = () => !!state.me && ["owner", "director", "senior"].includes(state.me.role);
// день оплаты брони прошёл — менеджер и администратор его уже не меняют (на сервере то же правило)
// день оплаты прошёл — менеджер его не меняет; но дату, поставленную сегодня, можно поправить и стереть
const paidDayLocked = (l) => !!l.prepaid_at && !isOwner() && l.prepaid_at.slice(0, 10) < isoDay(serverNow())
  && !(l.prepaid_set_at && l.prepaid_set_at.slice(0, 10) >= isoDay(serverNow()));
const fmtDayShort = (d) => { const [y, m, dd] = d.slice(0, 10).split("-"); return `${dd}.${m}.${y}`; };
const isOwner = () => !!state.me && ["owner", "director"].includes(state.me.role);   // удалять заявки может только владелец
// комментарии: администратор — только свою колонку, банкетный менеджер — только свою, владелец — обе
// администратор управляет только своими заявками; в чужих — только комментарий администратора
const foreignForAdmin = (l) => state.me?.role === "admin" && l.created_by_id !== state.me.id;
const canEdit = (k) => !(k === "admin_comment" && isManager()) && !(k === "manager_comment" && state.me?.role === "admin");

// ------------------------------------------------------------ форматирование
const pad = (n) => String(n).padStart(2, "0");
const parseISO = (s) => (s ? new Date(s.length <= 10 ? s + "T00:00:00" : s) : null);
const fmtDate = (s) => { const d = parseISO(s); return d ? `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()}` : ""; };
const fmtShortDate = (s) => { const d = parseISO(s); return d ? `${pad(d.getDate())}.${pad(d.getMonth() + 1)}` : ""; };
const fmtTime = (s) => { const d = parseISO(s); return d ? `${pad(d.getHours())}:${pad(d.getMinutes())}` : ""; };
const fmtDT = (s) => (s ? `${fmtShortDate(s)} ${fmtTime(s)}` : "");
const isoLocal = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
const isoDay = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const serverNow = () => (state.lastNow ? parseISO(state.lastNow) : new Date());

// ------------------------------------------------------------ вход
function showLogin() { $("#app").classList.add("hidden"); $("#login").classList.remove("hidden"); }
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  try {
    await api("/api/login", { method: "POST", body: { login: f.get("login"), password: f.get("password") } });
    $("#login-err").textContent = "";
    boot();
  } catch (err) { $("#login-err").textContent = err.message; }
});
$("#btn-logout").onclick = async () => { await api("/api/logout", { method: "POST" }); location.reload(); };

async function boot() {
  try { state.me = await api("/api/me"); } catch { return showLogin(); }
  $("#login").classList.add("hidden");
  $("#app").classList.remove("hidden");
  $("#me").textContent = state.me.name;
  document.body.classList.add("role-" + state.me.role);           // роль — для стилей (плюс у банкетных менеджеров)
  paintMe();
  document.body.dataset.tab = $("#tabs .tab.active")?.dataset.tab || "leads";
  // телефон: поиск переезжает в шапку — кружок со значком рядом с фото
  if (matchMedia("(max-width: 760px)").matches) {
    // телефон: ряд без переноса — поиск · статусы · «Сегодня | Месяц» · календарь; раскрытый поиск сдвигает остальное вправо
    $("#q-box").append($("#f-q"));
    const row = document.createElement("div");
    row.className = "f-row2";
    $("#f-status").before(row);
    row.append($("#q-box"), $("#f-status"), $("#f-quick"), $(".period-box"));
  }
  if (["owner", "director"].includes(state.me.role)) $('#tabs [data-tab="leads"]').after($('#tabs [data-tab="team"]'), $('#tabs [data-tab="salary"]'), $('#tabs [data-tab="calls"]'));
  $$(".staff-only").forEach((el) => el.classList.toggle("hidden", !isStaff()));
  $$(".owner-only").forEach((el) => el.classList.toggle("hidden", !isOwner()));
  $$(".dev-only").forEach((el) => el.classList.toggle("hidden", state.me.role !== "owner"));
  $$(".sched-edit").forEach((el) => el.classList.toggle("hidden", !canSchedule()));
  $("#calendar")?.classList.toggle("paint", canSchedule());
  applyView();
  await loadMeta();
  fillFilters();
  if (matchMedia("(max-width: 760px)").matches) $("#f-status").options[0].textContent = "Статусы";   // короче — помещается в ряд
  // по умолчанию — заявки за сегодня
  const today = isoDay(serverNow());
  setPeriod(today, today, "today");
  startNotifications();
  pushRefresh();
  setInterval(() => {
    if (state.editing || $("#tab-leads").classList.contains("hidden")) return;
    // после полуночи «Сегодня» само переходит на новый день
    const d = isoDay(serverNow());
    if ($("#f-quick [data-q=today]").classList.contains("on") && $("#f-from").value !== d) return setPeriod(d, d, "today");
    loadLeads();
  }, 60000);
}

// ------------------------------------------------------------ профиль: кружок с фото и меню (Андрей, 06.12.2026)
function avaHTML(me) {
  return me.avatar ? `<img src="${esc(me.avatar)}" alt="">` : `<span>${esc((me.name || "?").trim().charAt(0).toUpperCase())}</span>`;
}
function paintMe() {
  const me = state.me;
  $("#me-btn").innerHTML = $("#mm-ava").innerHTML = avaHTML(me);
  $("#me-btn").style.background = $("#mm-ava").style.background = me.avatar ? "" : me.color || "#5b4be8";
  $("#mm-name").textContent = me.name;
  $("#mm-role").textContent = ROLE_NAMES[me.role] || "";
  $("#mm-photo-off").classList.toggle("hidden", !me.avatar);
  $("#mm-photo-txt").textContent = me.avatar ? "Изменить фото" : "Добавить фото";   // телефон — медиатека, компьютер — выбор файла
}
$("#me-btn").onclick = (e) => { e.stopPropagation(); $("#me-menu").classList.toggle("hidden"); };
$("#me-menu").addEventListener("click", (e) => e.stopPropagation());
document.addEventListener("click", () => $("#me-menu").classList.add("hidden"));
$("#mm-notify").onclick = () => { $("#me-menu").classList.add("hidden"); $("#btn-notify").click(); };
$("#mm-settings").onclick = () => { $("#me-menu").classList.add("hidden"); $('#tabs [data-tab="settings"]').click(); };
// фото: квадрат 160×160 из середины картинки, JPEG ~15 КБ
$("#mm-photo").onchange = async (e) => {
  const f = e.target.files[0];
  e.target.value = "";
  if (!f) return;
  try {
    const img = await createImageBitmap(f);
    const side = Math.min(img.width, img.height), c = document.createElement("canvas");
    c.width = c.height = 160;
    c.getContext("2d").drawImage(img, (img.width - side) / 2, (img.height - side) / 2, side, side, 0, 0, 160, 160);
    state.me = await api("/api/me", { method: "PATCH", body: { avatar: c.toDataURL("image/jpeg", 0.85) } });
    paintMe();
  } catch (err) { toast("Фото не сохранилось: " + err.message); }
};
$("#mm-photo-off").onclick = async () => { state.me = await api("/api/me", { method: "PATCH", body: { avatar: "" } }); paintMe(); };
// поиск в шапке телефона: нажали — раскрылся, нажали мимо — свернулся (введённое не теряется)
$("#q-box").addEventListener("click", () => { $("#q-box").classList.add("open"); $("#f-q")?.focus(); });
document.addEventListener("click", (e) => { if (!e.target.closest("#q-box")) $("#q-box").classList.remove("open"); });
$("#f-q").addEventListener("input", () => $("#q-box").classList.toggle("has", !!$("#f-q").value));

async function loadMeta() {
  state.meta = await api("/api/meta");
  state.lastNow = state.lastNow || state.meta.now;
  const os = state.meta.on_shift;
  $("#on-shift").textContent = os.length ? "На смене до " + state.meta.shift_change + ": " + os.map((x) => x.name).join(", ") : "Сейчас никого на смене";
}

function fillFilters() {
  const m = state.meta;
  $("#f-status").innerHTML = '<option value="">Все статусы</option>' + m.statuses.map((s) => `<option value="${esc(s)}">${esc(stLabel(s))}</option>`).join("") + (isOwner() ? '<option value="удалена">🗑 Удалённые заявки</option>' : "");
  $("#f-manager").innerHTML = '<option value="">Все менеджеры</option>' + m.managers.filter((x) => x.active).map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
  // фильтр «Источник» — у разработчика и директора: какие заявки пришли из «Яндекс Карт», с сайта и т. д.
  const sg = {};
  for (const s of m.sources) (sg[s.group] ||= []).push(s);
  $("#f-source").innerHTML = '<option value="">Все источники</option><option value="-1">Канал не указан</option>' +
    Object.entries(sg).map(([g, list]) => `<optgroup label="${esc(g)}">${list.map((s) => `<option value="${s.id}">${esc(s.name)}${s.active ? "" : " (скрыт)"}</option>`).join("")}</optgroup>`).join("");
  $("#f-source").classList.toggle("hidden", !["owner", "director"].includes(state.me?.role));
}
const CAL_ICON_BIG = '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><rect x="4" y="5" width="16" height="16" rx="3"/><path d="M16 3v4M8 3v4M4 11h16"/></svg>';
const CAL_ICON = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><rect x="4" y="5" width="16" height="16" rx="3"/><path d="M16 3v4M8 3v4M4 11h16"/></svg>';
// --- период: быстрые кнопки и календарь «нажал первый день — нажал последний»
const MONTHS_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
function setPeriod(from, to, quick = "") {
  $("#f-month").textContent = MONTHS_NOM[serverNow().getMonth()];          // кнопка подписана текущим месяцем
  const qh = $("#f-quick").offsetHeight;                                     // календарик — по высоте подложки
  if (qh) document.documentElement.style.setProperty("--pq-h", qh + "px");
  $("#f-from").value = from || "";
  $("#f-to").value = to || "";
  $$("#f-quick [data-q]").forEach((b) => b.classList.toggle("on", b.dataset.q === quick));
  $("#f-range").innerHTML = CAL_ICON_BIG + (from && !quick ? (to && to !== from ? `${fmtDate(from).slice(0, 5)} – ${fmtDate(to).slice(0, 5)}` : fmtDate(from).slice(0, 5)) : "")  // один день — «02.12»;
  $("#f-range").title = "Выбрать период";
  $("#f-range").classList.toggle("on", !!from && !quick);
  loadLeads();
}
$("#f-quick").addEventListener("click", (e) => {
  const b = e.target.closest("[data-q]");
  if (!b) return;
  const n = serverNow(), today = isoDay(n);
  if (b.dataset.q === "all") return setPeriod("", "", "all");
  if (b.dataset.q === "today") return setPeriod(today, today, "today");
  // месяц — весь текущий месяц целиком (брони на конец месяца тоже видны)
  if (b.dataset.q === "month") return setPeriod(isoDay(new Date(n.getFullYear(), n.getMonth(), 1)), isoDay(new Date(n.getFullYear(), n.getMonth() + 1, 0)), "month");
});
const rng = { month: null, start: null, hover: null, pop: null, onPick: null };
function renderRange() {
  const m = rng.month, today = isoDay(serverNow());
  const start = new Date(m); start.setDate(1 - ((m.getDay() + 6) % 7));
  const a = rng.start, bnd = rng.hover && a ? [a, rng.hover].sort() : null;
  let cells = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"].map((d) => `<span class="dow">${d}</span>`).join("");
  for (let i = 0; i < 42; i++) {
    const d = new Date(start); d.setDate(start.getDate() + i);
    if (i >= 35 && d.getMonth() !== m.getMonth()) break;
    const k = isoDay(d);
    const inR = bnd && k >= bnd[0] && k <= bnd[1];
    cells += `<button type="button" data-d="${k}" class="${d.getMonth() !== m.getMonth() ? "out" : ""} ${k === today ? "today" : ""} ${k === a ? "edge" : ""} ${inR ? "in" : ""}">${d.getDate()}</button>`;
  }
  rng.pop.innerHTML = `<div class="rp-head"><button type="button" class="btn ghost small" data-m="-1">‹</button>
    <b>${MONTHS[m.getMonth()][0].toUpperCase() + MONTHS[m.getMonth()].slice(1)} ${m.getFullYear()}</b>
    <button type="button" class="btn ghost small" data-m="1">›</button></div>
    <div class="rp-grid">${cells}</div>`;
}
// открыть календарь у кнопки btn: окно pop, начальный месяц — по дате from, выбор — в onPick(from, to)
function openRange(btn, pop, from, onPick, single = false) {
  if (!pop.classList.contains("hidden")) return pop.classList.add("hidden");
  const n = serverNow();
  rng.month = from ? parseISO(from) : new Date(n.getFullYear(), n.getMonth(), 1);
  rng.month.setDate(1);
  Object.assign(rng, { start: null, hover: null, pop, onPick, single });
  renderRange();
  pop.classList.remove("hidden");
  // телефон: календарь по ширине экрана, прямо под кнопкой (кнопка узкая — привязка к ней уводила его вправо)
  pop.style.top = innerWidth <= 760 ? Math.round(btn.getBoundingClientRect().bottom + 8) + "px" : "";
}
$("#f-range").onclick = (e) => { e.stopPropagation(); openRange($("#f-range"), $("#f-range-pop"), $("#f-from").value, (a, b) => setPeriod(a, b)); };
addEventListener("scroll", () => { if (innerWidth <= 760) $$(".range-pop").forEach((p) => p.classList.add("hidden")); }, { passive: true });
function bindRangePop(pop) {
  pop.addEventListener("click", (e) => {
    e.stopPropagation();
    const mb = e.target.closest("[data-m]");
    if (mb) { rng.month.setMonth(rng.month.getMonth() + +mb.dataset.m); return renderRange(); }
    const d = e.target.closest("[data-d]")?.dataset.d;
    if (!d) return;
    if (rng.single) { pop.classList.add("hidden"); return rng.onPick(d, d); }   // одна дата — одним нажатием
    if (!rng.start) { rng.start = d; rng.hover = d; return renderRange(); }
    const [from, to] = [rng.start, d].sort();
    pop.classList.add("hidden");
    rng.onPick(from, to);
  });
}
bindRangePop($("#f-range-pop"));
// подсветка диапазона при наведении — только мышью и без перерисовки: на телефоне перерисовка
// под пальцем «съедала» нажатие на вторую дату, и её приходилось нажимать дважды (Андрей, 06.12.2026)
document.addEventListener("pointerover", (e) => {
  const d = e.pointerType === "mouse" && rng.pop && e.target.closest(".range-pop [data-d]")?.dataset.d;
  if (!d || !rng.start || d === rng.hover) return;
  rng.hover = d;
  const [x, y] = [rng.start, d].sort();
  rng.pop.querySelectorAll("[data-d]").forEach((b) => b.classList.toggle("in", b.dataset.d >= x && b.dataset.d <= y));
});
document.addEventListener("click", (e) => { if (!e.target.closest(".period-box")) $$(".range-pop").forEach((p) => p.classList.add("hidden")); });

["#f-q", "#f-manager", "#f-status", "#f-source"].forEach((sel) => {
  let t;
  $(sel).addEventListener("input", () => { clearTimeout(t); t = setTimeout(loadLeads, 300); });
});

// ------------------------------------------------------------ несколько дат праздника
// Одно поле: нажали — открылся календарь, в нём протыкиваем сколько угодно дат.
// Запись: «06.11.2026», «6 или 7.11.2026», «3, 6, 7 или 8.11.2026», «30.11 или 1.12.2026».
const MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"];
function fmtDateList(list) {
  const ds = [...new Set(list)].sort();
  if (!ds.length) return "";
  if (ds.length === 1) return fmtDate(ds[0]);
  const y = (d) => d.slice(0, 4), m = (d) => d.slice(5, 7), day = (d) => String(+d.slice(8, 10));
  const join = (parts) => parts.slice(0, -1).join(", ") + " или " + parts[parts.length - 1];
  const sameYear = ds.every((d) => y(d) === y(ds[0]));
  if (sameYear && ds.every((d) => m(d) === m(ds[0]))) return join(ds.map(day)) + "." + m(ds[0]) + "." + y(ds[0]);
  if (sameYear) return join(ds.map((d) => day(d) + "." + m(d))) + "." + y(ds[0]);
  return join(ds.map((d) => day(d) + "." + m(d) + "." + y(d)));
}
function fmtDates(l) {
  const ds = l.holiday_dates || [];
  return ds.length ? fmtDateList(ds) : l.holiday_text || "";
}
function datesPicker(list) {
  return `<div class="dates" data-dates="${esc(list.join(","))}"><button type="button" class="dates-field">${esc(fmtDateList(list)) || '<span class="muted">Выбрать даты</span>'}</button></div>`;
}
// «Следующий контакт»: выбор нажатием — календарь (один день) и ползунок времени 10:00–22:00 с шагом 30 минут
function ncText(v) {
  if (v === "shift") return 'Следующая смена · <span class="muted">ждём расписание</span>';
  if (!v) return '<span class="muted">Выбрать дату и время</span>';
  const d = v.slice(0, 10), now = serverNow(), tm = new Date(now); tm.setDate(tm.getDate() + 1);
  const word = d === isoDay(now) ? "Сегодня" : d === isoDay(tm) ? "Завтра" : WEEKDAYS_SHORT[parseISO(d).getDay()];
  return `${word}, ${fmtDate(d).slice(0, 5)} · <b>${v.slice(11, 16)}</b>`;
}
// ns — это «Следующий контакт»: внизу кнопка «Следующая смена» (нет расписания — заявка ждёт его в листе ожидания)
function contactPicker(v, next, ns) {
  return `<div class="dates nc" data-time="1" ${ns ? 'data-ns="1"' : ""} data-next="${esc(next || "")}" data-dates="${esc(v && v !== "shift" ? v.slice(0, 10) : "")}"><button type="button" class="dates-field">${ncText(v)}</button><input type="hidden" value="${esc(v)}"></div>`;
}
// одна дата без маски: пустое поле с календариком справа, выбор — нажатием
function datePickOne(v) {
  return `<div class="dates one" data-one="1" data-dates="${esc(v)}"><button type="button" class="dates-field"><span>${v ? fmtDate(v).slice(0, 5) : ""}</span>${CAL_ICON}</button><input type="hidden" value="${esc(v)}"></div>`;
}
function pickedDates(root) {
  const box = root.matches?.(".dates") ? root : root.querySelector(".dates");
  return box && box.dataset.dates ? box.dataset.dates.split(",") : [];
}

let datesPop = null;
function closeDatesPop() {
  if (!datesPop) return;
  const { el, onClose } = datesPop;
  datesPop = null;
  el.remove();
  onClose && onClose();
}
document.addEventListener("mousedown", (e) => {
  if (datesPop && !datesPop.el.contains(e.target) && !datesPop.box.contains(e.target)) closeDatesPop();
}, true);
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && datesPop) { e.preventDefault(); e.stopPropagation(); closeDatesPop(); } }, true);

function openDatesPop(box, onClose) {
  closeDatesPop();
  const timed = !!box.dataset.time, one = !!box.dataset.one, hid = box.querySelector("input[type=hidden]");
  let tmin = timed && hid.value ? Math.round(toMin(hid.value.slice(11, 16)) / 60) * 60 : 900;   // по умолчанию 15:00, шаг — час
  const sel = new Set(pickedDates(box));
  const first = [...sel].sort()[0];
  const base = first ? new Date(first + "T12:00") : serverNow();
  let cur = new Date(base.getFullYear(), base.getMonth(), 1);
  const el = document.createElement("div");
  el.className = "dates-pop";
  (box.closest("dialog") || document.body).appendChild(el);
  datesPop = { el, box, onClose };
  const sync = () => {
    const list = [...sel].sort();
    box.dataset.dates = list.join(",");
    if (one) {
      const v = list[0] || "";
      if (hid.value !== v) { hid.value = v; hid.dispatchEvent(new Event("change", { bubbles: true })); }
      box.querySelector(".dates-field span").textContent = v ? fmtDate(v).slice(0, 5) : "";
      return;
    }
    if (timed) {
      const v = list[0] ? `${list[0]}T${fromMin(tmin)}` : "";
      if (hid.value !== v) { hid.value = v; hid.dispatchEvent(new Event("change", { bubbles: true })); }   // карточка сохранит сама
      box.querySelector(".dates-field").innerHTML = ncText(v);
      return;
    }
    box.querySelector(".dates-field").innerHTML = esc(fmtDateList(list)) || '<span class="muted">Выбрать даты</span>';
  };
  const draw = () => {
    const start = new Date(cur);
    start.setDate(1 - ((cur.getDay() + 6) % 7));
    const today = isoDay(serverNow());
    let cells = "";
    for (let i = 0; i < 42; i++) {
      const d = new Date(start); d.setDate(start.getDate() + i);
      if (i >= 35 && d.getMonth() !== cur.getMonth()) break;
      const k = isoDay(d);
      cells += `<button type="button" data-d="${k}" class="${d.getMonth() !== cur.getMonth() ? "out" : ""} ${sel.has(k) ? "on" : ""} ${k === today ? "today" : ""}">${d.getDate()}</button>`;
    }
    el.innerHTML = `<div class="dp-head"><button type="button" data-nav="-1">‹</button><b>${MONTHS[cur.getMonth()]} ${cur.getFullYear()}</b><button type="button" data-nav="1">›</button></div>
      <div class="dp-grid">${["пн", "вт", "ср", "чт", "пт", "сб", "вс"].map((x) => `<span>${x}</span>`).join("")}${cells}</div>
      ${timed ? `<div class="dp-time"><div class="dp-tlab"><span>Время</span><b>${fromMin(tmin)}</b></div>
        <input type="range" min="${J_OPEN}" max="${J_CLOSE}" step="60" value="${tmin}" list="dp-hours">
        <datalist id="dp-hours">${Array.from({ length: 13 }, (_, i) => `<option value="${J_OPEN + i * 60}"></option>`).join("")}</datalist>
        <div class="dp-tscale">${Array.from({ length: 13 }, (_, i) => `<span>${10 + i}</span>`).join("")}</div>
        <div class="dp-quick">${box.dataset.ns
          ? `<button type="button" data-shift class="${hid.value === "shift" ? "on" : ""}">Следующая смена${box.dataset.next ? ` · ${WEEKDAYS_SHORT[parseISO(box.dataset.next).getDay()]} ${fmtDate(box.dataset.next).slice(0, 5)}` : ""}</button>`
          : '<button type="button" data-plus="0">Сегодня</button><button type="button" data-plus="1">Завтра</button>'}</div></div>`
        : one ? "" : `<div class="dp-sel">${esc(fmtDateList([...sel])) || "Нажимайте на дни, можно несколько"}</div>`}
      <div class="dp-foot"><button type="button" class="btn small ghost" data-clear>Очистить</button><button type="button" class="btn small primary" data-done>Готово</button></div>`;
  };
  const place = () => {
    const r = box.getBoundingClientRect();
    const w = 280, h = el.offsetHeight || 340;
    el.style.left = Math.max(8, Math.min(r.left, innerWidth - w - 8)) + "px";
    el.style.top = (r.bottom + h + 8 > innerHeight ? Math.max(8, r.top - h - 4) : r.bottom + 4) + "px";
  };
  el.addEventListener("mousedown", (e) => { if (!e.target.matches("input[type=range]")) e.preventDefault(); });
  el.addEventListener("input", (e) => {          // ползунок времени
    if (!e.target.matches("input[type=range]")) return;
    tmin = +e.target.value;
    el.querySelector(".dp-tlab b").textContent = fromMin(tmin);
    if (!sel.size) sel.add(isoDay(serverNow()));
    sync();
  });
  el.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.nav) { cur.setMonth(cur.getMonth() + +b.dataset.nav); draw(); place(); return; }
    if ("shift" in b.dataset) {
      // смена в расписании есть — её день, 10:00; нет — «ждём расписание», заявка выйдет в первую смену менеджера
      sel.clear();
      if (box.dataset.next) { sel.add(box.dataset.next); tmin = J_OPEN; sync(); }
      else { hid.value = "shift"; hid.dispatchEvent(new Event("change", { bubbles: true })); box.querySelector(".dates-field").innerHTML = ncText("shift"); }
      closeDatesPop();
      return;
    }
    if (b.dataset.plus) { const d = serverNow(); d.setDate(d.getDate() + +b.dataset.plus); sel.clear(); sel.add(isoDay(d)); sync(); draw(); return; }
    if (b.dataset.d && one) { const was = sel.has(b.dataset.d); sel.clear(); if (!was) sel.add(b.dataset.d); sync(); closeDatesPop(); return; }
    if (b.dataset.d && timed) { const was = sel.has(b.dataset.d); sel.clear(); if (!was) sel.add(b.dataset.d); sync(); draw(); return; }
    if (b.dataset.d) { sel.has(b.dataset.d) ? sel.delete(b.dataset.d) : sel.add(b.dataset.d); sync(); draw(); return; }
    if ("clear" in b.dataset) { sel.clear(); sync(); draw(); return; }
    if ("done" in b.dataset) closeDatesPop();
  });
  draw();
  place();
}
function bindDates(root, onClose) {
  root.querySelectorAll(".dates").forEach((box) => {
    box.querySelector(".dates-field").addEventListener("click", () => (datesPop?.box === box ? closeDatesPop() : openDatesPop(box, onClose)));
  });
}

// ------------------------------------------------------------ таблица заявок
function columns() {
  const m = state.meta;
  const cols = [
    { k: "day_no", t: "№", ro: true, cls: "num" },
    { k: "time", t: "Время", ro: true, show: (l) => `<div class="muted small">${dayWord(l.created_at)}</div>` + fmtTime(l.created_at) + movedNote(l) + (l.late ? '<span class="badge">поздняя</span>' : "") + "" },
    { k: "name", t: "Имя клиента", type: "text" },
    { k: "phone", t: "Телефон", type: "text" },
    { k: "holiday_dates", t: "Желаемая дата праздника", type: "dates", show: (l) => esc(fmtDates(l)) },
    { k: "admin_comment", t: "Комментарий администратора", type: "textarea" },
    { k: "source_id", t: "Канал", type: "source", need: (l) => !l.source_id && !isSite(l), show: channelCell },
    { k: "contact_channel", t: "Связь", type: "select", opts: m.contact_channels },
    { k: "status", t: "Статус", type: "select", opts: m.statuses, show: (l) => statusPill(l.status) },
    { k: "refusal_reason", t: "Причина отказа", type: "select", opts: [...(m.refusal_reasons || []), ...(m.nontarget_reasons || [])] },
    { k: "package", t: "Пакет", type: "select", opts: m.packages, free: true },
    { k: "next_contact_at", t: "Следующий контакт", type: "datetime", show: (l) => (l.next_shift_wait ? "следующая смена" : esc(fmtDT(l.next_contact_at))) },
    { k: "manager_comment", t: "Комментарий банкетного менеджера", type: "textarea" },
    { k: "review", t: "Отзыв", type: "textarea" },
  ];
  if (isStaff()) cols.push({ k: "manager_id", t: "Менеджер", type: "manager", show: (l) => esc(l.manager || "—") });
  cols.forEach((c) => { if (!canEdit(c.k)) c.ro = true; });
  return cols;
}

// Доска и таблица берут один и тот же набор заявок и раскладывают его по одним группам.
// «Новые» и «Нужно действие» видны всегда, за любые дни; период — для «Ждём клиента» и «Закрыты».
// Поиск ищет по всем датам.
async function loadLeads() {
  const p = new URLSearchParams();
  const v = (s) => $(s).value;
  const q = v("#f-q").trim();
  if (v("#f-manager")) p.set("manager_id", v("#f-manager"));
  if (v("#f-status")) p.set("status", v("#f-status"));
  if (v("#f-source")) p.set("source_id", v("#f-source"));
  let data;
  if (q) { p.set("q", q); p.set("limit", "500"); data = await api("/api/leads?" + p); }
  else {
    if (v("#f-from")) p.set("date_from", v("#f-from"));
    if (v("#f-to")) p.set("date_to", v("#f-to"));
    data = await api("/api/board?" + p);
  }
  state.all = data.leads;
  state.counters = {};
  data.leads.forEach((l) => { if (l.flag) state.counters[l.flag] = (state.counters[l.flag] || 0) + 1; });
  state.leads = state.flag ? data.leads.filter((l) => l.flag === state.flag) : data.leads;
  state.byId = new Map(data.leads.map((l) => [l.id, l]));
  state.lastNow = data.now;
  renderCounters();
  if (state.view === "board") return renderBoard();
  renderGrid();
  $("#grid-info").textContent = `Показано ${state.leads.length}`;
}

function renderCounters() {
  const m = state.meta;
  $("#counters").classList.toggle("hidden", isManager());   // банкетным менеджерам счётчики не нужны
  if (isManager()) return;
  $("#counters").innerHTML = m.flag_order.map((f) => {
    const n = state.counters[f] || 0;
    return `<button class="chip ${state.flag === f ? "on" : ""}" data-flag="${f}"><span class="dot" style="background:var(${FLAG_COLORS[f]})"></span>${esc(m.flags[f])} <b>${n}</b></button>`;
  }).join("") + (state.flag ? '<button class="chip" data-flag="">Показать все</button>' : "");
  $$("#counters .chip").forEach((b) => (b.onclick = () => { state.flag = state.flag === b.dataset.flag ? "" : b.dataset.flag; loadLeads(); }));
}

// когда пришла заявка: «Сегодня 08:17», «Вчера 18:40», иначе «27.11 13:10»
function dayWord(iso) {
  const d = iso.slice(0, 10), now = serverNow(), today = isoDay(now);
  const y = new Date(now); y.setDate(y.getDate() - 1);
  return d === today ? "Сегодня" : d === isoDay(y) ? "Вчера" : fmtDate(iso).slice(0, 5);
}
const whenText = (iso) => `${dayWord(iso)} ${fmtTime(iso)}`;

// Один порядок для доски и таблицы: свежие сверху; в «Нужно действие» сверху — «клиент написал ещё раз»
const newestFirst = (a, b) => (a.created_at < b.created_at ? 1 : -1);
const cameAt = (l) => (l.again && l.bumped_at) || l.created_at;      // повторная — по времени нового обращения
// когда с заявкой последний раз работали: отметили действие или что-то поменяли (статус, комментарий…)
const workedAt = (l) => [l.last_action?.at, l.status_at, l.created_at].filter(Boolean).sort().pop() || "";
const byGroup = {
  new: (a, b) => (cameAt(a) < cameAt(b) ? 1 : -1),
  act: (a, b) => (b.again - a.again) || newestFirst(a, b),
  wait: (a, b) => (workedAt(a) < workedAt(b) ? 1 : -1),   // только что отработанная — наверху
  closed: (a, b) => (a.updated_at < b.updated_at ? 1 : -1),
  // брони — по дню внесения предоплаты, свежие наверху (Андрей, 01.12); без даты оплаты — внизу
  booked: (a, b) => (b.prepaid_at || "").localeCompare(a.prepaid_at || "") || (a.updated_at < b.updated_at ? 1 : -1),
};

function renderGrid() {
  const cols = columns();
  $("#grid-head").innerHTML = cols.map((c) => `<th>${esc(c.t)}</th>`).join("");
  const html = [];
  for (const [g, title] of BOARD) {
    const list = state.leads.filter((l) => l.group === g).sort(byGroup[g]);
    if (!list.length) continue;
    const who = isStaff() ? [...new Set(list.map((l) => l.manager).filter(Boolean))].join(", ") : "";
    html.push(`<tr class="day gh-${g}"><td colspan="${cols.length}">${title} · ${list.length} заяв.${who && list.length < 30 ? " · " + esc(who) : ""}</td></tr>`);
    for (const l of list) html.push(rowHTML(l, cols));
  }
  $("#grid-body").innerHTML = html.join("") || `<tr><td colspan="${cols.length}"><div class="cell muted">Заявок нет</div></td></tr>`;
}

function rowClass(l) {
  const rs = { "st-green": "rs-green", "st-yellow": "rs-yellow", "st-new": "rs-purple", "st-red1": "rs-red", "st-red2": "rs-red", "st-red3": "rs-red" }[STATUS_CLASS[l.status]] || "";
  // цвет строки = цвет колонки доски: новая — фиолетовая, нужно действие — жёлтая, отработана — серая
  return [l.flag ? "f-" + l.flag : "", rs, "g-" + (l.group || ""), l.alert ? "alert" : "", l.stale ? "stale" : "", !l.flag && CLOSED.has(l.status) ? "closed" : ""].join(" ");
}

function rowHTML(l, cols = columns()) {
  const cells = cols.map((c) => {
    let inner = c.show ? c.show(l) : esc(l[c.k] ?? "");
    if (c.k === "day_no") inner = esc(l.day_no) + leadBadges(l);
    const need = c.need && c.need(l) ? " need" : "";
    return `<td class="${c.ro ? "ro " : ""}${c.cls || ""}${need}" data-k="${c.k}" ${need ? 'title="Уточните у клиента, откуда он о нас узнал: это нужно для статистики"' : ""}><div class="cell">${inner}</div></td>`;
  });
  return `<tr data-id="${l.id}" class="${rowClass(l)}" title="${esc(state.meta.flags[l.flag] || "")}">${cells.join("")}</tr>`;
}

function updateRow(l) {
  state.byId.set(l.id, l);
  const i = state.leads.findIndex((x) => x.id === l.id);
  if (i >= 0) state.leads[i] = l;
  if (state.view === "board") return renderBoard();
  const tr = $(`#grid-body tr[data-id="${l.id}"]`);
  if (tr) tr.outerHTML = rowHTML(l);
}

$("#grid-body").addEventListener("click", async (e) => {
  const take = e.target.closest("[data-take]");
  if (take) {
    e.stopPropagation();
    const r = await api(`/api/leads/${take.dataset.take}/take`, { method: "POST" });
    updateRow(r.lead);
    refreshCountersSoon();
    return;
  }
  const td = e.target.closest("td");
  const tr = e.target.closest("tr[data-id]");
  if (!td || !tr) return;
  const lead = state.byId.get(+tr.dataset.id);
  // на телефоне строка — карточка-плитка: любое нажатие открывает заявку, правки — внутри
  if (td.dataset.k === "day_no" || isMobile()) return openLead(lead.id);
  const col = columns().find((c) => c.k === td.dataset.k);
  if (!col || col.ro || state.editing) return;
  if (foreignForAdmin(lead) && col.k !== "admin_comment") return toast("Это чужая заявка: можно написать только комментарий администратора");
  startEdit(td, col, lead);
});

let countersTimer;
function refreshCountersSoon() { clearTimeout(countersTimer); countersTimer = setTimeout(loadLeads, 1500); }

function editorFor(col, lead) {
  const v = lead[col.k] ?? "";
  const m = state.meta;
  if (col.type === "textarea") return `<textarea rows="3">${esc(v)}</textarea>`;
  if (col.type === "date") return `<input type="date" value="${esc(v || "")}">`;
  if (col.type === "dates") return datesPicker(v || []);
  if (col.type === "datetime") {
    return `<input type="datetime-local" value="${esc(v ? v.slice(0, 16) : "")}"><div class="quick">
      <button type="button" class="btn small" data-q="2h">+2 часа</button>
      <button type="button" class="btn small" data-q="tom">Завтра 10:00</button>
      <button type="button" class="btn small" data-q="3d">+3 дня</button>
      <button type="button" class="btn small" data-q="clear">Убрать</button></div>`;
  }
  if (col.type === "select") {
    const opts = col.opts.includes(v) || !v ? col.opts : [v, ...col.opts];
    return `<select><option value=""></option>${opts.map((o) => `<option value="${esc(o)}" ${o === v ? "selected" : ""}>${esc(col.k === "status" ? stLabel(o) : o)}</option>`).join("")}</select>`;
  }
  if (col.type === "source") return sourceSelect(v);
  if (col.type === "manager") {
    return `<select>${m.managers.filter((x) => x.active || x.id === v).map((x) => `<option value="${x.id}" ${x.id === v ? "selected" : ""}>${esc(x.name)}</option>`).join("")}</select>`;
  }
  return `<input type="text" value="${esc(v)}">`;
}

const SOURCE_ASK = "ask";
function sourceSelect(v) {
  const groups = {};
  // «Не определено» — только у владельца (у остальных видно, лишь если уже стоит)
  for (const s of state.meta.sources) if ((s.active && (s.name !== "Не определено" || state.me?.role === "owner")) || s.id === v) (groups[s.group] ||= []).push(s);
  return `<select><option value=""></option>${Object.entries(groups).map(([g, list]) =>
    `<optgroup label="${esc(g)}">${list.map((s) => `<option value="${s.id}" ${s.id === v ? "selected" : ""}>${esc(s.name)}</option>`).join("")}</optgroup>`).join("")}</select>`;
}

function startEdit(td, col, lead) {
  state.editing = { td, col, lead };
  td.innerHTML = editorFor(col, lead);
  if (col.type === "dates") {
    const box = td.querySelector(".dates");
    openDatesPop(box, async () => {
      state.editing = null;
      const val = pickedDates(box);
      if (val.join(",") !== (lead.holiday_dates || []).join(",")) {
        try {
          const r = await api(`/api/leads/${lead.id}`, { method: "PATCH", body: { holiday_dates: val } });
          updateRow(r.lead);
          refreshCountersSoon();
          return;
        } catch (err) { toast("Не сохранилось: " + esc(err.message)); }
      }
      updateRow(lead);
    });
    return;
  }
  const input = td.querySelector("input, select, textarea");
  input.focus();
  if (input.select && input.type === "text") input.select();
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    let val = input.value;
    if (col.type === "source" || col.type === "manager") val = val ? +val : null;
    const old = lead[col.k] ?? (col.type === "source" || col.type === "manager" ? null : "");
    state.editing = null;
    if (save && String(val ?? "") !== String(col.type === "datetime" && old ? old.slice(0, 16) : old ?? "")) {
      try {
        const r = await api(`/api/leads/${lead.id}`, { method: "PATCH", body: { [col.k]: val } });
        updateRow(r.lead);
        refreshCountersSoon();
        return;
      } catch (err) { toast("Не сохранилось: " + esc(err.message)); }
    }
    updateRow(lead);
  };
  td.querySelectorAll("[data-q]").forEach((b) => b.addEventListener("mousedown", (e) => {
    e.preventDefault();
    const n = serverNow();
    let d = null;
    if (b.dataset.q === "2h") d = new Date(n.getTime() + 2 * 3600e3);
    if (b.dataset.q === "tom") { d = new Date(n); d.setDate(d.getDate() + 1); d.setHours(10, 0, 0, 0); }
    if (b.dataset.q === "3d") { d = new Date(n); d.setDate(d.getDate() + 3); d.setHours(12, 0, 0, 0); }
    if (d) { d.setMinutes(Math.ceil(d.getMinutes() / 15) * 15, 0, 0); if (d.getHours() < 8) d.setHours(10, 0); if (d.getHours() >= 22) { d.setDate(d.getDate() + 1); d.setHours(10, 0); } }
    input.value = d ? isoLocal(d) : "";
    finish(true);
  }));
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape") finish(false);
    if (e.key === "Enter" && (col.type !== "textarea" || e.ctrlKey || e.metaKey)) { e.preventDefault(); finish(true); }
  });
  if (col.type === "select" || col.type === "source" || col.type === "manager") input.addEventListener("change", () => finish(true));
  input.addEventListener("blur", () => setTimeout(() => finish(true), 120));
}

// ------------------------------------------------------------ карточка заявки
// верх карточки: строки «подпись слева — вкладки во всю ширину»
const TOP_FIELDS = [["contact_channel", "Связь", "contact"]];
// Строка статуса: сначала частые, потом крупно предоплата, через черту — отрицательные.
// «Далеко» и «другое» теперь причины отказа; у старых заявок они видны отдельной вкладкой.
// с клиентом работаем (кроме «покататься» — жёлтые, переносятся на следующую смену менеджера) | больше не работаем
// верхняя группа — с клиентом ещё работаем; нижняя — заявка закрыта (уходит в колонку «Закрыты»)
const STATUS_POS = ["написали, ждём ответа", "информация отправлена", "обсуждаем", "думает", "назначена экскурсия", "Перестал отвечать"];
const REASON_ST = new Set(["отказ", "нецелевой лид"]);
const reasonList = (st) => (st === "нецелевой лид" ? state.meta.nontarget_reasons : state.meta.refusal_reasons) || [];
const STATUS_NEG = ["просто покататься", "отказ", "нецелевой лид"];
const STATUS_TABS = ["не дозвонились", "написали, ждём ответа", "обсуждаем", "информация отправлена", "думает", "назначена экскурсия",
  "просто покататься", "отказ", "Далеко", "нецелевой лид", "Перестал отвечать", "другое"];
// короткие подписи на вкладках, в базе — полные названия статусов
const STATUS_SHORT = { "не дозвонились": "не дозвон.", "информация отправлена": "инфо отправлена", "назначена экскурсия": "экскурсия",
  "просто покататься": "покататься", "нецелевой лид": "нецелевой", "Перестал отвечать": "не отвечает", "написали, ждём ответа": "ждём ответа" };
// одна подпись статуса везде: в карточке, на доске, в таблице, в фильтре (в базе значение прежнее)
const stLabel = (s) => STATUS_SHORT[s] || s || "";
// цвета вкладок статусов считаются при первом открытии карточки: STATUS_CLASS объявлен ниже
// Цвета выбора — из палитры панели (те же, что на компьютере): сиреневый — ждём клиента,
// розовый — отказ/нецелевой, персиковый — покататься, зелёный — оплачено, чёрный — обычный выбор.
const SEL = { wait: ["#d8cff1", "#111114"], bad: ["#f5c6cf", "#111114"], ride: ["#f7dcc4", "#111114"], paid: ["#8fd3a8", "#111114"], pick: ["#111114", "#fff"] };
const statusTabColors = () => ({
  ...Object.fromEntries(STATUS_TABS.map((st) => [st, SEL.wait])),
  "отказ": SEL.bad, "нецелевой лид": SEL.bad, "просто покататься": SEL.ride,
  "бронь оплачена": SEL.paid,
});
// возраст именинника: вкладки 4–20 лет; старое значение вроде «7 лет» показывается отдельной вкладкой
const AGES = Array.from({ length: 17 }, (_, i) => String(i + 4));
const PICK_DEFAULT = "7";
// Пакеты: можно выбрать до трёх программ. Нажатие: выбрать → ×2 → снять.
// В базе строкой «Медиум ×2 + Премиум». Разные пакеты — нужно согласование (в Telegram пометка).
const PKG_MAX = 3;
// Комнаты и шоу: нажатие включает, повторное — снимает; в базе «Монако + Сингапур» (в порядке списка)
const MULTI_SEP = " + ";
// «выберут на месте» — отдельная кнопка после шоу: исключает остальные шоу и считается заполненным
const SHOW_ONSITE = "Выберут на месте";
const multiList = (k) => (k === "booking_room" ? state.meta.rooms || [] : [...(state.meta.shows || []), SHOW_ONSITE]);
const splitMulti = (v) => String(v || "").split("+").map((x) => x.trim()).filter(Boolean);
function multiTabs(k, v) {
  const cur = splitMulti(v), list = [...multiList(k), ...cur.filter((x) => !multiList(k).includes(x))];
  return list.map((x) => {
    const col = TAB_COLORS[x];
    return `<button type="button" class="m-tab ${cur.includes(x) ? "on" : ""} ${col ? "dot" : ""} ${x === SHOW_ONSITE ? "m-onsite" : ""}" data-v="${esc(x)}" ${col ? `style="--c:${col[0]};--cf:${col[1]}"` : ""}>${col ? "<i></i>" : ""}${esc(x)}</button>`;
  }).join("");
}
function setMulti(f, values) {
  const k = f.dataset.k, list = [...multiList(k), ...values.filter((x) => !multiList(k).includes(x))];
  f.querySelector('input[type="hidden"]').value = list.filter((x) => values.includes(x)).join(MULTI_SEP);
  f.querySelector(".multi-tabs").innerHTML = multiTabs(k, f.querySelector('input[type="hidden"]').value);
}
document.addEventListener("click", (e) => {
  const t = e.target.closest(".m-tab"), h = e.target.closest(".hours-box [data-h]");
  if (t) {
    const f = t.closest("[data-k]"), cur = splitMulti(f.querySelector('input[type="hidden"]').value), v = t.dataset.v;
    const next = cur.includes(v) ? cur.filter((x) => x !== v) : v === SHOW_ONSITE ? [v] : [...cur.filter((x) => x !== SHOW_ONSITE), v];
    setMulti(f, next);
    f.dispatchEvent(new Event("change", { bubbles: true }));
  }
  if (h) {
    const f = h.closest("[data-k]"), inp = f.querySelector('input[type="hidden"]');
    const n = Math.max(3, Math.min(12, (+inp.value || 3) + +h.dataset.h));
    inp.value = n; f.querySelector(".hours-val").textContent = n + " ч";
    f.dispatchEvent(new Event("change", { bubbles: true }));
  }
});
const parsePkg = (s) => new Map(String(s || "").split(" + ").map((x) => x.trim()).filter(Boolean).map((x) => { const m = /^(.*?)\s*×\s*(\d+)$/.exec(x); return m ? [m[1], +m[2]] : [x, 1]; }));
const fmtPkg = (map) => [...(state.meta.packages || []), ...[...map.keys()].filter((k) => !(state.meta.packages || []).includes(k))]
  .filter((k) => map.get(k)).map((k) => k + (map.get(k) > 1 ? " ×" + map.get(k) : "")).join(" + ");
function pkgTabs(v) {
  const cur = parsePkg(v);
  const names = [...(state.meta.packages || []), ...[...cur.keys()].filter((k) => !(state.meta.packages || []).includes(k))];
  return names.map((p) => {
    const n = cur.get(p) || 0, col = TAB_COLORS[p] || NEUTRAL;
    return `<button type="button" class="pkg-tab ${n ? "on" : ""}" data-p="${esc(p)}" style="--c:${col[0]};--cf:${col[1]}"><i></i>${esc(p)}<b>${n > 1 ? "×" + n : ""}</b></button>`;
  }).join("");
}
function approveNotice() {
  const d = document.createElement("dialog");
  d.className = "dlg approve-dlg";
  d.innerHTML = `<h3>Требуется согласование</h3><p>Выбраны разные пакеты. Такую бронь нужно согласовать с Татьяной — в Telegram она уйдёт с пометкой «согласовано с Татьяной».</p><div class="actions"><button type="button" class="btn primary">Ок</button></div>`;
  document.body.append(d);
  d.querySelector("button").onclick = () => d.close();
  d.addEventListener("close", () => d.remove());
  d.showModal();
}
document.addEventListener("click", (e) => {
  const t = e.target.closest(".pkg-tab");
  if (!t) return;
  const f = t.closest("[data-k]"), inp = f.querySelector('input[type="hidden"]'), map = parsePkg(inp.value);
  const p = t.dataset.p, n = map.get(p) || 0, total = [...map.values()].reduce((a, b) => a + b, 0);
  const next = n === 0 ? 1 : n === 1 ? 2 : 0;
  if (next > n && total + 1 > PKG_MAX) return toast(`Не больше ${PKG_MAX} программ в одной брони`);
  const wasMixed = map.size > 1;
  if (next) map.set(p, next); else map.delete(p);
  inp.value = fmtPkg(map);
  f.querySelector(".pkg-tabs").innerHTML = pkgTabs(inp.value);
  f.dispatchEvent(new Event("change", { bubbles: true }));
  if (map.size > 1 && (!wasMixed || n === 0)) approveNotice();
});
const PICK_VALUES = { child_age: AGES, kids: Array.from({ length: 40 }, (_, i) => String(i + 1)), adults: Array.from({ length: 40 }, (_, i) => String(i + 1)) };
// вертикальный список для возраста, детей и взрослых
document.addEventListener("click", (e) => {
  const btn = e.target.closest(".pick-btn"), item = e.target.closest(".pick-list button");
  if (item) {
    const f = item.closest("[data-k]"), b = f.querySelector(".pick-btn");
    f.querySelector('input[type="hidden"]').value = item.dataset.v;
    b.textContent = item.dataset.v; b.classList.remove("def");
    f.querySelector(".pick-list").remove();
    f.dispatchEvent(new Event("change", { bubbles: true }));
    return;
  }
  $$(".pick-list").forEach((x) => { if (!btn || x.parentElement !== btn.parentElement) x.remove(); });
  if (!btn) return;
  const f = btn.closest("[data-k]");
  if (f.querySelector(".pick-list")) return f.querySelector(".pick-list").remove();
  const cur = f.querySelector('input[type="hidden"]').value || btn.dataset.def;
  f.insertAdjacentHTML("beforeend", `<div class="pick-list">${(PICK_VALUES[f.dataset.k] || []).map((v) => `<button type="button" data-v="${v}" class="${v === cur ? "on" : ""}">${v}</button>`).join("")}</div>`);
  f.querySelector(".pick-list .on")?.scrollIntoView({ block: "center" });
});
// поля карточки: ключ → [ключ, подпись, вид]. Раскладка по блокам — в openLead
const DETAIL = Object.fromEntries([
  ["name", "Имя клиента", "text"], ["phone", "Телефон", "text"], ["source_id", "Канал, где нас нашли", "source"],
  ["child_age", "Исполняется лет", "pick"], ["kids", "Участников", "pick"], ["adults", "Сопровождающих", "pick"],
  ["package", "Пакет", "package"], ["booking_date", "Дата брони, время, комнаты и пакеты", "bookdate"], ["booking_room", "", "hid"],
  ["booking_hours", "", "hid"], ["booking_time", "", "hid"], ["booking_show", "Шоу, можно несколько", "multi"],
  ["holiday_dates", "Желаемая дата праздника, можно несколько", "dates"], ["next_contact_at", "Следующий контакт", "datetime"],
  ["source_text", "Слова клиента об источнике", "text"],
  ["admin_comment", "Комментарий администратора", "textarea"], ["manager_comment", "Комментарий банкетного менеджера", "textarea"],
  ["review", "Отзыв", "textarea"],
].map((f) => [f[0], f]));
// поля карточки, которые выбираются вкладками; WIDE_TABS занимают всю ширину
const TAB_TYPES = new Set(["statuses", "age", "contact", "reason", "room", "time", "show", "prepaid"]);
const WIDE_TABS = new Set(["age", "room", "contact", "reason", "package", "time", "show"]);

// доп. время брони: ранний заезд и продление, шаг 15 минут
const EXTRA_MIN = [0, 15, 30, 45, 60, 75, 90, 120, 180];
const extraLabel = (m) => (m ? (m % 60 ? (m >= 60 ? `${Math.floor(m / 60)} ч ${m % 60} мин` : `${m} мин`) : `${m / 60} ч`) : "нет");
const extraSelect = (k, label, v) => `<label class="cm-ex" data-k="${k}" data-type="extra"><span>${label}</span><select>${EXTRA_MIN.map((m) => `<option value="${m}" ${+(v || 0) === m ? "selected" : ""}>${extraLabel(m)}</option>`).join("")}</select></label>`;

async function openLead(id) {
  await openLead.flush?.();   // недопечатанное в прошлой карточке сохраняем до того, как её заменить
  await endView();
  const data = await api(`/api/leads/${id}`);
  const l = data.lead;
  startView(l);
  const m = state.meta;
  const sel = (opts, v) => `<select><option value=""></option>${(opts.includes(v) || !v ? opts : [v, ...opts]).map((o) => `<option ${o === v ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
  const field = ([k, t, type]) => {
    const v = l[k] ?? "";
    let input;
    if (type === "textarea") input = `<textarea rows="3" ${canEdit(k) ? "" : 'readonly title="Эту колонку заполняет другая роль"'}>${esc(v)}</textarea>`;
    else if (type === "dates") input = datesPicker(v || []);
    else if (type === "date") input = `<input type="date" value="${esc(v)}">`;
    // число из вертикального списка; пока не выбрано — поле пустое (список при открытии встаёт на 7)
    else if (type === "pick") input = `<input type="hidden" value="${esc(v)}"><button type="button" class="pick-btn ${v ? "" : "def"}" data-def="${PICK_DEFAULT}">${esc(v)}</button>`;
    else if (type === "bookdate") input = `<input type="hidden" value="${esc(v)}"><button type="button" class="book-btn" id="l-bookdate"></button>${cancelBits(l)}`;
    else if (type === "datetime") input = contactPicker(l.next_shift_wait ? "shift" : v ? v.slice(0, 16) : "", data.next_shift, true);
    else if (type === "source") input = sourceSelect(v);
    else if (type === "status") input = sel(m.statuses, v).replace("<select>", `<select class="st-select ${STATUS_CLASS[v] || ""}">`);
    else if (type === "statuses") {
      const o = { colors: statusTabColors(), nodot: true };
      // «бронь оплачена» отдельной кнопкой не показываем: оплату видно по зелёному полю предоплаты.
      // Старые заявки (оплачено, а суммы нет) — скрытая отмеченная кнопка держит статус, в поле — значок «оплачено»
      const paidNoSum = v === "бронь оплачена" && !l.prepaid_amount;
      const pos = paidNoSum ? [...STATUS_POS, "бронь оплачена"] : STATUS_POS;
      const neg = STATUS_NEG.includes(v) || pos.includes(v) || ["новая", "бронь оплачена"].includes(v) ? STATUS_NEG : [...STATUS_NEG, v];
      const pre = (m.prepaid_presets || []).map(String);
      const fmt = Object.fromEntries(pre.map((x) => [x, (+x).toLocaleString("ru-RU") + " ₽"]));
      const pv = l.prepaid_amount ?? "";
      input = `<div class="status-bar"><div class="prepaid-box" data-k="prepaid_amount" data-type="prepaid" title="Бронь с предоплатой: выбор ставит «бронь оплачена»"><span class="pb-paid" title="Бронь оплачена"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M8.5 12.5l2.5 2.5 4.5-5"/></svg></span>${segTabs("l-prepaid", pre, pv, fmt, { other: "сумма, ₽", inline: true, placeholder: "сумма, ₽", inputmode: "numeric" })}</div>
        ${paidDayLocked(l) ? `<div class="pb-date pb-locked" title="День оплаты прошёл — изменить может только руководитель">🔒 ${fmtDayShort(l.prepaid_at)}</div>`
          : `<div class="pb-date" data-k="prepaid_at" data-type="date" title="Дата предоплаты: ставится сама, можно поправить">${datePickOne(l.prepaid_at || "")}</div>`}
        <button type="button" class="pb-mob" title="Предоплата: нажмите — 5 000 ₽; ещё раз — выбрать сумму или снять"></button>
        <span class="st-sep"></span>${segTabs("l-status", pos, pos.includes(v) ? v : "", STATUS_SHORT, o)}
        <span class="st-sep"></span>${segTabs("l-status", neg, neg.includes(v) ? v : "", STATUS_SHORT, o)}</div>`;
    }
    else if (type === "reason") input = segTabs("l-reason", reasonList(l.status), v);
    else if (type === "age") input = segTabs("l-age", AGES, String(v).match(/^\d+$/) ? String(v) : v);
    else if (type === "contact") input = channelTabs(m.contact_channels, v, "l-contact");
    // комнаты, время и длительность выбираются только в журнале; в карточке — показ и скрытые поля
    else if (type === "roomsview") input = `<input type="hidden" value="${esc(v)}"><button type="button" class="book-btn" id="l-bookrooms"></button>`;
    else if (type === "hid") return `<div class="hidden" data-k="${k}" data-type="hid"><input type="hidden" value="${esc(v || (k === "booking_hours" ? 3 : ""))}"></div>`;
    else if (type === "multi") input = `<input type="hidden" value="${esc(v)}"><div class="seg multi-tabs">${multiTabs(k, v)}</div>`;
    else if (type === "hours") input = `<input type="hidden" value="${esc(v || 3)}"><div class="hours-box"><button type="button" class="btn ghost" data-h="-3">−3 ч</button><b class="hours-val">${esc(v || 3)} ч</b><button type="button" class="btn ghost" data-h="3">+3 ч</button></div>`;
    else if (type === "package") input = `<input type="hidden" value="${esc(v)}"><div class="seg pkg-tabs">${pkgTabs(v)}</div>`;
    else if (type === "room") input = segTabs("l-room", m.rooms || [], v, {}, { colors: TAB_COLORS });
    else if (type === "show") input = segTabs("l-show", m.shows || [], v);
    else if (type === "time") input = segTabs("l-time", [], v, {}, { groups: m.booking_times || [], other: "Другое",
      sub: (t) => "–" + fromMin(toMin(t) + 180), range: { min: 600, max: 1140, step: 30, start: 960, len: 180 } });
    else if (type === "prepaid") {
      const pre = (m.prepaid_presets || []).map(String);
      const fmt = Object.fromEntries(pre.map((x) => [x, (+x).toLocaleString("ru-RU") + " ₽"]));
      input = segTabs("l-prepaid", pre, v, fmt, { other: "Другая", placeholder: "Сумма, ₽", inputmode: "numeric" });
    }
    else input = `<input type="text" value="${esc(v)}">`;
    const need = k === "source_id" && !l.source_id ? " need" : "";
    // вкладки внутри <label> не работают, поэтому у них обёртка div
    const tag = TAB_TYPES.has(type) || ["bookdate", "pick", "package", "multi", "hours", "roomsview"].includes(type) ? "div" : "label";
    const cls = (type === "textarea" ? "wide" : TAB_TYPES.has(type) ? "field" + (WIDE_TABS.has(type) ? " wide" : "") : "") + need;
    return `<${tag} class="${cls}" data-k="${k}" data-type="${type}"><span class="f-cap">${esc(t)}${need ? " — уточните у клиента" : ""}</span>${input}</${tag}>`;
  };
  // разработчик и директор переназначают банкетного менеджера прямо в шапке карточки (Андрей, 07.12.2026)
  const canReassign = ["owner", "director"].includes(state.me?.role);
  const mgrHTML = canReassign
    ? `<select id="l-mgr" class="lt-mgr" title="Переназначить менеджера">${l.manager_id ? "" : '<option value="" selected>без менеджера</option>'}${state.meta.managers.filter((x) => x.active || x.id === l.manager_id).map((x) => `<option value="${x.id}" ${x.id === l.manager_id ? "selected" : ""}>${esc(x.name)}</option>`).join("")}</select>`
    : esc(l.manager || "без менеджера");
  $("#l-title").innerHTML = `<span class="lt-no">Заявка №${l.day_no}${l.id !== l.day_no ? `<small class="lt-id" title="Сквозной номер — по нему заявку находит поиск">#${l.id}</small>` : ""}</span><span class="lt-sub ${canReassign ? "has-mgr" : ""}"><span class="lt-when">${whenText(l.created_at)} · </span>${mgrHTML}${l.employee_id ? `<span class="lt-emp"><span class="lt-dot"> · </span>оставил(а): ${esc((state.meta.employees || []).find((x) => x.id === l.employee_id)?.name || "")}</span>` : ""}</span>`;
  if (canReassign) $("#l-mgr").onchange = async (e) => {
    const mid = +e.target.value;
    try {
      const r = await api(`/api/leads/${l.id}`, { method: "PATCH", body: { manager_id: mid } });
      Object.assign(l, r.lead);
      toast(`Заявка передана: ${r.lead.manager}`);
      loadLeads();
    } catch (err) { toast("Не получилось: " + err.message); e.target.value = l.manager_id || ""; }
  };
  const utm = Object.entries(l.utm).filter(([, v]) => v).map(([k, v]) => `utm_${k}=${esc(v)}`).join(" · ");
  $("#l-body").innerHTML = `
    ${repeatNote(l, data.duplicates)}
    ${l.channel !== "manual" ? `<p class="muted small l-srcline">${esc(siteLabel(l.channel))}${(state.meta.site_urls || {})[l.channel] ? " · " + esc(state.meta.site_urls[l.channel]) : ""}${utm ? " · " + utm : ""}</p>` : utm ? `<p class="muted small l-srcline">${utm}</p>` : ""}
    ${l.merged_count ? `<div class="note merged-note">⧉ В эту заявку объединены ${l.merged_count + 1} заявки клиента за сутки — подробности в комментарии администратора и в истории.</div>` : ""}
    <div class="card-top">
      ${field(["status", "Статус", "statuses"])}
      <div class="${REASON_ST.has(l.status) ? "" : "hidden"} ${l.status === "нецелевой лид" ? "nt" : ""}" id="l-refusal">${field(["refusal_reason", "Причина", "reason"])}
        </div>
      <div class="contact-row">${field(["contact_channel", "Связь", "contact"])}
        ${promoBox(l)}</div>
</div>
    <section class="card-main">
      <div class="cm-row cm-2">${["name", "phone"].map((k) => field(DETAIL[k])).join("")}</div>
      <div class="cm-row cm-people">${["child_age", "kids", "adults"].map((k) => field(DETAIL[k])).join("")}</div>
      <div class="cm-pkq-row"><div class="cm-pkq" id="l-pkq"></div><div class="qd-wrap"><button type="button" class="qd-btn" id="l-qd" title="Свободное время на дату">${CAL_ICON}</button><div class="range-pop hidden" id="l-qd-pop"></div></div></div>
      <div class="cm-row cm-book"><div class="cm-bk">${field(DETAIL.booking_date)}${field(DETAIL.booking_room)}${field(DETAIL.booking_hours)}${field(DETAIL.booking_time)}</div><div id="l-calc" class="calc"></div></div>
      <div class="cm-extra ${l.booking_date ? "" : "hidden"}" id="l-extra" title="Комната занята и до начала праздника, и после: панель не даст поставить на это время другой праздник">
        ${extraSelect("extra_before", "Ранний заезд", l.extra_before)}${extraSelect("extra_after", "Продление после", l.extra_after)}</div>
      <div id="l-slots" class="qs hidden"></div>
      ${field(DETAIL.booking_show)}
      <div id="l-bwarn"></div>
    </section>
    <section class="card-more">${["holiday_dates", "next_contact_at"].map((k) => field(DETAIL[k])).join("")}</section>
    <div class="form-grid">${["admin_comment", "manager_comment", "review"].map((k) => field(DETAIL[k])).join("")}</div>
    <section class="card-src">${field(DETAIL.source_id)}</section>
    <p class="err" id="l-err"></p>
    <div class="actions"><span class="muted small" id="l-saved">Изменения сохраняются сами</span></div>
    ${(isStaff() || isManager()) && (l.booking_date || l.booking_room || l.booking_time) ? `<div class="del-booking" id="l-del">
      <button type="button" class="btn danger" id="l-del-1">Удалить бронирование</button></div>` : ""}
    ${isOwner() ? (l.status === "удалена"
      ? `<div class="note del-lead">🗑 Заявка удалена: её не видно в таблице, журнале и сводке. <button type="button" class="btn" id="l-restore">Вернуть заявку</button></div>`
      : `<div class="del-lead" id="l-dellead"><button type="button" class="btn danger" id="l-dellead-1">Удалить заявку</button></div>`) : ""}
    <div id="l-calls"></div>
    <div class="history">${data.history.map(historyLine).join("")}</div>`;
  loadCalls(l.id);
  // бронь: при смене даты, комнаты или времени — проверка правил и серые занятые слоты
  const bval = () => ({ date: $("#l-body [data-k=booking_date] input").value, room: $("#l-body [data-k=booking_room] input").value,
    time: $("#l-body [data-k=booking_time] input").value, hours: +$("#l-body [data-k=booking_hours] input").value || 3, rh: l.booking_room_hours || {}, pk: l.booking_room_packages || {} });
  let bwarn = [];
  const bcheck = async () => {
    const b = bval();
    $("#l-extra")?.classList.toggle("hidden", !(b.date && b.room));
    if (!b.date || !b.room) { bwarn = []; $("#l-bwarn").innerHTML = ""; return; }
    const q = `date=${b.date}&exclude_id=${l.id}&hours=${encodeURIComponent(Object.keys(b.rh).length ? hoursParam(b.rh) : b.hours)}`;
    const ex = `&before=${+($("#l-body [data-k=extra_before] select")?.value || 0)}&after=${+($("#l-body [data-k=extra_after] select")?.value || 0)}`;
    const chk = b.time ? await api(`/api/bookings/check?${q}&room=${encodeURIComponent(b.room)}&time=${encodeURIComponent(b.time)}${ex}`) : { warnings: [] };
    bwarn = chk.warnings;
    $("#l-bwarn").innerHTML = b.time ? `<div class="note">Бронь: ${esc(b.room)}, ${fmtDate(b.date)}, ${esc(b.time)}${toMin(b.time) != null ? "–" + fromMin(toMin(b.time) + b.hours * 60) : ""}${b.hours !== 3 ? ` (${b.hours} ч)` : ""}${l.hold && b.date === l.booking_date ? `<div class="bw ${l.hold.expired ? "red" : "yellow"}">${l.hold.expired ? "⚠ Без предоплаты: сутки прошли " + fmtDate(l.hold.until) + " " + fmtTime(l.hold.until) + " — время могут отдать другому" : "⏳ Без предоплаты: держим до " + fmtDate(l.hold.until) + " " + fmtTime(l.hold.until)}</div>` : ""}${warningsHTML(bwarn) || '<div class="bw ok">✓ Правила соблюдены</div>'}</div>` : "";
  };
  const bookBtn = () => {
    // одно окно: «сб, 28.11.2026 · 10:30–16:30 · Монако 6 ч + Барселона 3 ч»; всё выбирается в журнале
    const b = $("#l-bookdate"), v = bval();
    if (!b) return;
    const hs = Object.values(v.rh), mixed = new Set(hs).size > 1;
    const range = v.time && toMin(v.time) != null ? `${v.time}–${fromMin(toMin(v.time) + v.hours * 60)}${v.hours !== 3 && !mixed ? ` · ${v.hours} ч` : ""}` : v.time;
    const hasPk = Object.keys(v.pk).length > 0;
    const rooms = mixed || hasPk ? splitMulti(v.room).map((k) => k + (mixed ? ` ${v.rh[k] || 3} ч` : "") + (v.pk[k] ? ` · ${v.pk[k]}` : "")).join(MULTI_SEP) : v.room;
    const wish = !v.date && l.package ? ` · пакет из заявки: ${esc(l.package)}` : "";
    b.innerHTML = v.date ? `<span class="bb-ico">${CAL_ICON}</span><span class="bb-date">${WEEKDAYS_SHORT[parseISO(v.date).getDay()]}, ${fmtDate(v.date)}</span><span class="bb-time">${esc(range || "")}</span><span class="bb-rooms">${esc(rooms || "")}</span><span class="bb-edit">Изменить</span>`
      : `<span class="bb-ico">${CAL_ICON}</span><span class="bb-date">Выбрать дату, время и комнату</span>${wish ? `<span class="bb-rooms">${wish.replace(/^ · /, "")}</span>` : ""}`;
    b.classList.toggle("paid", !!v.date && l.status === "бронь оплачена");
    b.classList.toggle("empty", !v.date);
    // шоу выбирают только после того, как выбраны дата и пакет (уже выбранные шоу не прячем)
    const shows = $("#l-body [data-k=booking_show]");
    if (shows) shows.classList.toggle("hidden", !(v.date && (hasPk || l.package)) && !(shows.querySelector("input")?.value));
  };
  bookBtn(); calcRender(l); pkqRender(l);
  // комментарии видны целиком: высота поля — по тексту
  const grow = (ta) => { ta.style.height = "auto"; ta.style.height = ta.scrollHeight + 2 + "px"; };
  $$("#l-body textarea").forEach((ta) => { grow(ta); ta.addEventListener("input", () => grow(ta)); });
  const ro = foreignForAdmin(l);
  if (ro) {   // чужая заявка у администратора: всё только для просмотра, кроме его комментария
    $$("#l-body [data-k]").forEach((lab) => {
      if (lab.dataset.k === "admin_comment") return;
      lab.classList.add("ro-field");
      lab.querySelectorAll("input, select, textarea, button").forEach((x) => { if (x.id !== "l-bookdate") x.disabled = true; });
    });
    $("#l-body").insertAdjacentHTML("afterbegin", '<div class="note ro-note">Заявка другого менеджера: можно только посмотреть и написать комментарий администратора</div>');
  }
  // поля брони в карточке — по заявке с сервера (её меняют журнал и сам сервер: при отказе бронь снимается)
  const syncBooking = (lead) => {
    $("#l-body [data-k=booking_date] input").value = lead.booking_date || "";
    $("#l-body [data-k=booking_room] input").value = lead.booking_room || "";
    $("#l-body [data-k=booking_time] input").value = lead.booking_time || "";
    $("#l-body [data-k=booking_hours] input").value = lead.booking_hours || 3;
  };
  // журнал сохраняет бронь сам — карточке остаётся показать новые значения
  $("#l-free")?.addEventListener("change", async (e) => {
    e.stopPropagation();
    try {
      const r = await api(`/api/leads/${l.id}/free`, { method: "POST", body: { on: e.target.checked } });
      Object.assign(l, r.lead); updateRow(r.lead); e.target.closest(".free-tag").classList.toggle("on", !!r.lead.free);
      toast(r.lead.free ? "Бронь бесплатная: в статистике и зарплате не считается" : "Бронь снова считается как обычная");
    } catch (err) { e.target.checked = !e.target.checked; toast(esc(err.message)); }
  });
  $("#l-cancel")?.addEventListener("click", () => cancelDialog(l, (lead) => { openLead.flush = null; updateRow(lead); openLead(lead.id); }));
  const onBooked = (lead) => {
    Object.assign(l, lead); updateRow(lead);
    syncBooking(lead);
    bookBtn(); bcheck(); calcRender(l); pkqRender(l);
    $("#l-saved").textContent = "✓ Сохранено";
  };
  $("#l-bookdate").onclick = () => ro ? toast("Бронь другого менеджера: переносить её нельзя") : pickBooking(l, bval(), onBooked);
  quickInit(l, ro ? null : onBooked);
  $$("#l-body [data-k=booking_date], #l-body [data-k=booking_room], #l-body [data-k=booking_time], #l-body [data-k=booking_hours], #l-body [data-k=extra_before], #l-body [data-k=extra_after]").forEach((el) => {
    el.addEventListener("change", bcheck);
    el.addEventListener("click", () => setTimeout(bcheck, 0));
  });
  bcheck();
  // --- автосохранение: каждое изменение уходит на сервер сразу, кнопки «Сохранить» нет
  const diff = () => {
    const body = {};
    for (const lab of $$("#l-body [data-k]")) {
      const k = lab.dataset.k;
      const inp = lab.matches("input, select, textarea") ? lab : lab.querySelector("input, select, textarea");
      let v = inp ? inp.value : "";
      if (lab.dataset.type === "source") v = v ? +v : null;
      if (lab.dataset.type === "dates") v = pickedDates(lab);
      if (TAB_TYPES.has(lab.dataset.type)) v = segValue(lab);
      if (k === "status") {
        // отменённый праздник: предоплата осталась в заявке, но статус по ней не возвращаем
        const paid = !l.cancel_kind && segValue($("#l-body [data-k=prepaid_amount]"));
        v = paid ? "бронь оплачена" : (lab.querySelector('input[name="l-status"]:checked')?.value || (l.cancel_kind ? l.status : "новая"));
      }
      let old = l[k] ?? (lab.dataset.type === "source" ? null : "");
      if (lab.dataset.type === "datetime" && old) old = old.slice(0, 16);
      if (k === "next_contact_at" && l.next_shift_wait) old = "shift";
      if (k === "phone") old = l.phone;
      if (String(v ?? "") !== String(old ?? "")) body[k] = v;
    }
    return body;
  };
  let saving = Promise.resolve(), forceBooking = false;
  const save = () => (saving = saving.then(async () => {
    if (ac.signal.aborted || body$.dataset.lead !== String(l.id)) return;   // карточка уже другая
    const body = diff();
    // предоплата: дата — сегодня; сняли предоплату (выбрали статус) — дата тоже снимается
    if (body.prepaid_amount && !l.prepaid_at && !body.prepaid_at) body.prepaid_at = isoDay(serverNow());
    if ("prepaid_amount" in body && !body.prepaid_amount) body.prepaid_at = "";
    // бронь с нарушением правил не сохраняем, пока не нажмут «Всё равно поставить»
    const bk = ["booking_date", "booking_time", "booking_room", "booking_hours", "extra_before", "extra_after"];
    if (bk.some((k) => k in body) && bwarn.some((w) => w.level === "red") && !forceBooking) {
      bk.forEach((k) => delete body[k]);
      $("#l-bwarn .note")?.insertAdjacentHTML("beforeend", $("#l-force") ? "" : '<div class="actions"><button type="button" class="btn danger solid" id="l-force">Всё равно поставить</button></div>');
      const f = $("#l-force");
      if (f) f.onclick = () => { forceBooking = true; save(); };
    }
    if (!Object.keys(body).length) return;
    try {
      const hadBooking = !!l.booking_date;
      const r = await api(`/api/leads/${l.id}`, { method: "PATCH", body });
      const stWas = l.status;
      Object.assign(l, r.lead);
      updateRow(r.lead);
      // статус поставил сервер (по словам в комментарии — «написала в тг», «не берёт трубку») — отмечаем кнопку
      if (!("status" in body) && r.lead.status !== stWas) {
        const rb = $(`#l-body input[name=l-status][value="${CSS.escape(r.lead.status)}"]`);
        if (rb) { rb.checked = true; toast(`Статус: «${stLabel(r.lead.status)}» — по комментарию`); }
      }
      // отказ, нецелевой и т. п. — сервер снимает бронь сам; показываем это, иначе следующее сохранение поставит её обратно
      const released = hadBooking && !r.lead.booking_date && !bk.some((k) => k in body);
      if (released) {
        syncBooking(r.lead); bcheck(); $("#l-del")?.remove();
        toast("Бронь снята: время в журнале освободилось. Вернуть — журнал → «Удалённые»");
        if (!$("#tab-journal").classList.contains("hidden")) renderJournal();
      }
      bookBtn(); calcRender(l); pkqRender(l);
      refreshCountersSoon();
      if ("prepaid_at" in body) {        // дату предоплаты ставит сервер — показываем её в поле
        const box = $("#l-body [data-k=prepaid_at] .dates"), v = r.lead.prepaid_at || "";
        if (box) { box.dataset.dates = v; box.querySelector("input").value = v; box.querySelector(".dates-field span").textContent = v ? fmtDate(v).slice(0, 5) : ""; }
      }
      $("#l-saved").textContent = "✓ Сохранено";
      $("#l-err").textContent = "";
      forceBooking = false;
      if (bk.some((k) => k in body)) { bcheck(); if (!$("#tab-journal").classList.contains("hidden")) renderJournal(); }
    } catch (err) { $("#l-err").textContent = "Не сохранилось: " + err.message; }
  }));
  let typing;
  const body$ = $("#l-body");
  // #l-body один на все карточки: обработчики прошлой карточки снимаем, иначе её автосохранение
  // запишет поля открытой сейчас заявки в прошлую (так «Тест» получил телефон соседней заявки)
  openLead.ac?.abort();
  const ac = (openLead.ac = new AbortController()), sig = { signal: ac.signal };
  body$.dataset.lead = l.id;
  // чужая повторная заявка у менеджера смены: можно отметить действие и написать комментарий, остальное — у её менеджера
  const foreign = isManager() && l.manager_id !== state.me?.id;
  body$.classList.toggle("foreign-ro", foreign);
  if (foreign) body$.querySelectorAll("input, select, textarea, button").forEach((el) => { if (!el.closest("[data-k=manager_comment]")) el.disabled = true; });
  if (foreign) body$.insertAdjacentHTML("afterbegin", `<div class="note foreign-note"><b>🔁 Клиент написал ещё раз. Его ведёт ${esc(l.manager || "другой менеджер")}.</b> Свяжитесь с клиентом и отметьте, что сделали, — заявка уйдёт из «Новых», менеджер у неё не поменяется. Здесь можно только написать комментарий.</div>`);
  openLead.flush = () => { clearTimeout(typing); return save(); };
  body$.addEventListener("change", () => save(), sig);
  body$.addEventListener("input", (e) => {
    if (e.target.matches("textarea, input[type=text], input[type=tel], input[type=range]")) { clearTimeout(typing); typing = setTimeout(save, 700); }
    // своя сумма брони — статусы снимаем сразу, как и при выборе 5 000 / 10 000
    if (e.target.matches(".prepaid-box .seg-other") && e.target.value.trim()) $$('#l-body input[name="l-status"]').forEach((i) => (i.checked = false));
  }, sig);
  body$.addEventListener("click", (e) => {
    const tab = e.target.closest(".seg-tab");
    if (!tab) return;
    setTimeout(() => {
      const bar = $("#l-body .status-bar");
      if (bar && bar.contains(tab)) {
        const inPrepaid = !!tab.closest(".prepaid-box");
        if (inPrepaid && segValue(bar.querySelector(".prepaid-box"))) bar.querySelectorAll('input[name="l-status"]').forEach((i) => (i.checked = false));
        if (!inPrepaid && tab.querySelector("input").checked) {
          bar.querySelectorAll('input[name="l-prepaid"]').forEach((i) => (i.checked = false));
          bar.querySelector(".seg-other-box, .prepaid-box .seg-other")?.classList.add("hidden");
        }
        const st = bar.querySelector('input[name="l-status"]:checked')?.value;
        // отказ и нецелевой — у каждого свой список причин; другой статус — причины нет
        const rf = $("#l-refusal"), was = rf.dataset.st || l.status;
        rf.classList.toggle("hidden", !REASON_ST.has(st));
        if (st !== was) {
          rf.dataset.st = st || "";
          const box = rf.querySelector("[data-k=refusal_reason]");
          box.querySelector(".seg, .seg-group")?.remove();
          box.insertAdjacentHTML("beforeend", segTabs("l-reason", reasonList(st), ""));
        }
      }
      save();
    }, 0);
  }, sig);
  state.flushLead = async () => { clearTimeout(typing); await save(); };
  if (matchMedia("(max-width: 760px)").matches) {
    // телефон (Андрей, 06.12.2026): сайт и utm — в самый низ, под историю; экскурсия — островком под «Следующим контактом»
    $$("#l-body .l-srcline").forEach((p) => body$.append(p));
    const exc = $("#l-body .exc-box"), more = $("#l-body .card-more");
    if (exc && more) { const sec = document.createElement("section"); sec.className = "card-exc"; sec.append(exc); more.after(sec); }
  }
  // предоплата на телефоне — одна кнопка: нажали — 5 000 ₽; ещё раз — колесо суммы (5 000–20 000, шаг 1 000) или «Снять предоплату»
  const pbm = $("#l-body .pb-mob"), pbBox = () => $("#l-body .prepaid-box");
  const PB_OK = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>';
  const paintPb = () => {
    if (!pbm || !pbBox()) return;
    const a = +segValue(pbBox()) || 0;
    pbm.classList.toggle("on", !!a);
    pbm.innerHTML = (a ? PB_OK : "") + (a || 5000).toLocaleString("ru-RU") + " ₽";
  };
  // сняли предоплату — возвращаем статус, который был до брони
  const statusBeforePaid = () => [...data.history].filter((e) => e.field === "status" && e.new === "бронь оплачена").sort((a, b) => (a.at < b.at ? 1 : -1))[0]?.old || "";
  let beforePaid = null;                                  // статус до предоплаты, поставленной в этой карточке
  const setPrepaid = (a) => {
    const box = pbBox(), other = box.querySelector(".seg-other");
    if (a && !segValue(box)) beforePaid = $('#l-body input[name="l-status"]:checked')?.value || "";
    box.querySelectorAll('input[name="l-prepaid"]').forEach((i) => (i.checked = false));
    if (other) other.value = "";
    if (a) {
      const r = box.querySelector(`input[name="l-prepaid"][value="${a}"]`);
      if (r) r.checked = true;
      else { box.querySelector('input[name="l-prepaid"][value="__other__"]').checked = true; other.value = String(a); }
      $$('#l-body input[name="l-status"]').forEach((i) => (i.checked = false));
    } else {
      const prev = beforePaid ?? statusBeforePaid();
      const r = prev && [...$$('#l-body input[name="l-status"]')].find((i) => i.value === prev);
      if (r) r.checked = true;
    }
    paintPb();
    save();
  };
  const openWheel = () => {
    const vals = [];
    for (let x = 5000; x <= 20000; x += 1000) vals.push(x);   // шаг 1 000 ₽ (Андрей, 06.12.2026)
    const cur = +segValue(pbBox()) || 5000, H = 44;
    const idx = vals.reduce((b, x, i) => (Math.abs(x - cur) < Math.abs(vals[b] - cur) ? i : b), 0);
    const back = document.createElement("div");
    back.className = "wheel-back";
    back.innerHTML = `<div class="wheel-sheet"><b class="wheel-title">Предоплата</b>
      <div class="wheel"><i class="wheel-band"></i><div class="wheel-list">${vals.map((x) => `<div class="wheel-it">${x.toLocaleString("ru-RU")} ₽</div>`).join("")}</div></div>
      <div class="wheel-btns"><button type="button" class="btn ghost" data-w="off">Снять предоплату</button><button type="button" class="btn primary" data-w="ok">Готово</button></div></div>`;
    $("#dlg-lead").append(back);
    const list = back.querySelector(".wheel-list"), items = [...list.children];
    const at = () => Math.min(vals.length - 1, Math.max(0, Math.round(list.scrollTop / H)));
    const paint = () => { const i = at(); items.forEach((el, j) => { el.classList.toggle("on", j === i); el.style.opacity = Math.max(0.2, 1 - Math.abs(j - i) * 0.3); }); };
    list.scrollTop = idx * H;
    paint();
    list.addEventListener("scroll", paint, { passive: true });
    list.addEventListener("click", (e) => { const it = e.target.closest(".wheel-it"); if (it) list.scrollTo({ top: items.indexOf(it) * H, behavior: "smooth" }); });
    back.addEventListener("click", (e) => {
      const b = e.target.closest("[data-w]");
      if (e.target === back) return back.remove();          // мимо окна — ничего не меняем
      if (!b) return;
      setPrepaid(b.dataset.w === "ok" ? vals[at()] : "");
      back.remove();
    });
  };
  if (pbm) { paintPb(); pbm.onclick = () => (segValue(pbBox()) ? openWheel() : setPrepaid(5000)); }
  // удаление заявки (тестовой, дубля): первое нажатие спрашивает, второе удаляет; вернуть — фильтр «Удалённые заявки»
  const pv = $("#l-prev");
  if (pv) pv.onclick = (e) => { e.preventDefault(); openLead(+pv.dataset.id); };
  // акции: включили — метка заявки; у экскурсии появляется обязательное «Дата и время», окно выбора открывается сразу
  const excWhen = $("#l-body .exc-when");
  excWhen?.addEventListener("change", () => excWhen.classList.toggle("need", !excWhen.querySelector("input[type=hidden]").value));
  $$("#l-body [data-ptag]").forEach((inp) => inp.onchange = async (e) => {
    const tag = inp.dataset.ptag;
    if (tag === EXC_TAG && excWhen) {
      excWhen.classList.toggle("hidden", !e.target.checked);
      if (e.target.checked && !excWhen.querySelector("input[type=hidden]").value) setTimeout(() => openDatesPop(excWhen.querySelector(".dates")), 0);
    }
    const tags = (l.tags || []).filter((t) => t !== tag).concat(e.target.checked ? [tag] : []);
    try { const r = await api(`/api/leads/${l.id}`, { method: "PATCH", body: { tags: tags.join(",") } }); Object.assign(l, r.lead); updateRow(r.lead); $("#l-saved").textContent = "✓ Сохранено"; }
    catch (err) { $("#l-err").textContent = "Не сохранилось: " + err.message; }
  });
  const dl = $("#l-dellead-1");
  if (dl) dl.onclick = () => {
    $("#l-dellead").innerHTML = `<div class="note">Удалить заявку <b>${esc(l.name || "без имени")} ${esc(l.phone)}</b>? Она пропадёт из таблицы, журнала и сводки. Вернуть можно: фильтр статусов → «Удалённые заявки».
      <div class="actions"><button type="button" class="btn" id="l-dellead-no">Отмена</button><button type="button" class="btn danger solid" id="l-dellead-2">Да, удалить заявку</button></div></div>`;
    $("#l-dellead-no").onclick = () => openLead(l.id);
    $("#l-dellead-2").onclick = async () => {
      try {
        await api(`/api/leads/${l.id}/delete`, { method: "POST" });
        state.flushLead = null;
        $("#dlg-lead").close();
        toast("Заявка удалена. Вернуть — фильтр «Удалённые заявки»");
        loadLeads();
        if (!$("#tab-journal").classList.contains("hidden")) renderJournal();
      } catch (err) { $("#l-err").textContent = err.message; }
    };
  };
  const rs = $("#l-restore");
  if (rs) rs.onclick = async () => {
    try { await api(`/api/leads/${l.id}/restore`, { method: "POST" }); toast("Заявка возвращена"); state.flushLead = null; $("#dlg-lead").close(); loadLeads(); }
    catch (err) { $("#l-err").textContent = err.message; }
  };
  // удаление брони: первое нажатие спрашивает, второе удаляет; бронь уходит в «Удалённые»
  const del1 = $("#l-del-1");
  if (del1) del1.onclick = () => {
    const what = [l.booking_room, l.booking_date && fmtDate(l.booking_date), l.booking_time].filter(Boolean).join(", ");
    $("#l-del").innerHTML = `<div class="note">Удалить бронь <b>${esc(what)}</b>? Она пропадёт из журнала, её можно будет вернуть из «Удалённых».
      <div class="actions"><button type="button" class="btn" id="l-del-no">Отмена</button><button type="button" class="btn danger solid" id="l-del-2">Да, удалить бронь</button></div></div>`;
    $("#l-del-no").onclick = () => openLead(l.id);
    $("#l-del-2").onclick = async () => {
      try {
        const r = await api(`/api/leads/${l.id}/booking/delete`, { method: "POST" });
        updateRow(r.lead);
        $("#dlg-lead").close();
        toast("Бронь удалена. Вернуть — журнал → «Удалённые»");
        if (!$("#tab-journal").classList.contains("hidden")) renderJournal();
      } catch (err) { $("#l-err").textContent = err.message; }
    };
  };
  bindDates($("#l-body"));
  $("#dlg-lead").showModal();
}

// ------------------------------------------------------------ доска заявок
// Четыре колонки слева направо по важности. Карточка сама переезжает: отметил действие — ушла вниз «Ждём клиента».
// «Брони» — оплаченные брони; «Закрыты» (отказ, нецелевой, покататься) спрятаны за кнопкой-архивом в шапке «Брони»
const BOARD = [["new", "Новые"], ["act", "Нужно действие"], ["wait", "Отработаны, ждём клиента"], ["booked", "Брони"], ["later", "Лист ожидания"], ["closed", "Закрыты"]];
let showLater = false;       // лист ожидания: заявки с назначенным следующим контактом
const CLOCK_ICON = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg>';
let showClosed = false;
let lastOpened = "";          // что открыли последним — оно встаёт на место «Броней», рядом с островками
const boardWas = new Map();   // в какой колонке заявка была при прошлой отрисовке
const boardFlash = new Map(); // заявка → когда переехала (для «подмигивания»)
const ARCHIVE_ICON = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="4" rx="1.5"/><path d="M5 8v9.5A2.5 2.5 0 0 0 7.5 20h9a2.5 2.5 0 0 0 2.5-2.5V8"/><path d="M10 12h4"/></svg>';
const boardOpen = new Set();   // раскрытые полоски закрытых заявок
try { state.view = localStorage.getItem("zv-view") || "board"; } catch { state.view = "board"; }
const fmtDur = (s) => (s >= 60 ? `${Math.floor(s / 60)} мин ${s % 60} с` : `${s} с`);
const ACT_SHORT = { call: "Звонок", tg: "Telegram", wa: "WhatsApp", max: "MAX", sms: "СМС" };
// у звонка свои слова для итога
const resultText = (kind, r) => (kind === "call" ? { answered: "поговорили", noanswer: "не дозвонился", waiting: "клиент перезвонит" }[r] : state.meta.action_results[r]) || r;
const actionText = (kind, r) => `${state.meta.action_kinds[kind] || kind} — ${resultText(kind, r)}`;

// по умолчанию у всех доска; переключатель «Доска / Таблица» — у разработчика и у тех, кому он разрешил
const canTable = () => !!state.me && !!state.me.allow_table;
function applyView() {
  if (!canTable()) state.view = "board";
  $("#f-view").classList.toggle("hidden", !canTable());
  $("#tab-leads").classList.toggle("view-board", state.view === "board");
  $$("#f-view [data-v]").forEach((b) => b.classList.toggle("on", b.dataset.v === state.view));
}
$$("#f-view [data-v]").forEach((b) => (b.onclick = () => {
  state.view = b.dataset.v;
  try { localStorage.setItem("zv-view", state.view); } catch {}
  applyView();
  loadLeads();
}));
applyView();

function renderBoard() {
  const by = { new: [], act: [], wait: [], booked: [], later: [], closed: [] };
  // «Брони» — все оплаченные брони выбранного периода, заполненные и нет: по этой колонке считаем брони.
  // Незаполненная бронь дополнительно стоит задачей в «Нужно действие» (или ждёт в листе ожидания).
  state.leads.forEach((l) => {
    if (l.status !== "бронь оплачена") return by[l.group]?.push(l);
    if (l.in_period !== false) by.booked.push(l);
    if (l.group !== "closed") by[l.group]?.push(l);
  });
  for (const g in by) by[g].sort(g === "later" ? (a, b) => ((a.next_contact_at || "") < (b.next_contact_at || "") ? -1 : 1) : byGroup[g]);
  $("#board").classList.toggle("with-closed", showClosed !== showLater);
  $("#board").classList.toggle("with-two", showClosed && showLater);
  const shown = (g) => (g === "closed" ? showClosed : g === "later" ? showLater : true);
  const laterSort = () => by.later.sort((a, b) => ((a.next_contact_at || "") < (b.next_contact_at || "") ? -1 : 1));
  // заявка только что переехала в другую колонку — один раз плавно «подмигнёт»
  const nowMs = Date.now();
  for (const l of state.leads) { const g = l.group; if (boardWas.size && boardWas.has(l.id) && boardWas.get(l.id) !== g) boardFlash.set(l.id, nowMs); boardWas.set(l.id, g); }
  // «Нужно действие» и «Ждём клиента»: сверху — заявки, пришедшие в эту смену (смена — с 22:00 прошлого вечера,
  // как в панели: прошлый менеджер работает до 22:00), ниже, после разделителя, — пришедшие раньше
  const shiftOf = (d) => isoDay(new Date(d.getTime() + 2 * 3600e3));
  const today = shiftOf(serverNow()), isToday = (l) => !!cameAt(l) && shiftOf(parseISO(cameAt(l))) === today;
  const list = (g) => {
    const draw = g === "closed" || g === "booked" ? boardStrip : boardCard, items = by[g];
    if (!items.length) return '<div class="b-list"><p class="b-empty">Пусто</p></div>';
    if (g !== "act" && g !== "wait") return `<div class="b-list">${items.map(draw).join("")}</div>`;
    const now = items.filter(isToday), old = items.filter((l) => !isToday(l));
    return `<div class="b-list">${now.length && old.length ? `<div class="b-sep b-sep-top">Сегодня · ${now.length}</div>` : ""}${now.map(draw).join("")}${
      now.length && old.length ? `<div class="b-sep">Раньше · ${old.length}</div>` : ""}${old.map(draw).join("")}</div>`;
  };
  // у «Брони» шапка разрезана: слева заголовок, справа отдельный островок с кнопкой «Закрыты»
  // перерисовка во время «подмигивания» продолжает его с того же места, а не обрывает
  setTimeout(() => boardFlash.forEach((at, id) => {
    const el = $(`#board [data-id="${id}"], #board [data-strip="${id}"]`), gone = Date.now() - at;
    if (gone > 1400) return boardFlash.delete(id);
    if (el) { el.style.animationDelay = `-${gone}ms`; el.classList.add("b-flash"); }
  }), 0);
  // бронь с назначенным контактом — и в «Брони», и в листе ожидания (добавляем после расчёта «подмигивания»)
  state.leads.forEach((l) => { if (l.waitlist && l.group !== "later") by.later.push(l); });
  laterSort();
  // островки стоят на месте: открыли «Лист ожидания» или «Закрыты» — колонка открывается на месте «Броней»
  // (рядом с островками), а «Брони» сдвигаются левее; доска прокручивается так, чтобы островки не уехали (Андрей, 06.12.2026)
  const opened = [showClosed && "closed", showLater && "later"].filter(Boolean);
  const split = opened.includes(lastOpened) ? lastOpened : opened[opened.length - 1] || "booked";
  const order = ["new", "act", "wait", "booked", ...opened.filter((g) => g !== split), ...(split !== "booked" ? [split] : [])];
  const titles = Object.fromEntries(BOARD), bd = $("#board"), was = bd.querySelector(".b-split");
  const rel = was ? was.offsetLeft - bd.scrollLeft : null;
  bd.innerHTML = order.map((g) => [g, titles[g]]).map(([g, title]) => g === split ? `
    <section class="b-col b-${g} b-split">
      <div class="b-split-top"><h3 class="b-split-title">${title}<b>${by[g].length}</b></h3>
        <div class="b-islands">
          <div class="b-island"><button type="button" class="b-closed-btn ${showClosed ? "on" : ""}" data-closed title="${showClosed ? "Скрыть" : "Показать"} закрытые: отказ, нецелевой, покататься">${ARCHIVE_ICON}<span>${by.closed.length}</span></button></div>
          <div class="b-island"><button type="button" class="b-closed-btn ${showLater ? "on" : ""}" data-later title="${showLater ? "Скрыть" : "Показать"} лист ожидания: назначен следующий контакт">${CLOCK_ICON}<span>${by.later.length}</span></button></div>
        </div></div>
      <div class="b-split-body">${list(g)}</div>
    </section>` : `
    <section class="b-col b-${g}"><h3>${title}<b>${by[g].length}</b></h3>${list(g)}</section>`).join("");
  const now$ = bd.querySelector(".b-split");
  if (rel !== null && now$) bd.scrollLeft = now$.offsetLeft - rel;
}

// мелкая пометка: заявка сама перешла с прошлой смены
const movedNote = (l) => (l.moved_at ? `<div class="moved-note">↪ Перенесена с предыдущей смены${l.moved_from ? " (" + esc(l.moved_from) + ")" : ""}</div>` : "");

// откуда заявка: канал «Как узнали» и сайт, ниже рекламная метка
function boardSource(l) {
  const src = l.source ? l.source.split(" · ").pop() : "";
  const site = isSite(l) ? siteLabel(l.channel) : "";
  const utm = [l.utm?.source, l.utm?.campaign].filter(Boolean).join(" / ");
  const top = [src, site && site !== src ? site : ""].filter(Boolean).join(" · ");
  return `<div class="b-src">${top ? esc(top) : '<span class="b-nosrc">Канал не указан — уточнить</span>'}</div>${utm ? `<div class="b-utm">utm: ${esc(utm)}</div>` : ""}`;
}
const boardLast = (l) => (l.last_action ? `<div class="b-last">✓ ${fmtDT(l.last_action.at)} · ${esc(ACT_SHORT[l.last_action.kind] || "")} · ${esc(resultText(l.last_action.kind, l.last_action.result))}${l.actions_count > 1 ? ` · попыток ${l.actions_count}` : ""}</div>` : "");

// одно уведомление о прошлых обращениях клиента: последнее, сколько всего, что подтянуто, ссылка
const COPIED_NAMES = { name: "имя", contact_channel: "связь", child_age: "возраст", kids: "участники", adults: "сопровождающие", package: "пакет" };
function repeatNote(l, dups) {
  const last = l.prev || dups[0];
  if (!last) return "";
  const more = dups.length > 1 ? ` · всего обращений: ${dups.length}` : "";
  const copied = (l.prev?.copied || []).map((k) => COPIED_NAMES[k]).filter(Boolean);
  return `<div class="note prev-note"><b>🔁 Повторное обращение</b> · ${fmtDate(last.created_at)} · ${esc(last.manager || "—")} · «${esc(stLabel(last.status))}»${more}
    ${copied.length ? `<div class="muted small">Подтянуто из прошлой заявки: ${copied.join(", ")}</div>` : ""}
    <a href="#" id="l-prev" data-id="${last.id}">Открыть прошлую заявку</a></div>`;
}

// дата на карточке: главная — бронь из журнала (день, время, комната, пакет); брони нет — желаемая дата (Андрей, 27.12.2026)
function boardDate(l) {
  if (l.booking_date) return `<div class="b-date">Праздник: ${esc([[fmtDate(l.booking_date), l.booking_time].filter(Boolean).join(", "), l.booking_room, l.package].filter(Boolean).join(" · "))}</div>`;
  return l.holiday_dates?.length ? `<div class="b-date b-wish">Желаемая дата: ${esc(l.holiday_dates.map((d) => fmtDate(d)).join(", "))}</div>` : "";
}

function boardCard(l) {
  const paid = l.status === "бронь оплачена";
  return `<article class="b-card ${l.alert ? "b-alert" : ""} ${paid ? "b-paid" : ""} ${l.again ? "b-repeat" : ""} ${l.tint ? "b-tinted" : ""}" data-id="${l.id}" ${l.tint ? `style="--tint:${l.tint}"` : ""}>
    <div class="b-top"><strong>${esc(l.name || "Без имени")}</strong><span>${whenText(cameAt(l))}${isStaff() && l.manager ? `<em>${esc(l.manager)}</em>` : ""}</span></div>
    <div class="b-phone">${esc(l.phone)}</div>
    ${movedNote(l)}
    ${l.again ? `<div class="b-again">🔁 Повторное обращение${l.manager_id !== state.me?.id && l.manager ? ` · ведёт ${esc(l.manager)}` : ""} · ${l.merged_count + 1}-е</div>` : ""}
    ${boardSource(l)}
    ${boardDate(l)}
    <div class="b-tags"><span class="b-st ${STATUS_CLASS[l.status] || ""}">${esc(stLabel(l.status))}</span>${l.next_contact_at ? `<span class="b-next">Связаться ${fmtDT(l.next_contact_at)}</span>` : l.next_shift_wait ? '<span class="b-next">Связаться в следующую смену</span>' : ""}</div>
    ${paid && l.booking_missing?.length ? `<div class="b-missing">Дозаполнить: ${esc(l.booking_missing.join(", "))}</div>` : ""}
    ${boardLast(l)}
  </article>`;
}

// закрытые — тонкие полоски; по нажатию раскрываются вниз, сдвигая соседние
function boardStrip(l) {
  const open = boardOpen.has(l.id);
  const book = l.booking_date ? `Бронь ${fmtDate(l.booking_date).slice(0, 5)}${l.booking_time ? " " + l.booking_time : ""}${l.booking_room ? ", " + l.booking_room : ""}` : "";
  return `<article class="b-strip ${open ? "open" : ""} ${l.status === "бронь оплачена" ? "b-paid" : ""} ${l.again ? "b-repeat" : ""} ${l.tint ? "b-tinted" : ""}" data-strip="${l.id}" ${l.tint ? `style="--tint:${l.tint}"` : ""}>
    <div class="b-strip-head"><span class="b-dot ${STATUS_CLASS[l.status] || ""}"></span><strong>${esc(l.name || l.phone)}${l.booking_missing?.length ? ` <em class="b-fill" title="Дозаполнить: ${esc(l.booking_missing.join(", "))}">!</em>` : ""}</strong><span>${l.status === "бронь оплачена" && l.prepaid_at ? "оплачено " + fmtDate(l.prepaid_at).slice(0, 5) : esc(stLabel(l.status))}</span></div>
    ${open ? `<div class="b-strip-body">
      <div>${esc(l.phone)}${l.manager ? ` · ${esc(l.manager)}` : ""}</div>
      ${book ? `<div>${esc(book)}${l.package ? " · " + esc(l.package) : ""}</div>` : ""}
      ${l.booking_missing?.length ? `<div class="b-missing">Дозаполнить: ${esc(l.booking_missing.join(", "))}</div>` : ""}
      ${l.refusal_reason ? `<div>Причина: ${esc(l.refusal_reason)}${l.refusal_note ? " — " + esc(l.refusal_note) : ""}</div>` : ""}
      ${l.manager_comment ? `<div class="b-note">${esc(l.manager_comment)}</div>` : ""}
      <button type="button" class="btn small" data-open="${l.id}">Открыть карточку</button></div>` : ""}
  </article>`;
}

$("#board").addEventListener("click", (e) => {
  const act = e.target.closest("[data-act]"), open = e.target.closest("[data-open]"), strip = e.target.closest("[data-strip]"), card = e.target.closest(".b-card");
  if (e.target.closest("[data-closed]")) { showClosed = !showClosed; lastOpened = showClosed ? "closed" : showLater ? "later" : ""; return renderBoard(); }
  if (e.target.closest("[data-later]")) { showLater = !showLater; lastOpened = showLater ? "later" : showClosed ? "closed" : ""; return renderBoard(); }
  // нажали на заявку в любой колонке, кроме «Закрыты», — закрытые снова прячутся
  if ((showClosed || showLater) && (strip || card || open) && !e.target.closest(".b-closed, .b-later")) { showClosed = showLater = false; renderBoard(); }
  if (act) return askAction(state.byId.get(+act.dataset.act));
  if (open) return openLead(+open.dataset.open);
  if (strip) { const id = +strip.dataset.strip; boardOpen.has(id) ? boardOpen.delete(id) : boardOpen.add(id); return renderBoard(); }
  if (card) openLead(+card.dataset.id);
});

// --- отметка действия: два нажатия — что сделал и что получилось
function askAction(l, auto = false) {
  const m = state.meta, pick = { kind: "", result: "" };
  $("#a-who").textContent = `${l.name || "Без имени"} · ${l.phone}`;
  $("#a-err").textContent = "";
  $("#a-skip").classList.toggle("hidden", !auto);
  const draw = () => {
    $("#a-kind").innerHTML = Object.keys(m.action_kinds).map((k) => `<button type="button" class="act-btn ${pick.kind === k ? "on" : ""}" data-kind="${k}">${esc(m.action_kinds[k])}</button>`).join("");
    $("#a-result").innerHTML = Object.keys(m.action_results).map((r) => `<button type="button" class="act-btn ${pick.result === r ? "on" : ""}" data-result="${r}" ${pick.kind ? "" : "disabled"}>${esc(resultText(pick.kind, r))}</button>`).join("");
  };
  draw();
  $("#dlg-action").onclick = async (e) => {
    const d = e.currentTarget, r = d.getBoundingClientRect();
    if (e.target === d && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) { d.close(); return loadLeads(); }
    if (e.target.id === "a-skip") { d.close(); return loadLeads(); }
    const b = e.target.closest(".act-btn");
    if (!b) return;
    if (b.dataset.kind) pick.kind = b.dataset.kind;
    if (b.dataset.result) pick.result = b.dataset.result;
    draw();
    if (!pick.kind || !pick.result) return;
    try {
      await api(`/api/leads/${l.id}/action`, { method: "POST", body: pick });
      if (viewing && viewing.id === l.id) viewing.acted = true;
      d.close();
      toast("Отмечено: " + esc(actionText(pick.kind, pick.result)));
      loadLeads();
    } catch (err) { $("#a-err").textContent = err.message; }
  };
  $("#dlg-action").showModal();
}

// --- время работы с карточкой: считаем только пока вкладка на экране, при закрытии пишем в историю
let viewing = null;
// ---- цвет карточки: палитра как в Google Таблицах; красится правая треть карточки на доске ----
const TINTS = [
  ["#000000", "#434343", "#666666", "#999999", "#b7b7b7", "#cccccc", "#d9d9d9", "#efefef", "#f3f3f3", "#ffffff"],
  ["#980000", "#ff0000", "#ff9900", "#ffff00", "#00ff00", "#00ffff", "#4a86e8", "#0000ff", "#9900ff", "#ff00ff"],
  ["#e6b8af", "#f4cccc", "#fce5cd", "#fff2cc", "#d9ead3", "#d0e0e3", "#c9daf8", "#cfe2f3", "#d9d2e9", "#ead1dc"],
  ["#dd7e6b", "#ea9999", "#f9cb9c", "#ffe599", "#b6d7a8", "#a2c4c9", "#a4c2f4", "#9fc5e8", "#b4a7d6", "#d5a6bd"],
  ["#cc4125", "#e06666", "#f6b26b", "#ffd966", "#93c47d", "#76a5af", "#6d9eeb", "#6fa8dc", "#8e7cc3", "#c27ba0"],
];
function openTintPop(l) {
  document.querySelector(".tint-pop")?.remove();
  const btn = $("#l-tint"), r = btn.getBoundingClientRect(), pop = document.createElement("div");
  pop.className = "tint-pop";
  pop.innerHTML = `<button type="button" class="tint-reset" data-tint="">Сбросить цвет</button>
    <div class="tint-grid">${TINTS.flat().map((c) => `<button type="button" data-tint="${c}" class="${l.tint === c ? "on" : ""}" style="--c:${c}" title="${c}"></button>`).join("")}</div>`;
  $("#dlg-lead").appendChild(pop);
  pop.style.top = r.bottom - $("#dlg-lead").getBoundingClientRect().top + 6 + "px";
  pop.style.left = Math.max(8, r.left - $("#dlg-lead").getBoundingClientRect().left - 120) + "px";
  pop.onclick = async (e) => {
    const b = e.target.closest("[data-tint]");
    if (!b) return;
    pop.remove();
    try {
      const res = await api(`/api/leads/${l.id}`, { method: "PATCH", body: { tint: b.dataset.tint } });
      Object.assign(l, res.lead); updateRow(res.lead); paintTintBtn(l);
    } catch (err) { toast(err.message); }
  };
  setTimeout(() => document.addEventListener("pointerdown", function off(e) { if (!pop.contains(e.target) && e.target !== btn) { pop.remove(); document.removeEventListener("pointerdown", off); } }), 0);
}
const paintTintBtn = (l) => $("#l-tint").style.setProperty("--c", l.tint || "transparent");

function startView(l) {
  viewing = { id: l.id, ms: 0, from: document.hidden ? 0 : Date.now(), acted: false, can: !foreignForAdmin(l) && l.status !== "удалена" };
  $("#l-act").classList.toggle("hidden", !viewing.can);
  $("#l-act").onclick = () => askAction(l);
  $("#l-tint").classList.toggle("hidden", !viewing.can);
  $("#l-tint").onclick = () => openTintPop(l);
  paintTintBtn(l);
}
document.addEventListener("visibilitychange", () => {
  if (!viewing) return;
  if (document.hidden && viewing.from) { viewing.ms += Date.now() - viewing.from; viewing.from = 0; }
  else if (!document.hidden && !viewing.from) viewing.from = Date.now();
});
async function endView() {
  const v = viewing;
  if (!v) return null;
  viewing = null;
  v.sec = Math.round((v.ms + (v.from ? Date.now() - v.from : 0)) / 1000);
  if (v.sec >= 5) await api(`/api/leads/${v.id}/view`, { method: "POST", body: { seconds: v.sec } }).catch(() => {});
  return v;
}

// ------------------------------------------------------------ новая заявка
// Вкладки вместо выпадающего списка: «Куда писать» в новой заявке, «Пакет» в карточке.
// В базу уходит то же значение, что и раньше («МАКС», «звонок»…), меняется только подпись на кнопке.
const CHANNEL_TABS = ["Telegram", "МАКС", "WhatsApp", "звонок"];
// Цвет статуса: зелёный — оплачено, жёлтый — ждём клиента, красные — закрыто (нецелевой ярче всех)
const STATUS_CLASS = {
  "бронь оплачена": "st-green",
  "не дозвонились": "st-yellow", "написали, ждём ответа": "st-yellow", "обсуждаем": "st-yellow", "информация отправлена": "st-yellow", "думает": "st-yellow", "назначена экскурсия": "st-yellow",
  "отказ": "st-red1", "Далеко": "st-red1", "другое": "st-red1", "Перестал отвечать": "st-yellow", "нецелевой лид": "st-red3",
  "новая": "st-new", "просто покататься": "st-grey", "удалена": "st-grey",
};
// откуда заявка. С сайта без рекламной метки — наверху название сайта и ссылка;
// с меткой (Директ, 2ГИС…) — наверху канал, ниже сайт. Слово «Сайт» дважды не пишем.
const siteLabel = (ch) => (state.meta.sites || {})[ch] || ch;
const isSite = (l) => l.channel && l.channel !== "manual";
function channelCell(l) {
  const src = l.source_id ? (state.meta.sources.find((s) => s.id === l.source_id)?.name || l.source) : "";
  const url = (state.meta.site_urls || {})[l.channel];
  const link = url ? `<a class="site-link" href="https://${esc(url)}" target="_blank" rel="noopener">${esc(url)}</a>` : "";
  const utm = [l.utm.source, l.utm.medium, l.utm.campaign].filter(Boolean).join(" / ");
  const form = l.source_text && l.source_text !== l.channel ? `<div class="muted small">${esc(l.source_text)}</div>` : "";
  if (!isSite(l)) return (src ? esc(src) : '<span class="need-text">Уточните канал</span>') + form;
  const top = !src || src === "Сайт" ? `<b>${esc(siteLabel(l.channel))}</b>` : `${esc(src)}<div class="site-line">${esc(siteLabel(l.channel))}</div>`;
  return `${top}${link ? `<div>${link}</div>` : ""}${form}${utm ? `<div class="muted small">utm: ${esc(utm)}</div>` : ""}`;
}
// значки у номера: ⧉N — влились повторные заявки, 🎁 — просил экскурсию, 🔁 — клиент уже обращался раньше
// Бронь без предоплаты: сутки держим (⏳), потом срок вышел (⚠) — время можно отдать тому, кто оплатит
function holdBadge(h, small = false) {
  if (!h) return "";
  const until = `${fmtDate(h.until)} ${fmtTime(h.until)}`;
  return h.expired
    ? `<div class="${small ? "lb hold-lb expired" : "j-badge expired"}" title="Без предоплаты, срок вышел ${until}: время можно отдать другому">⚠${small ? "" : " без предоплаты · срок вышел"}</div>`
    : `<div class="${small ? "lb hold-lb" : "j-badge"}" title="Без предоплаты: держим до ${until}">⏳${small ? "" : ` без предоплаты · ещё ${h.left_hours} ч`}</div>`;
}
function leadBadges(l) {
  const b = [];
  if (l.hold) b.push(holdBadge(l.hold, true));
  if (l.merged_count) b.push(`<span class="lb" title="Клиент оставил ещё ${l.merged_count} заявк. за сутки — объединены в эту">⧉${l.merged_count + 1}</span>`);
  if ((l.tags || []).includes("экскурсия")) b.push('<span class="lb" title="Просил экскурсию — назначается отдельно">🎁</span>');
  if (l.prev) b.push(`<span class="lb" title="Уже обращался ${fmtDate(l.prev.created_at)}${l.prev.manager ? " у " + esc(l.prev.manager) : ""}: ${esc(l.prev.status)}">🔁</span>`);
  return b.length ? `<div class="lbs">${b.join("")}</div>` : "";
}
const statusPill = (v) => (v ? `<span class="st ${STATUS_CLASS[v] || ""}">${esc(stLabel(v))}</span>` : "");
const CHANNEL_LABELS = { "МАКС": "MAX", "звонок": "Телефон" };
// значки каналов связи — на телефоне вместо подписей: цветной круг и белый знак внутри
const ic = (d, w = 1.9) => `<svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="${w}" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
const CHANNEL_ICONS = {
  "Telegram": '<svg viewBox="0 0 24 24" width="26" height="26"><path fill="currentColor" d="M20.6 4.3 2.9 11.1c-1.2.5-1.2 1.2-.2 1.5l4.5 1.4 1.7 5.3c.2.6.4.8.9.8.4 0 .6-.2.9-.5l2.2-2.1 4.6 3.4c.8.5 1.4.2 1.6-.8l3-14c.3-1.2-.4-1.8-1.5-1.3zM9.6 14l8.2-7.4c.4-.3-.1-.5-.6-.2l-10 6.3"/></svg>',
  "МАКС": '<img src="/static/max-icon.png" alt="MAX" class="ch-img">',   // значок прислал Андрей
  "WhatsApp": '<svg viewBox="0 0 24 24" width="26" height="26"><path fill="none" stroke="currentColor" stroke-width="1.9" d="M2.6 21.4l1.5-4.6A9.6 9.6 0 1 1 7.3 20z"/><path fill="currentColor" d="M8.3 6.9c.3-.4.9-.4 1.1 0l1.1 1.9c.2.4.1.8-.1 1.1l-.6.6c.7 1.5 1.9 2.7 3.4 3.4l.6-.6c.3-.3.8-.4 1.1-.1l1.9 1.1c.4.2.4.8 0 1.1l-.8.9c-.5.5-1.2.6-1.9.4-2.8-1-5.1-3.3-6.1-6.1-.2-.7-.1-1.4.4-1.9z"/></svg>',
  "звонок": '<svg viewBox="0 0 24 24" width="26" height="26"><path fill="currentColor" d="M6.6 10.8a15.1 15.1 0 0 0 6.6 6.6l2.2-2.2c.3-.3.7-.4 1-.2 1.1.4 2.3.6 3.6.6.6 0 1 .4 1 1V20c0 .6-.4 1-1 1A17 17 0 0 1 3 4c0-.6.4-1 1-1h3.5c.6 0 1 .4 1 1 0 1.3.2 2.5.6 3.6.1.3 0 .7-.2 1z"/></svg>',
  "СМС": '<svg viewBox="0 0 24 24" width="28" height="28"><text x="12" y="15.5" font-size="8.5" font-weight="800" text-anchor="middle" fill="currentColor" font-family="sans-serif">SMS</text></svg>',
};
// Цвета вкладок: [фон выбранной вкладки, цвет текста на нём]. Невыбранная вкладка показывает цвет точкой.
// Значения без цвета (Мини, СМС) выбираются нейтральным серым.
const NEUTRAL = ["#111114", "#fff"];
const TAB_COLORS = {
  "Telegram": ["#229ED9", "#fff"], "МАКС": ["#7B4DFF", "#fff"], "WhatsApp": ["#25D366", "#fff"],
  "звонок": ["#1E7B3C", "#fff"], "СМС": NEUTRAL,
  "Мини": NEUTRAL, "Стандарт": ["#F4B4B7", "#5a1015"], "Медиум": ["#EE6A72", "#fff"], "Премиум": ["#E8232F", "#fff"],
  "Монако": ["#F29AA6", "#4a0d18"], "Сингапур": ["#A6BDF5", "#0e2a6b"], "Барселона": ["#F2D98A", "#3a2a00"],
};
// opts.groups: [{group, times}] — вкладки группами с подписью (Утро / Обед / Вечер).
// opts.multi: можно выбрать несколько, значение — «Telegram + WhatsApp».
// opts.other: вкладка «Другое» с полем для ручного ввода; значение вне списка открывает её сразу.
function segTabs(name, values, current = "", labels = {}, opts = {}) {
  current = current == null ? "" : String(current);
  const groups = opts.groups || [{ group: "", times: values }];
  const all = groups.flatMap((g) => g.times.map(String));
  const picked = opts.multi ? splitMulti(current) : [current];
  if (opts.multi) current = "";
  const custom = current && !all.includes(current);
  const tab = (c) => {
    const col = opts.colors && opts.colors[c];
    const st = col ? ` style="--c:${col[0]};--cf:${col[1]}"` : "";
    const dot = col && col !== NEUTRAL && !opts.nodot ? " dot" : "";
    const sub = opts.sub ? `<small>${esc(opts.sub(c))}</small>` : "";
    const ico = opts.icons && opts.icons[c] ? `<i class="ch-ico">${opts.icons[c]}</i>` : "";
    return `<label class="seg-tab${col ? " colored" : ""}${dot}${ico ? " has-ico" : ""}"${st} title="${esc(labels[c] || c)}"><input type="${opts.multi ? "checkbox" : "radio"}" name="${esc(name)}" value="${esc(c)}" ${picked.includes(c) ? "checked" : ""}><span>${ico}<em class="ch-txt">${esc(labels[c] || c)}</em>${sub}</span></label>`;
  };
  const box = (list) => `<div class="seg" role="${opts.multi ? "group" : "radiogroup"}">${list.join("")}</div>`;
  let extra = [];
  if (opts.other && opts.inline) extra.push(`<label class="seg-tab inl"><input type="radio" name="${esc(name)}" value="__other__" ${custom ? "checked" : ""}><span>${esc(opts.other)}</span><input type="text" class="seg-other inl-input" value="${esc(custom ? current : "")}" placeholder="${esc(opts.placeholder || "")}" ${opts.inputmode ? `inputmode="${opts.inputmode}"` : ""}></label>`);
  else if (opts.other) extra.push(`<label class="seg-tab"><input type="radio" name="${esc(name)}" value="__other__" ${custom ? "checked" : ""}><span>${esc(opts.other)}</span></label>`);
  else if (custom) extra.push(tab(current)); // старое значение вне списка не теряем
  const parts = groups.map((g, i) => {
    const tabs = g.times.map(String).map(tab).concat(!opts.groups && i === groups.length - 1 ? extra : []);
    return g.group ? `<div class="seg-group"><span class="seg-cap">${esc(g.group)}</span>${box(tabs)}</div>` : box(tabs);
  });
  if (opts.groups && extra.length) parts.push(`<div class="seg-group"><span class="seg-cap">&nbsp;</span>${box(extra)}</div>`);
  let input = opts.other && !opts.inline ? `<input type="text" class="seg-other ${custom ? "" : "hidden"}" value="${esc(custom ? current : "")}" placeholder="${esc(opts.placeholder || "Вписать вручную")}" ${opts.inputmode ? `inputmode="${opts.inputmode}"` : ""}>` : "";
  if (opts.range) { // ползунок времени: значение в минутах, подпись «15:15–18:15»
    const r = opts.range, v = custom && toMin(current) != null ? toMin(current) : r.start;
    input = `<span class="seg-other-box ${custom ? "" : "hidden"}"><input type="range" class="seg-other" min="${r.min}" max="${r.max}" step="${r.step}" value="${v}"><b class="seg-range-label">${fromMin(v)}–${fromMin(v + r.len)}</b></span>`;
  }
  return `<div class="seg-wrap">${parts.join("")}${input}</div>`;
}
// Способов связи можно отметить несколько: нажатие включает, повторное — снимает (Андрей, 25.12.2026)
function channelTabs(list, current = "", name = "contact_channel") {
  const ordered = [...CHANNEL_TABS.filter((c) => list.includes(c)), ...list.filter((c) => !CHANNEL_TABS.includes(c))];
  ordered.push(...splitMulti(current).filter((c) => !ordered.includes(c)));   // старое значение вне списка не теряем
  return segTabs(name, ordered, current, CHANNEL_LABELS, { colors: TAB_COLORS, icons: CHANNEL_ICONS, multi: true });
}
function segValue(root) {
  const many = [...root.querySelectorAll('.seg input[type="checkbox"]:checked')];
  if (many.length) return many.map((i) => i.value).join(MULTI_SEP);
  const v = root.querySelector(".seg input:checked")?.value || "";
  const other = root.querySelector(".seg-other");
  if (v === "__other__" && other?.type === "range") return fromMin(+other.value);
  return v === "__other__" ? (other?.value || "").trim() : v;
}
// повторное нажатие на выбранную вкладку снимает выбор
document.addEventListener("pointerdown", (e) => {
  const inp = e.target.closest?.(".seg-tab")?.querySelector('input[type="radio"]');   // галочки снимаются сами
  if (inp) inp.dataset.was = inp.checked ? "1" : "";
}, true);
document.addEventListener("click", (e) => {
  const inp = e.target.closest?.(".seg-tab input");
  if (inp && inp.dataset.was === "1") { inp.checked = false; inp.dataset.was = ""; }
}, true);
// «Другое»: поле ручного ввода видно, только пока выбрана эта вкладка
document.addEventListener("click", (e) => {
  const wrap = e.target.closest?.(".seg-wrap");
  const other = wrap?.querySelector(".seg-other");
  if (!other || !e.target.closest(".seg-tab")) return;
  const on = wrap.querySelector('input[value="__other__"]')?.checked;
  (other.closest(".seg-other-box") || other).classList.toggle("hidden", !on);
  if (on && e.target.matches("input")) other.focus();
});

function fillNewForm() {
  const m = state.meta;
  // канал обязателен: выбрать из списка или в самом низу «Не уточнил — прошу уточнить банкетного менеджера»
  $("#n-source").innerHTML = sourceSelect(null).replace("<select>", '<select name="source_id" id="n-source-sel">')
    .replace('<option value=""></option>', '<option value="">— выберите канал —</option>')
    .replace("</select>", `<optgroup label=" "><option value="${SOURCE_ASK}">⚠ Не уточнил — прошу уточнить банкетного менеджера</option></optgroup></select>`);
  const ss = $("#n-source-sel");
  ss.onchange = () => { ss.classList.toggle("ask", ss.value === SOURCE_ASK); ss.classList.remove("need-pick"); };
  $("#n-dates").innerHTML = datesPicker([]);
  bindDates($("#n-dates"));
  $("#n-channel").innerHTML = channelTabs(m.contact_channels);
  // «Кто оставил заявку»: для администратора, по умолчанию пусто — выбрать обязательно
  const emps = (m.employees || []).filter((x) => x.active);
  $("#n-employee-box").classList.toggle("hidden", state.me.role !== "admin" || !emps.length);
  $("#n-employee").innerHTML = '<option value="">— выберите сотрудника —</option>' + emps.map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
  $("#n-employee").onchange = () => $("#n-employee").classList.remove("need-pick");
  $("#n-manager").innerHTML = '<option value="">Автоматически</option>' + m.managers.filter((x) => x.active).map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
}

$("#btn-new").onclick = async () => {
  await loadMeta();
  fillNewForm();
  $("#new-form").reset();
  fillNewForm();
  $("#n-dups").classList.add("hidden");
  newAssign = "";
  showAssign();
  $("#n-booking").classList.add("hidden");
  for (const k of ["booking_date", "booking_time", "booking_room"]) $("#new-form").elements[k].value = "";
  $("#n-err").textContent = "";
  $("#dlg-new").showModal();
  phoneHint("");
  $("#new-form [name=phone_local]").focus();
};

// Телефон: «+7» стоит всегда. Набранные в начале +7 или 8 проглатываются, номер идёт с девятки.
const phoneInput = $("#new-form [name=phone_local]");
let phonePrev = "";
function phoneLocalDigits(raw, prevCount) {
  let d = raw.replace(/\D/g, "");
  if ((d.length > 10 || prevCount === 0) && (d[0] === "7" || d[0] === "8")) d = d.slice(1);
  return d.slice(0, 10);
}
function fmtLocal(d) {
  let s = d.slice(0, 3);
  if (d.length > 3) s += " " + d.slice(3, 6);
  if (d.length > 6) s += "-" + d.slice(6, 8);
  if (d.length > 8) s += "-" + d.slice(8, 10);
  return s;
}
function phoneHint(text) {
  $("#n-phone-hint").textContent = text;
  phoneInput.closest(".phone7").classList.toggle("bad", !!text);
}
phoneInput.addEventListener("input", () => {
  const d = phoneLocalDigits(phoneInput.value, phonePrev.length);
  phonePrev = d;
  phoneInput.value = fmtLocal(d);
  phoneHint(d && d[0] !== "9" ? "Начните номер с девятки" : "");
});
phoneInput.addEventListener("focus", () => { phonePrev = phoneInput.value.replace(/\D/g, ""); });

// та же маска «+7» для любого поля (менеджеры: форма и ячейка в таблице, Андрей 19.12.2026):
// 8 или 7 в начале проглатываются, номер с девятки; другая первая цифра — подсказка
function phone7(inp) {
  let prev = inp.value.replace(/\D/g, "");
  const box = inp.closest(".phone7");
  inp.addEventListener("focus", () => { prev = inp.value.replace(/\D/g, ""); });
  inp.addEventListener("input", () => {
    const d = phoneLocalDigits(inp.value, prev.length);
    prev = d; inp.value = fmtLocal(d);
    const bad = d && d[0] !== "9";
    box?.classList.toggle("bad", !!bad);
    inp.title = bad ? "Начните номер с девятки" : "";
    if (bad && d.length === 1) toast("Номер начинается с девятки: +7 9…");
  });
  return () => {                                  // «+7…» для сохранения, "" — пусто, null — ошибка (уже показана)
    const d = inp.value.replace(/\D/g, "");
    if (!d) return "";
    if (d[0] !== "9") { toast("Номер начинается с девятки: +7 9…"); return null; }
    if (d.length < 10) { toast("Не хватает цифр: нужно 10 после +7"); return null; }
    return "+7" + d;
  };
}
const userPhone = phone7($("#user-form [name=phone_local]"));

phoneInput.addEventListener("blur", async (e) => {
  const d = phoneInput.value.replace(/\D/g, "");
  if (!d) return;
  if (d[0] !== "9") return phoneHint("Начните номер с девятки");
  if (d.length < 10) return phoneHint("Не хватает цифр: нужно 10 после +7");
  const v = "+7" + d;
  const r = await api("/api/leads/check-phone?phone=" + encodeURIComponent(v));
  const box = $("#n-dups");
  if (!r.valid) { box.textContent = "Номер не распознан, проверьте цифры."; box.classList.remove("hidden"); return; }
  const parts = [];
  if (r.duplicates.length) parts.push("Этот клиент уже писал: " + r.duplicates.map((d) => `${fmtDate(d.created_at)} у ${esc(d.manager || "—")} (${esc(d.status)})`).join("; "));
  const s = r.suggested;
  const reasons = { repeat: "повторный клиент", shift: "на смене", next_shift: "следующая смена, заявка поздняя", none: "смен нет" };
  if (r.merge_into) parts.push(`⧉ Клиент оставлял заявку за последние сутки (№${r.merge_into.day_no} от ${fmtDate(r.merge_into.created_at)} ${fmtTime(r.merge_into.created_at)}${r.merge_into.manager ? ", " + esc(r.merge_into.manager) : ""}) — новая <b>объединится с ней</b>.`);
  newAssign = r.merge_into ? "" : (s.manager ? `Заявка уйдёт: <b>${esc(s.manager)}</b> (${reasons[s.reason]})` : "Сейчас нет смен в расписании: выберите менеджера вручную.");
  box.innerHTML = parts.join("<br>");
  box.classList.toggle("hidden", !parts.length);
  showAssign();
});
// «Заявка уйдёт: …» — только когда менеджер «Автоматически»; выбрали менеджера вручную — плашка уходит
let newAssign = "";
function showAssign() {
  const auto = !$("#n-manager").value;
  $("#n-assign").innerHTML = newAssign;
  $("#n-assign").classList.toggle("hidden", !auto || !newAssign);
}
$("#n-manager").addEventListener("change", showAssign);

$("#new-form").addEventListener("submit", async (e) => {
  if (e.submitter?.value !== "ok") return;
  e.preventDefault();
  const f = new FormData(e.target);
  const body = {};
  for (const [k, v] of f.entries()) if (v !== "" && k !== "phone_local") body[k] = v;
  body.contact_channel = segValue($("#n-channel"));               // отмеченных может быть несколько
  const pd = phoneInput.value.replace(/\D/g, "");
  if (!/^9\d{9}$/.test(pd)) {
    phoneHint(pd && pd[0] !== "9" ? "Начните номер с девятки" : "Введите номер: 10 цифр после +7, начиная с 9");
    return phoneInput.focus();
  }
  body.phone = "+7" + pd;
  if (!body.source_id) {
    $("#n-source-sel").classList.add("need-pick");
    $("#n-err").textContent = "Укажите канал, где нас нашли. Если клиент не сказал — в конце списка «Не уточнил».";
    return $("#n-source-sel").focus();
  }
  if (!body.employee_id && !$("#n-employee-box").classList.contains("hidden")) {
    $("#n-employee").classList.add("need-pick");
    $("#n-err").textContent = "Выберите, кто оставил заявку.";
    return $("#n-employee").focus();
  }
  if (body.employee_id) body.employee_id = +body.employee_id;
  if (body.source_id === SOURCE_ASK) delete body.source_id;   // канал пустой — в карточке и таблице подсветится «уточните»
  const dates = pickedDates($("#n-dates"));
  if (dates.length) body.holiday_dates = dates;
  if (body.source_id) body.source_id = +body.source_id;
  if (body.manager_id) body.manager_id = +body.manager_id;
  try {
    $("#n-submit").disabled = true;
    const r = await api("/api/leads", { method: "POST", body });
    $("#dlg-new").close();
    toast(r.merged ? `⧉ Объединено с заявкой №${r.lead.day_no} (${esc(r.lead.manager || "без менеджера")})` : `Заявка отправлена: <b>${esc(r.lead.manager || "без менеджера")}</b>${r.lead.late ? " (поздняя)" : ""}`);
    loadLeads();
    if (!$("#tab-journal").classList.contains("hidden")) renderJournal();
    if (body.booking_date) openLead(r.lead.id);      // заявка из журнала: сразу открываем полную карточку
  } catch (err) { $("#n-err").textContent = err.message; }
  finally { $("#n-submit").disabled = false; }
});

// ------------------------------------------------------------ уведомления
// Звуки — из sounds.js. Номера выбраны на странице «Звуки панели заявок» (счёт с нуля).
const NEW_SOUND = 0, ALARM_SOUND = 7, ALARM_REPEAT_MS = 4 * 60 * 1000;
let audioCtx;
// разработчик, директор и администраторы могут выключить себе звук во вкладке «Настройки»
const soundOff = () => !!state.me?.sound_off && isStaff();
// новая заявка — колокольчик (new-lead.mp3), «не взяли» — тот же колокольчик, низкий и тревожный, три раза (alarm.mp3)
const NEW_FILE = "/static/new-lead.mp3", ALARM_FILE = "/static/alarm.mp3";
function beep() { if (soundOff()) return; try { audioCtx = SOUNDS.audio(); SOUNDS.playFile(NEW_FILE).catch(() => SOUNDS.playNew(NEW_SOUND)); } catch { /* звук недоступен */ } }
// Сирена: заявку не взяли 8 минут — противный звук, потом каждые 4 минуты, пока не возьмут
function siren() { if (soundOff()) return; try { audioCtx = SOUNDS.audio(); SOUNDS.playFile(ALARM_FILE).catch(() => SOUNDS.playAlarm(ALARM_SOUND)); } catch { /* звук недоступен */ } }
const sirenAt = {};   // id заявки → когда по ней последний раз звучала сирена
// браузер не даёт играть звук, пока на странице ни разу не нажали — показываем плашку
function soundCheck() {
  const off = !soundOff() && (!audioCtx || audioCtx.state !== "running");   // звук выключен сознательно — плашку не показываем
  $("#sound-off")?.classList.toggle("hidden", !off);
}
document.addEventListener("click", () => { try { audioCtx = SOUNDS.audio(); audioCtx.resume().then(soundCheck); } catch {} }, { capture: true });
// ---- уведомления на телефон и компьютер от самой панели (Web Push): приходят, даже когда панель закрыта ----
const pushSupported = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const b64ToBytes = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
async function pushSubscribe() {
  const reg = await navigator.serviceWorker.register("/sw.js");
  await navigator.serviceWorker.ready;
  const key = (await api("/api/push/key")).key;
  const sub = (await reg.pushManager.getSubscription()) || (await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(key) }));
  await api("/api/push/subscribe", { method: "POST", body: sub.toJSON() });
}
$("#btn-notify").onclick = async () => {
  beep();
  if (!pushSupported()) {
    const ios = /iPhone|iPad/.test(navigator.userAgent);
    return toast(ios ? "На iPhone: в Safari нажмите «Поделиться» → «На экран Домой», откройте панель с нового значка и нажмите 🔔 ещё раз"
      : "Этот браузер не умеет присылать уведомления. Откройте панель в Chrome, Яндекс Браузере или Safari");
  }
  if ((await Notification.requestPermission()) !== "granted") return toast("Уведомления запрещены. Разрешите их для этого сайта в настройках браузера или телефона");
  try {
    await pushSubscribe();
    const r = await api("/api/push/test", { method: "POST" });
    toast(r.sent ? "Уведомления включены: о новых бронях придёт сообщение, даже если панель закрыта. Сейчас придёт проверочное" : "Не получилось подписаться — попробуйте ещё раз");
  } catch (e) { toast("Не получилось включить уведомления: " + e.message); }
};
// разрешение уже дано — тихо обновляем подписку при каждом входе
function pushRefresh() { if (pushSupported() && Notification.permission === "granted") pushSubscribe().catch(() => {}); }
function notify(title, body, leadId) {
  beep();
  toast(`<b>${esc(title)}</b><br>${esc(body)}`, () => openLead(leadId));
  // системное уведомление (на заблокированном экране) — только если в «Настройках → Уведомления» включены
  // «Новые заявки»; плашка и звук в самой панели остаются (Андрей, 06.12.2026)
  if ("Notification" in window && Notification.permission === "granted" && state.me?.push_leads !== false) {
    const n = new Notification(title, { body, tag: "lead-" + leadId });
    n.onclick = () => { window.focus(); openLead(leadId); };
  }
}
function startNotifications() {
  let since = state.lastNow;
  setTimeout(soundCheck, 1500);   // сразу показать плашку, если браузер заглушил звук
  setInterval(async () => {
    try {
      const r = await api("/api/notifications?since=" + encodeURIComponent(since));
      since = r.now;
      for (const l of r.new) notify(`Новая заявка → ${l.manager || "без менеджера"}`, `${l.name || "Без имени"} ${l.phone}. ${l.admin_comment || ""}`.slice(0, 180), l.id);
      const due = (r.waiting || []).filter((w) => !sirenAt[w.id] || Date.now() - sirenAt[w.id] >= ALARM_REPEAT_MS);
      if (due.length) {
        siren();
        due.forEach((w) => (sirenAt[w.id] = Date.now()));
        const w = r.waiting[0];
        toast(`🚨 Заявку не взяли ${w.minutes} мин: <b>${esc(w.name || "без имени")} ${esc(w.phone)}</b>${w.manager ? " — " + esc(w.manager) : ""}${r.waiting.length > 1 ? ` и ещё ${r.waiting.length - 1}` : ""}`, () => openLead(w.id));
      }
      soundCheck();
      for (const l of r.again || []) notify("Клиент написал ещё раз", `${l.name || "Без имени"} ${l.phone}. Заявка поднята наверх.`, l.id);
      for (const l of r.due) notify("Пора связаться", `${l.name || "Без имени"} ${l.phone}. ${l.manager_comment || ""}`.slice(0, 180), l.id);
      if (r.new.length || r.due.length || (r.again || []).length) loadLeads();
    } catch { /* сеть: попробуем позже */ }
  }, 30000);
}

// ------------------------------------------------------------ вкладки
$$("#tabs .tab").forEach((b) => (b.onclick = () => {
  $$("#tabs .tab").forEach((x) => x.classList.toggle("active", x === b));
  document.body.dataset.tab = b.dataset.tab;            // поиск в шапке нужен только на «Заявках»
  $$(".tab-body").forEach((s) => s.classList.toggle("hidden", s.id !== "tab-" + b.dataset.tab));
  ({ leads: loadLeads, journal: renderJournal, schedule: renderCalendar, users: renderUsers, sources: renderSources, team: renderTeam, salary: renderSalary, employees: renderEmployees, settings: renderSettings, tariffs: renderTariffs, calls: renderCalls })[b.dataset.tab]();
}));

// ------------------------------------------------------------ расписание
// Смена = менеджер на весь день (сутки с 22:00 накануне). Выбираем менеджера и «натыкиваем» дни.
const cal = { byDay: {}, days: [], painting: null, touched: new Set() };

function calManager() { return canSchedule() ? +$("#cal-manager").value || null : null; }   // смотреть могут все, править — кто ведёт расписание
// прошедшие дни меняют только директор и разработчик
const canEditDay = (day) => isOwner() || day >= isoDay(serverNow());
function hasShift(day, mid) { return (cal.byDay[day] || []).some((s) => s.manager_id === mid); }

async function renderCalendar() {
  await loadMeta();
  const now = serverNow();
  state.calMonth ||= new Date(now.getFullYear(), now.getMonth(), 1);
  const m0 = state.calMonth;
  const month = `${m0.getFullYear()}-${pad(m0.getMonth() + 1)}`;
  $("#cal-title").textContent = m0.toLocaleDateString("ru-RU", { month: "long", year: "numeric" });
  const sel = $("#cal-manager"), keep = sel.value;
  sel.innerHTML = '<option value="">— выберите —</option>' + state.meta.managers.filter((x) => x.active).map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
  if (keep && [...sel.options].some((o) => o.value === keep)) sel.value = keep;
  const shifts = await api("/api/shifts?month=" + month);
  cal.byDay = {};
  for (const s of shifts) (cal.byDay[s.day] ||= []).push(s);
  cal.days = [];
  const start = new Date(m0);
  start.setDate(1 - ((m0.getDay() + 6) % 7));
  const cells = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"].map((d, i) => `<div class="dow" data-dow="${i}" title="Отметить все ${d} месяца">${d}</div>`);
  for (let i = 0; i < 42; i++) {
    const d = new Date(start); d.setDate(start.getDate() + i);
    const key = isoDay(d), inMonth = d.getMonth() === m0.getMonth();
    if (inMonth && canEditDay(key)) cal.days.push({ key, dow: (d.getDay() + 6) % 7 });
    const list = cal.byDay[key] || [];
    cells.push(`<div class="d ${inMonth ? "" : "out"} ${key === isoDay(now) ? "today" : ""} ${canEditDay(key) ? "" : "locked"}" data-day="${key}" ${canEditDay(key) ? "" : 'title="Прошедший день: менять могут директор и разработчик"'}>
      <div class="n">${d.getDate()}</div>${list.map((s) => `<div class="sh" style="background:${esc(s.color)}">${esc(s.manager)}</div>`).join("")}</div>`);
    if (i >= 34 && !inMonth && d.getDay() === 0) break;
  }
  $("#calendar").innerHTML = cells.join("");
  markSelected();
}

function markSelected() {
  const mid = calManager();
  $$("#calendar .d").forEach((el) => el.classList.toggle("mine", !!mid && hasShift(el.dataset.day, mid)));
}

async function setDays(days, on) {
  const mid = calManager();
  if (!mid) return toast("Сначала добавьте банкетного менеджера на вкладке «Менеджеры»");
  if (!days.length) return;
  try { await api("/api/shifts/bulk", { method: "POST", body: { manager_id: mid, days, on } }); }
  catch (err) { toast(esc(err.message)); }
  renderCalendar();
}

// нажатие или протяжка по дням: первый день решает, ставим или снимаем
function paintCell(el) {
  if (!el || !cal.painting || cal.touched.has(el.dataset.day) || el.classList.contains("locked")) return;
  cal.touched.add(el.dataset.day);
  el.classList.toggle("mine", cal.painting === "on");
  el.classList.add("pending");
}
$("#calendar").addEventListener("pointerdown", (e) => {
  const el = e.target.closest(".d");
  if (!el || !canSchedule()) return;
  if (!calManager()) return needManager();
  if (el.classList.contains("locked")) return toast("Прошедшие дни меняют только директор и разработчик");
  e.preventDefault();
  cal.painting = hasShift(el.dataset.day, calManager()) ? "off" : "on";
  cal.touched = new Set();
  paintCell(el);
});
$("#calendar").addEventListener("pointermove", (e) => {
  if (!cal.painting) return;
  paintCell(document.elementFromPoint(e.clientX, e.clientY)?.closest("#calendar .d"));
});
window.addEventListener("pointerup", () => {
  if (!cal.painting) return;
  const on = cal.painting === "on", days = [...cal.touched];
  cal.painting = null;
  setDays(days, on);
});
$("#calendar").addEventListener("click", (e) => {
  const h = e.target.closest(".dow");
  if (!h) return;
  if (canSchedule() && !calManager()) return needManager();
  const mid = calManager(), days = cal.days.filter((d) => d.dow === +h.dataset.dow).map((d) => d.key);
  setDays(days, !days.every((d) => hasShift(d, mid)));
});
// нажали на день, а менеджер не выбран — поле «Ставим на смену» загорается красным
function needManager() {
  const sel = $("#cal-manager");
  sel.classList.remove("need-pick"); void sel.offsetWidth; sel.classList.add("need-pick");
  toast("Сначала выберите, кого ставим на смену");
}
$("#cal-manager").onchange = () => { $("#cal-manager").classList.remove("need-pick"); markSelected(); };
$("#cal-prev").onclick = () => { state.calMonth.setMonth(state.calMonth.getMonth() - 1); renderCalendar(); };
$("#cal-next").onclick = () => { state.calMonth.setMonth(state.calMonth.getMonth() + 1); renderCalendar(); };

// ------------------------------------------------------------ менеджеры
// роль можно сменить прямо в таблице; «Разработчик» и «Директор» назначает только руководитель
// Менять роль может только разработчик (и не себе)
const roleSelect = (u) => (u.id === state.me.id || state.me.role !== "owner")
  ? esc(ROLE_NAMES[u.role] || u.role)
  : `<select class="role-sel" data-id="${u.id}">${Object.entries(ROLE_NAMES).map(([k, t]) => `<option value="${k}" ${k === u.role ? "selected" : ""}>${t}</option>`).join("")}</select>`;
document.addEventListener("change", async (e) => {
  const sel = e.target.closest(".role-sel"); if (!sel) return;
  try { await api(`/api/users/${sel.dataset.id}`, { method: "PATCH", body: { role: sel.value } }); toast("Роль изменена"); await loadMeta(); }
  catch (err) { toast(esc(err.message)); renderUsers(); }
});
const ROLE_NAMES = { owner: "Разработчик", director: "Директор", admin: "Администратор", senior: "Старший банкетный менеджер", manager: "Банкетный менеджер" };
async function renderUsers() {
  const users = await api("/api/users");
  $("#users-table").innerHTML = `<tr><th>Имя</th><th>Логин</th><th>Роль</th><th>Телефон</th><th>Telegram</th><th title="Логин сотрудника в ВАТС МегаФон или внутренний номер: по нему звонки привязываются к менеджеру">Логин в АТС</th>${state.me.role === "owner" ? '<th title="Может переключаться на вид «Таблица»">Таблица</th>' : ""}<th>Цвет</th><th></th></tr>` + users.map((u) => `
    <tr style="${u.active ? "" : "opacity:.5"}"><td>${esc(u.name)}</td><td>${esc(u.login)}</td><td>${roleSelect(u)}</td><td class="edit-cell" data-f="phone" data-id="${u.id}" data-v="${esc(u.phone)}" title="Нажмите, чтобы изменить телефон">${esc(u.phone) || '<span class="muted">добавить</span>'}</td>
    <td class="edit-cell" data-f="telegram" data-id="${u.id}" data-v="${esc(u.telegram || "")}" title="Ник в Telegram — бот упомянет менеджера в напоминаниях">${esc(u.telegram || "") || '<span class="muted">добавить</span>'}</td>
    <td class="edit-cell" data-f="ats_login" data-id="${u.id}" data-v="${esc(u.ats_login || "")}" title="Логин в ВАТС МегаФон или внутренний номер">${esc(u.ats_login || "") || '<span class="muted">добавить</span>'}</td>
    ${state.me.role === "owner" ? `<td><label class="switch" title="Разрешить вид «Таблица»"><input type="checkbox" class="allow-table" data-id="${u.id}" ${u.allow_table ? "checked" : ""}><span></span></label></td>` : ""}
    <td><input type="color" class="user-color" data-id="${u.id}" value="${esc(u.color || "#4f7cff")}" title="Нажмите, чтобы выбрать цвет"></td>
    <td><button class="btn small" data-act="${u.active ? "off" : "on"}" data-id="${u.id}">${u.active ? "Отключить" : "Вернуть"}</button>
        <button class="btn small" data-act="pw" data-id="${u.id}">Новый пароль</button></td></tr>`).join("");
  $$("#users-table [data-act]").forEach((b) => (b.onclick = async () => {
    const id = b.dataset.id;
    try {
      if (b.dataset.act === "pw") { const p = prompt("Новый пароль (от 6 символов):"); if (!p) return; await api("/api/users/" + id, { method: "PATCH", body: { password: p } }); toast("Пароль изменён"); }
      else await api("/api/users/" + id, { method: "PATCH", body: { active: b.dataset.act === "on" } });
      renderUsers(); loadMeta();
    } catch (err) { toast(esc(err.message)); }
  }));
  // вид «Таблица» разрешает только разработчик
  $$("#users-table .allow-table").forEach((inp) => (inp.onchange = async () => {
    try {
      await api("/api/users/" + inp.dataset.id, { method: "PATCH", body: { allow_table: inp.checked } });
      toast(inp.checked ? "Таблица разрешена" : "Только доска");
      if (+inp.dataset.id === state.me.id) { state.me.allow_table = inp.checked; applyView(); }   // себе — сразу
    }
    catch (err) { toast("Не сохранилось: " + esc(err.message)); renderUsers(); }
  }));
  // цвет менеджера (расписание, журнал): выбрали — сразу сохранилось
  $$("#users-table .user-color").forEach((inp) => (inp.onchange = async () => {
    try { await api("/api/users/" + inp.dataset.id, { method: "PATCH", body: { color: inp.value } }); toast("Цвет сохранён"); loadMeta(); }
    catch (err) { toast("Не сохранилось: " + esc(err.message)); renderUsers(); }
  }));
  // телефон и ник Telegram правятся прямо в ячейке: Enter или клик мимо сохраняет, Esc отменяет
  $$("#users-table .edit-cell").forEach((td) => (td.onclick = () => {
    if (td.querySelector("input")) return;
    const old = td.dataset.v, f = td.dataset.f;
    const local = f === "phone" ? fmtLocal(old.replace(/\D/g, "").replace(/^[78](?=\d{10}$)/, "")) : "";
    td.innerHTML = f === "phone"
      ? `<span class="phone7"><span class="pfx">+7</span><input type="tel" inputmode="tel" value="${esc(local)}" placeholder="9__ ___-__-__" style="min-width:130px"></span>`
      : `<input type="text" value="${esc(old)}" placeholder="${f === "ats_login" ? "логин или внутр. номер" : "@ник"}" style="width:100%;min-width:140px">`;
    const inp = td.querySelector("input");
    const getPhone = f === "phone" ? phone7(inp) : null;
    inp.focus(); inp.select();
    let done = false;
    const finish = async (save) => {
      if (done) return;
      done = true;
      let v = inp.value.trim();
      if (getPhone) {
        const ph = getPhone();
        if (ph === null) { done = false; return inp.focus(); }
        v = ph;
      }
      if (save && v !== old) {
        try { await api("/api/users/" + td.dataset.id, { method: "PATCH", body: { [f]: v } }); toast(f === "phone" ? "Телефон сохранён" : f === "ats_login" ? "Логин АТС сохранён" : "Telegram сохранён"); }
        catch (err) { toast("Не сохранилось: " + esc(err.message)); }
      }
      renderUsers();
    };
    inp.addEventListener("keydown", (e) => { if (e.key === "Enter") finish(true); if (e.key === "Escape") finish(false); });
    inp.addEventListener("blur", () => finish(true));
  }));
}
$("#user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = Object.fromEntries(new FormData(e.target));
  const ph = userPhone();
  if (ph === null) return;
  delete body.phone_local; body.phone = ph;
  try { await api("/api/users", { method: "POST", body }); e.target.reset(); renderUsers(); await loadMeta(); fillFilters(); }
  catch (err) { toast(esc(err.message)); }
});

// ------------------------------------------------------------ источники
// --- настройки (только разработчик): ползунки оповещений
const SETTING_HINTS = {
  tg_overdue: "«‼️ Заявка не обработана» — через 1 час и 1,5 часа, с упоминанием менеджера",
  tg_bookings: "Сообщение о брони после предоплаты, изменения и отмены брони",
  tg_manual: "Сообщение, когда заявку завели в панели вручную: кто добавил, менеджер, телефон, комментарий",
  tg_site: "Сообщение о каждой новой заявке с сайтов: телефон, имя, менеджер, комментарий клиента",
  tg_react: "Когда менеджер проставил заявке статус, бот ставит 👌 на сообщение «Новая заявка»",
  tg_schedule: "По воскресеньям в 12:00 и 19:00, если на следующую неделю есть дни без смен",
};
async function renderSettings() {
  $("#set-sound").checked = !state.me.sound_off;
  $("#set-sound").onchange = async (e) => {
    try { state.me = await api("/api/me", { method: "PATCH", body: { sound_off: !e.target.checked } }); toast(e.target.checked ? "Звук включён" : "Звук выключен"); soundCheck(); }
    catch (err) { toast("Не сохранилось: " + esc(err.message)); e.target.checked = !e.target.checked; }
  };
  // свои уведомления на телефон: брони и новые заявки включаются отдельно
  for (const [id, key] of [["#set-push-bookings", "push_bookings"], ["#set-push-leads", "push_leads"]]) {
    $(id).checked = !!state.me[key];
    $(id).onchange = async (e) => {
      try { state.me = await api("/api/me", { method: "PATCH", body: { [key]: e.target.checked } }); toast(e.target.checked ? "Включено" : "Выключено"); }
      catch (err) { toast("Не сохранилось: " + esc(err.message)); e.target.checked = !e.target.checked; }
    };
  }
  $("#play-new").onclick = () => SOUNDS.playFile(NEW_FILE);
  $("#play-alarm").onclick = () => SOUNDS.playFile(ALARM_FILE);
  if (state.me.role !== "owner") return;
  const list = await api("/api/settings");
  $("#settings-list").innerHTML = list.map((x) => `
    <label class="set-row"><span><b>${esc(x.title)}</b><small>${esc(SETTING_HINTS[x.key] || "")}</small></span>
      <span class="switch big"><input type="checkbox" data-key="${x.key}" ${x.on ? "checked" : ""}><span></span></span></label>`).join("");
  $$("#settings-list input").forEach((inp) => (inp.onchange = async () => {
    try { await api("/api/settings", { method: "PUT", body: { [inp.dataset.key]: inp.checked } }); toast(inp.checked ? "Включено" : "Выключено"); }
    catch (err) { toast("Не сохранилось: " + esc(err.message)); renderSettings(); }
  }));
}

// --- сотрудники: их выбирают в новой заявке («кто оставил заявку»)
async function renderEmployees() {
  await loadMeta();
  const list = state.meta.employees || [];
  $("#employees-table").innerHTML = list.length ? "<tr><th>Имя и фамилия</th><th></th></tr>" + list.map((x) => `
    <tr style="${x.active ? "" : "opacity:.5"}"><td>${esc(x.name)}</td>
    <td><button class="btn small" data-id="${x.id}" data-on="${x.active ? 0 : 1}">${x.active ? "Скрыть" : "Вернуть"}</button></td></tr>`).join("") : '<tr><td class="muted">Сотрудников пока нет</td></tr>';
  $$("#employees-table [data-id]").forEach((b) => (b.onclick = async () => { await api("/api/employees/" + b.dataset.id, { method: "PATCH", body: { active: b.dataset.on === "1" } }); renderEmployees(); }));
}
$("#employee-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  try { await api("/api/employees", { method: "POST", body: { name: `${f.get("first")} ${f.get("last")}` } }); e.target.reset(); renderEmployees(); }
  catch (err) { toast(esc(err.message)); }
});

async function renderSources() {
  await loadMeta();
  const src = state.meta.sources;
  $("#source-groups").innerHTML = [...new Set(src.map((s) => s.group))].map((g) => `<option>${esc(g)}</option>`).join("");
  $("#sources-table").innerHTML = "<tr><th>Группа</th><th>Канал</th><th></th></tr>" + src.map((s) => `
    <tr style="${s.active ? "" : "opacity:.5"}"><td>${esc(s.group)}</td><td>${esc(s.name)}</td>
    <td><button class="btn small" data-id="${s.id}" data-on="${s.active ? 0 : 1}">${s.active ? "Скрыть" : "Вернуть"}</button></td></tr>`).join("");
  $$("#sources-table [data-id]").forEach((b) => (b.onclick = async () => { await api("/api/sources/" + b.dataset.id, { method: "PATCH", body: { active: b.dataset.on === "1" } }); renderSources(); }));
}
$("#source-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { await api("/api/sources", { method: "POST", body: Object.fromEntries(new FormData(e.target)) }); e.target.reset(); renderSources(); }
  catch (err) { toast(esc(err.message)); }
});


boot();

// ------------------------------------------------------------ журнал записи
// День по трём комнатам, как журнал YCLIENTS. Брони — заявки с датой, временем и комнатой брони.
const J_OPEN = 600, J_CLOSE = 1320, J_PX = 1.4; // 10:00–22:00, пикселей на минуту
const WEEKDAYS_SHORT = ["вс", "пн", "вт", "ср", "чт", "пт", "сб"];
const toMin = (t) => { const m = /^(\d{1,2}):(\d{2})/.exec(t || ""); return m ? +m[1] * 60 + +m[2] : null; };
const fromMin = (x) => pad(Math.floor(x / 60)) + ":" + pad(x % 60);
const roomColor = (r) => (TAB_COLORS[r] || NEUTRAL)[0];
const journal = { day: null, month: null };

// ---- календарь тарифов: какие дни идут по выходному (праздничному) тарифу ----
const tf = { month: null };
async function renderTariffs() {
  const data = await api("/api/tariffs");
  state.meta.tariff_days = data.days;
  if (!tf.month) { const n = serverNow(); tf.month = new Date(n.getFullYear(), n.getMonth(), 1); }
  const m = tf.month, today = isoDay(serverNow()), edit = data.can_edit;
  $$(".tf-edit").forEach((el) => el.classList.toggle("hidden", !edit));
  $("#tf-title").textContent = `${MONTHS_NOM[m.getMonth()]} ${m.getFullYear()}`;
  const start = new Date(m); start.setDate(1 - ((m.getDay() + 6) % 7));
  let html = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"].map((d) => `<div class="tf-dow">${d}</div>`).join("");
  for (let i = 0; i < 42; i++) {
    const d = new Date(start); d.setDate(start.getDate() + i);
    if (i >= 35 && d.getMonth() !== m.getMonth()) break;
    const k = isoDay(d), we = isWeekendDay(k), changed = !!data.days[k];
    html += `<button type="button" data-d="${k}" ${edit ? "" : "disabled"} class="tf-day ${we ? "we" : ""} ${changed ? "changed" : ""} ${d.getMonth() !== m.getMonth() ? "out" : ""} ${k === today ? "today" : ""}">
      <b>${d.getDate()}</b><span>${we ? "выходной тариф" : "будний тариф"}</span>${changed ? `<i>${we ? "праздничный день" : "как будний"}</i>` : ""}</button>`;
  }
  $("#tf-grid").innerHTML = html;
  const P = state.meta.prices?.packages || {}, money = (x) => (x ? x.toLocaleString("ru-RU") + " ₽" : "—");
  $("#tf-prices").innerHTML = `<h3>Цены пакетов</h3><table class="tf-table"><tr><th></th><th>Будний тариф</th><th>Выходной, праздничный</th></tr>${
    Object.entries(P).map(([name, p]) => `<tr><td><b>${esc(name)}</b></td><td>${money(p.weekday)}${name === "Мини" ? " <small>пн–чт</small>" : ""}</td><td>${money(p.weekend)}</td></tr>`).join("")}</table>`;
}
$("#tf-prev").onclick = () => { tf.month = new Date(tf.month.getFullYear(), tf.month.getMonth() - 1, 1); renderTariffs(); };
$("#tf-next").onclick = () => { tf.month = new Date(tf.month.getFullYear(), tf.month.getMonth() + 1, 1); renderTariffs(); };
$("#tf-grid").onclick = async (e) => {
  const b = e.target.closest("[data-d]");
  if (!b || b.disabled) return;
  let kind = document.querySelector("input[name=tf-kind]:checked").value;
  // повторное нажатие на отмеченный день снимает отметку (день возвращается к обычному тарифу)
  const cur = isWeekendDay(b.dataset.d) ? "weekend" : "weekday", marked = !!state.meta.tariff_days?.[b.dataset.d];
  if (cur === kind) {
    if (!marked) return;                       // и так этот тариф по дню недели — менять нечего
    kind = kind === "weekend" ? "weekday" : "weekend";
  }
  try {
    const r = await api("/api/tariffs", { method: "PUT", body: { day: b.dataset.d, kind } });
    state.meta.tariff_days = r.days;
    await renderTariffs();
    // в этот день уже есть брони — цены и пакеты у них теперь считаются по новому тарифу
    if (r.bookings) toast(`${fmtDate(b.dataset.d)}: уже ${r.bookings} бр.${r.mini && kind === "weekend" ? `, из них с пакетом «Мини»: ${r.mini}` : ""}. Проверьте пакеты и стоимость — они считаются по новому тарифу`);
  } catch (err) { toast(esc(err.message)); }
};

async function renderJournal() {
  api("/api/tariffs").then((d) => { state.meta.tariff_days = d.days; }).catch(() => {});      // свежий календарь тарифов
  if (!journal.day) { const n = serverNow(); journal.day = new Date(n.getFullYear(), n.getMonth(), n.getDate()); }
  if (!journal.month) journal.month = new Date(journal.day.getFullYear(), journal.day.getMonth(), 1);
  await Promise.all([renderJournalMonth(), renderJournalDay()]);
}

async function renderJournalMonth() {
  const m = journal.month;
  $("#j-mtitle").textContent = MONTHS[m.getMonth()][0].toUpperCase() + MONTHS[m.getMonth()].slice(1) + " " + m.getFullYear();
  const { days } = await api(`/api/journal/month?month=${m.getFullYear()}-${pad(m.getMonth() + 1)}`);
  const start = new Date(m); start.setDate(1 - ((m.getDay() + 6) % 7));
  const today = isoDay(serverNow()), sel = isoDay(journal.day);
  let html = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"].map((d) => `<span class="dow">${d}</span>`).join("");
  for (let i = 0; i < 42; i++) {
    const d = new Date(start); d.setDate(start.getDate() + i);
    if (i >= 35 && d.getMonth() !== m.getMonth()) break;
    const k = isoDay(d), n = days[k] || 0;
    html += `<button type="button" data-d="${k}" class="${d.getMonth() !== m.getMonth() ? "out" : ""} ${k === today ? "today" : ""} ${k === sel ? "on" : ""} ${isWeekendDay(k) ? "we" : ""}" title="${n ? "Броней: " + n : ""}">${d.getDate()}${n ? `<i>${n}</i>` : ""}</button>`;
  }
  $("#j-month").innerHTML = html;
}

// журнал из заявки (Андрей 16.12.2026): у брони — сразу её окно (комната и время), а не угол «Монако 10:00»
async function renderJournalDay() {
  await drawJournalDay();
  const p = journal.pick;
  if (!p?.scrollOnce) return;
  const mine = $("#j-grid .j-b.mine");
  if (!mine) return;
  p.scrollOnce = false;
  requestAnimationFrame(() => mine.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }));
}
async function drawJournalDay() {
  const d = journal.day, key = isoDay(d);
  $("#j-title").textContent = `${d.getDate()} ${MONTHS_GEN[d.getMonth()]}, ${DOW[d.getDay()]}`;
  const j = await api(`/api/journal?date=${key}${journal.pick ? "&exclude_id=" + journal.pick.leadId : ""}`);
  const H = (J_CLOSE - J_OPEN) * J_PX;
  const y = (min) => (min - J_OPEN) * J_PX;
  let times = "";
  for (let t = J_OPEN; t <= J_CLOSE; t += 30) times += `<div class="j-t ${t % 60 ? "half" : ""}" style="top:${y(t)}px">${t % 60 ? "30" : fromMin(t)}</div>`;
  const cols = j.rooms.map((room) => {
    const list = j.bookings.filter((b) => b.room === room);
    // пересекающиеся брони (поставили вопреки правилам) встают рядом, а не друг на друга
    const lane = new Map(), lanes = new Map();
    list.forEach((b, i) => {
      const s0 = toMin(b.start);
      const over = list.filter((x, k) => k !== i && toMin(x.start) < s0 + j.party_minutes && s0 < toMin(x.start) + j.party_minutes);
      const used = new Set(over.filter((x) => lane.has(x.id)).map((x) => lane.get(x.id)));
      let n = 0; while (used.has(n)) n++;
      lane.set(b.id, n); lanes.set(b.id, over.length + 1);
    });
    const blocks = list.map((b) => {
      const s = toMin(b.start), len = b.minutes || j.party_minutes, e = s + len;
      const n = lanes.get(b.id), pos = n > 1 ? `left:calc(4px + ${lane.get(b.id)} * (100% - 8px) / ${n});width:calc((100% - 8px) / ${n} - 2px);right:auto;` : "";
      const info = b.own ? [
        b.child_age && `Исполняется ${esc(b.child_age)}`,
        (b.kids || b.adults) && [b.kids && `участников ${esc(b.kids)}`, b.adults && `сопровождающих ${esc(b.adults)}`].filter(Boolean).join(", "),
        b.show && `Шоу: ${esc(b.show)}`,
        b.prepaid_amount ? `Предоплата ${(+b.prepaid_amount).toLocaleString("ru-RU")} ₽` : (b.paid ? "Бронь оплачена ✅" : "Без предоплаты"),
        b.manager && esc(b.manager),
      ].filter(Boolean).map((x) => `<div>${x}</div>`).join("") : `<div>${esc(b.manager || "")}</div>`;
      const who = b.own ? `<div class="j-who"><b>${esc(b.name || "")}</b> ${esc(b.phone || "")}</div>` : "";
      return `<div class="j-b ${b.paid ? "paid" : b.hold?.expired ? "unpaid expired" : "unpaid hold"} ${b.own ? "" : "foreign"} ${n > 1 ? "clash" : ""}" data-id="${b.id}" data-own="${b.own ? 1 : ""}" data-start="${b.start}" data-len="${len}" title="${n > 1 ? "Пересекается с другой бронью в этой комнате" : ""}" style="top:${y(s)}px;height:${len * J_PX - 2}px;${pos}">
          <div class="j-h">${b.start} – ${b.end}${b.rooms && b.rooms.length > 1 ? ` · ${b.rooms.length} комн.` : ""}<span>${b.paid ? "✓" : ""}</span></div>${holdBadge(b.hold)}
          ${b.package ? `<div class="j-p">ПАКЕТ «${esc(b.package.toUpperCase())}»</div>` : ""}${info}${who}</div>
        ${b.before ? `<div class="j-extra" style="top:${y(s - b.before)}px;height:${b.before * J_PX}px" title="Ранний заезд: комната занята">ранний заезд ${fromMin(s - b.before)}</div>` : ""}
        ${b.after ? `<div class="j-extra" style="top:${y(e)}px;height:${b.after * J_PX}px" title="Продление: комната занята">продление до ${fromMin(e + b.after)}</div>` : ""}
        <div class="j-clean" style="top:${y(e + (b.after || 0))}px;height:${j.cleaning_minutes * J_PX}px">уборка ${fromMin(e + (b.after || 0))}–${fromMin(e + (b.after || 0) + j.cleaning_minutes)}</div>
        <div class="j-gap" style="top:${y(e + (b.after || 0) + j.cleaning_minutes)}px;height:${(j.gap_minutes - j.cleaning_minutes) * J_PX}px"></div>`;
    }).join("");
    // свободные времена сетки (10:00 / 10:30 / 11:00 и через 4 часа) подсказкой «+ 14:30»: в субботу и воскресенье — красные, в будни — серые
    const ghosts = j.slots[room].filter((x) => x.hint ?? x.grid).map((x) => `<button type="button" class="j-ghost ${j.weekend ? "we" : ""}" data-time="${x.time}" style="top:${y(toMin(x.time))}px">+ ${x.time}</button>`).join("");
    // на телефоне шкала времени — внутри каждой комнаты (слева шкалы нет — экономим место)
    return `<div class="j-col" data-room="${esc(room)}" style="height:${H}px"><div class="j-tin">${times}</div>${ghosts}${blocks}${pickPreview(room, key, j, y)}</div>`;
  });
  const now = serverNow();
  const nowMin = now.getHours() * 60 + now.getMinutes();
  const nowLine = key === isoDay(now) && nowMin >= J_OPEN && nowMin <= J_CLOSE ? `<div class="j-now" style="top:${y(nowMin)}px"></div>` : "";
  $("#j-grid").innerHTML = `<div class="j-head"><div></div>${j.rooms.map((r) => `<div><span class="j-dot" style="background:${roomColor(r)}"></span>${esc(r)}<small>${j.bookings.filter((b) => b.room === r).length} бр.</small></div>`).join("")}</div>
    <div class="j-body"><div class="j-times" style="height:${H}px">${times}</div>${cols.join("")}${nowLine}</div>`;
  journal.data = j;
}

$("#j-month").addEventListener("click", (e) => {
  const b = e.target.closest("[data-d]");
  if (!b) return;
  journal.day = parseISO(b.dataset.d);
  if (journal.day.getMonth() !== journal.month.getMonth()) journal.month = new Date(journal.day.getFullYear(), journal.day.getMonth(), 1);
  renderJournal();
});
const jShift = (days) => { const d = new Date(journal.day); d.setDate(d.getDate() + days); journal.day = d; journal.month = new Date(d.getFullYear(), d.getMonth(), 1); renderJournal(); };
$("#j-prev").onclick = () => jShift(-1);
$("#j-next").onclick = () => jShift(1);
$("#j-today").onclick = () => { journal.day = null; journal.month = null; renderJournal(); };
$("#j-mprev").onclick = () => { journal.month.setMonth(journal.month.getMonth() - 1); renderJournalMonth(); };
$("#j-mnext").onclick = () => { journal.month.setMonth(journal.month.getMonth() + 1); renderJournalMonth(); };

$("#j-grid").addEventListener("click", (e) => {
  if (jDragged) return;
  const blk = e.target.closest(".j-b");
  const act = e.target.closest("[data-act]");
  if (journal.pick && act) return pickAct(act.dataset.act, act.closest(".j-col").dataset.room, act.dataset.p);
  if (e.target.closest(".j-pkgpop")) return;
  // нажатый блок — поверх остальных, чтобы прочитать его целиком
  if (blk) { $$("#j-grid .j-b.front").forEach((x) => x.classList.remove("front")); if (!blk.classList.contains("preview")) blk.classList.add("front"); }
  if (journal.pick && blk) return;
  if (blk) { if (blk.dataset.own) openLead(+blk.dataset.id); else toast("Это бронь другого менеджера"); return; }
  const col = e.target.closest(".j-col");
  if (!col || e.target.closest(".j-clean, .j-gap")) return;
  let time = e.target.closest(".j-ghost")?.dataset.time;
  if (!time) {
    const min = J_OPEN + (e.clientY - col.getBoundingClientRect().top) / J_PX;
    time = fromMin(Math.min(J_CLOSE - 180, Math.max(J_OPEN, Math.floor(min / 30) * 30)));
  }
  if (journal.pick) return pickAdd(isoDay(journal.day), time, col.dataset.room);
  openNewLead({ booking_date: isoDay(journal.day), booking_time: time, booking_room: col.dataset.room });
});

// Перетаскивание брони захватом: вверх-вниз — время (шаг 30 минут), вправо-влево — другая комната.
// В окне выбора брони тянется бронь этой заявки; в журнале — свои брони. Правила проверяются как при нажатии:
// красное нарушение — бронь возвращается на место с объяснением.
let jDrag = null, jDragged = false;
// Перетаскивание брони «по сетке», как в календарях-CRM:
// по вертикали — шаг 30 минут (блок прыгает по получасам, а не плывёт);
// по горизонтали — остаётся в своей комнате, пока палец/мышь не зайдёт в соседнюю колонку дальше чем на треть её ширины
// (небольшой сдвиг вбок ничего не меняет), тогда блок прилипает к соседней комнате.
const J_SWITCH = 0.33;
function jDropTarget(e, d) {
  const cur = d.cols[d.ci], x = e.clientX;
  let ci = d.ci;
  d.cols.forEach((r, i) => {
    if (i === d.ci) return;
    const into = i > d.ci ? (x - r.left) / r.width : (r.right - x) / r.width;   // насколько зашли в колонку
    if (x >= r.left && x <= r.right && into >= J_SWITCH) ci = i;
  });
  if (x < d.cols[0].left || x > d.cols[d.cols.length - 1].right) ci = x < cur.left ? 0 : d.cols.length - 1;
  const steps = Math.round((e.clientY - d.y) / J_PX / 30);
  const min = Math.max(J_OPEN, Math.min(J_CLOSE - d.len, d.start + steps * 30));
  const col = d.colEls[ci];
  return { col, ci, room: col?.dataset.room, time: fromMin(min), dx: d.cols[ci].left - cur.left, dy: (min - d.start) * J_PX };
}
// сдвинуть выбор брони: комнату from заменить на to, время — для всех комнат брони
function moveSel(sel, from, to, time) {
  if (to !== from) {
    if (sel.rooms.includes(to)) return "В этой комнате уже стоит эта же бронь";
    sel.rooms = (state.meta.rooms || []).filter((r) => r === to || (r !== from && sel.rooms.includes(r)));
    if (sel.rh[from]) { sel.rh[to] = sel.rh[from]; delete sel.rh[from]; }
    if (sel.pk[from]) { sel.pk[to] = sel.pk[from]; delete sel.pk[from]; }
  }
  sel.time = time;
  return "";
}
async function moveOwnBooking(id, from, to, time) {
  const lead = (await api(`/api/leads/${id}`)).lead, sel = pickFromLead(lead);
  if (!sel) return renderJournalDay();
  const err = moveSel(sel, from, to, time);
  if (err) { toast(err); return renderJournalDay(); }
  const rh = Object.fromEntries(sel.rooms.map((r) => [r, sel.rh[r] || 3])), room = sel.rooms.join(MULTI_SEP);
  const { warnings } = await api(`/api/bookings/check?date=${sel.date}&room=${encodeURIComponent(room)}&time=${sel.time}&hours=${encodeURIComponent(hoursParam(rh))}&exclude_id=${id}`);
  const red = warnings.filter((w) => w.level === "red");
  if (red.length) { toast("Не перенесено: " + red.map((w) => w.text).join("; ")); return renderJournalDay(); }
  const r = await api(`/api/leads/${id}`, { method: "PATCH", body: { booking_date: sel.date, booking_time: sel.time, booking_room: room,
    booking_hours: Math.max(...Object.values(rh)), booking_room_hours: rh, booking_room_packages: Object.fromEntries(sel.rooms.filter((x) => sel.pk[x]).map((x) => [x, sel.pk[x]])) } });
  if (typeof updateRow === "function") updateRow(r.lead);
  if (warnings.length) toast("Перенесено. " + warnings.map((w) => esc(w.text)).join("; "));   // жёлтые предупреждения — не запрет
  api(`/api/leads/${id}/tg-flush`, { method: "POST" }).catch(() => {});   // перенос в журнале — сразу в Telegram
  toast(`Бронь перенесена: ${sel.rooms.join(", ")}, ${sel.time}` + (warnings.length ? ". " + warnings.map((w) => w.text).join("; ") : ""));
  renderJournal();
}
$("#j-grid").addEventListener("pointerdown", (e) => {
  const blk = e.target.closest(".j-b");
  if (!blk || e.button !== 0 || e.target.closest("button, .j-pkgpop") || !blk.dataset.start) return;
  const mine = !!journal.pick && blk.classList.contains("mine");
  if (journal.pick ? !mine : !blk.dataset.own) return;
  const colEls = $$("#j-grid .j-col"), ci = colEls.indexOf(blk.closest(".j-col"));
  jDrag = { blk, mine, x: e.clientX, y: e.clientY, room: blk.closest(".j-col").dataset.room, start: toMin(blk.dataset.start), len: +blk.dataset.len, on: false,
    colEls, ci, cols: colEls.map((c) => c.getBoundingClientRect()) };
});
// Перетаскивание как в YCLIENTS: блок едет точно за курсором (без шагов и задержек),
// а место, куда он встанет, сразу подсвечено в сетке (шаг 30 минут, соседняя комната — после трети её ширины).
// Отпустили — блок встаёт в подсвеченное место. На блоке подпись «Монако · 14:30».
function jDragMove(e) {
  const d = jDrag;
  // блок — за курсором: одна запись transform, без пересчёта вёрстки
  d.blk.style.transform = `translate3d(${e.clientX - d.x}px, ${e.clientY - d.y}px, 0)`;
  const t = jDropTarget(e, d), key = t.ci + "|" + t.time;
  d.t = t;
  if (key === d.key) return;                                       // место то же — подсветку не трогаем
  d.key = key;
  d.slot.style.transform = `translate3d(${t.dx}px, ${t.dy}px, 0)`;
  d.tag.textContent = `${t.room} · ${t.time}`;
}
window.addEventListener("pointermove", (e) => {
  const d = jDrag;
  if (!d) return;
  if (!d.on && Math.hypot(e.clientX - d.x, e.clientY - d.y) < 3) return;
  if (!d.on) {
    d.on = true;
    try { d.blk.setPointerCapture(e.pointerId); } catch { /* старые браузеры */ }
    d.tag = document.createElement("span");
    d.tag.className = "j-dragtag";
    d.blk.appendChild(d.tag);
    // подсветка места: лежит в колонке блока на его месте и сдвигается через transform
    d.slot = document.createElement("div");
    d.slot.className = "j-slot";
    d.slot.style.cssText = `top:${d.blk.offsetTop}px;height:${d.blk.offsetHeight}px`;
    d.blk.parentNode.appendChild(d.slot);
    d.blk.classList.add("dragging");
    $("#j-grid").classList.add("drag-on");                      // пока тащим — кнопки «+ 14:00» не мешают
  }
  e.preventDefault();
  jDragMove(e);
}, { passive: false });
function jDragEnd(d) {
  d.tag?.remove();
  d.slot?.remove();
  d.blk.classList.remove("dragging");
  $("#j-grid").classList.remove("drag-on");
}
window.addEventListener("pointerup", (e) => {
  const d = jDrag;
  jDrag = null;
  if (!d || !d.on) return;
  jDragged = true; setTimeout(() => { jDragged = false; }, 0);
  const t = jDropTarget(e, d);
  jDragEnd(d);
  const same = !t.col || (t.room === d.room && toMin(t.time) === d.start);
  // блок остаётся там, куда его поставили; при запрете правилами — вернётся с объяснением
  d.blk.style.transform = same ? "" : `translate3d(${t.dx}px, ${t.dy}px, 0)`;
  if (same) return;
  if (d.mine) {
    const err = moveSel(journal.pick.sel, d.room, t.room, t.time);
    if (err) { d.blk.style.transform = ""; return pickWarn(err); }
    return pickSave();
  }
  moveOwnBooking(+d.blk.dataset.id, d.room, t.room, t.time).catch((err) => { toast(err.message); renderJournalDay(); });
});
window.addEventListener("pointercancel", () => {
  const d = jDrag;
  jDrag = null;
  if (!d) return;
  jDragEnd(d);
  d.blk.style.transform = "";
});

// Дата брони из карточки: журнал записи поверх карточки. Каждое нажатие сохраняется сразу, кнопки «Готово» нет:
// свободное место — поставить или перенести бронь; то же время в другой комнате — добавить комнату (бронь на 2–3);
// на блоке брони «+3 ч» / «−3 ч» и «✕» (убрать комнату). Закрыть — крестиком или нажатием мимо журнала.
// Если правила не дают поставить — блок полупрозрачный «не сохранено», в панели «Всё равно поставить».
// Журнал переносится в окно и обратно, чтобы не держать две копии.
function pickBooking(lead, cur, onSaved) {
  const dlg = $("#dlg-journal"), j = $(".journal"), home = j.parentElement;
  const sel = pickFromLead(lead);
  const start = cur.date || (lead.holiday_dates || [])[0] || isoDay(serverNow());
  journal.day = parseISO(start); journal.month = new Date(journal.day.getFullYear(), journal.day.getMonth(), 1);
  journal.pick = { leadId: lead.id, lead, sel, saved: true, warnings: [], onSaved, scrollOnce: !!sel };
  $("#jpick-host").appendChild(j); j.classList.add("picking");
  dlg.addEventListener("close", () => { home.appendChild(j); journal.pick = null; j.classList.remove("picking"); }, { once: true });
  dlg.showModal();
  renderJournal(); pickBar();
}
function pickAdd(date, time, room) {
  const p = journal.pick, sel = p.sel;
  const had = sel?.rooms.includes(room) && sel.date === date;
  if (!sel) p.sel = { date, time, rooms: [room], rh: {}, pk: {} };        // новая бронь — всегда 3 часа
  else if (sel.date !== date) p.sel = { ...sel, date, time, rooms: [room], rh: { [room]: Math.max(3, ...Object.values(sel.rh)) }, pk: Object.values(sel.pk)[0] ? { [room]: Object.values(sel.pk)[0] } : {} };
  else {
    if (sel.time !== time) { sel.time = time; if (sel.rooms.length > 1) toast("Все комнаты брони — с одного времени"); }
    if (!sel.rooms.includes(room)) sel.rooms = (state.meta.rooms || []).filter((r) => r === room || sel.rooms.includes(r));   // новая комната — 3 часа
  }
  if (!had && !p.sel.pk[room]) p.ask = room;        // новая комната — сразу спросить пакет
  pickSave();
}
// Мини — только с понедельника по четверг
// …и только в день с будним тарифом (праздник в календаре тарифов — как выходной)
const pkgAllowed = (date) => (state.meta.packages || []).filter((x) => x !== "Мини" || ([1, 2, 3, 4].includes(parseISO(date).getDay()) && !isWeekendDay(date)));
function pickAct(act, room, pkg) {
  if (act === "askpkg") { journal.pick.ask = journal.pick.ask === room ? null : room; return renderJournalDay(); }
  if (act === "pkg") {
    const p = journal.pick;
    p.sel.pk[room] = pkg; p.ask = null;
    p.mixedNow = new Set(p.sel.rooms.map((r) => p.sel.pk[r]).filter(Boolean)).size > 1;
    return pickSave();
  }
  // «+3 ч» и «−3 ч» — только для этой комнаты: Монако может быть на 6 часов, Сингапур на 3
  const sel = journal.pick.sel, h = sel.rh[room] || 3;
  if (act === "plus" && toMin(sel.time) + (h + 3) * 60 > J_CLOSE) return pickWarn("Праздник выходит за часы работы 10:00–22:00");
  if (act === "plus") sel.rh[room] = Math.min(12, h + 3);
  if (act === "minus") sel.rh[room] = Math.max(3, h - 3);
  // продление на час (+5 000 ₽): в будни свободно, в субботу и воскресенье — по согласованию
  if (act === "plus1") {
    if (toMin(sel.time) + (h + 1) * 60 > J_CLOSE || h >= 12) return pickWarn("Праздник выходит за часы работы 10:00–22:00");
    sel.rh[room] = h + 1;
    if (isWeekendDay(sel.date)) journal.pick.note = `Продление комнаты ${room} на час в выходной день. Требуется согласование с Татьяной`;
  }
  if (act === "minus1") sel.rh[room] = Math.max(3, h - 1);
  if (act === "del") { sel.rooms = sel.rooms.filter((r) => r !== room); delete sel.rh[room]; delete sel.pk[room]; if (!sel.rooms.length) journal.pick.sel = null; }
  pickSave();
}
// сохранить сразу: проверка правил, при нарушении — не сохраняем, пока не нажмут «Всё равно поставить»
async function pickSave() {
  const p = journal.pick, sel = p.sel;
  p.warn = false;                       // прошлое предупреждение снимаем: оно относилось к прошлому нажатию
  try {
    if (!sel) {                                   // убрали последнюю комнату — снять бронь (уходит в «Удалённые»)
      if (!p.lead.booking_date) { p.saved = true; return; }
      const r = await api(`/api/leads/${p.leadId}/booking/delete`, { method: "POST" });
      p.lead = r.lead; p.saved = true; p.warnings = []; p.onSaved(r.lead);
      toast("Бронь снята — её можно вернуть из «Удалённых» в журнале");
      return;
    }
    const rh = Object.fromEntries(sel.rooms.map((r) => [r, sel.rh[r] || 3])), maxH = Math.max(...Object.values(rh));
    if (toMin(sel.time) + maxH * 60 > J_CLOSE) { p.sel = pickFromLead(p.lead); return pickWarn("Праздник выходит за часы работы 10:00–22:00"); }
    const room = sel.rooms.join(MULTI_SEP);
    // пакеты по комнатам; Мини в пт–вс недоступен — спросим пакет заново
    const ok = pkgAllowed(sel.date);
    sel.rooms.forEach((r) => { if (sel.pk[r] && !ok.includes(sel.pk[r])) { delete sel.pk[r]; p.ask = r; } });
    const pk = Object.fromEntries(sel.rooms.filter((r) => sel.pk[r]).map((r) => [r, sel.pk[r]]));
    const cnt = new Map(); Object.values(pk).forEach((x) => cnt.set(x, (cnt.get(x) || 0) + 1));
    const { warnings } = await api(`/api/bookings/check?date=${sel.date}&room=${encodeURIComponent(room)}&time=${sel.time}&hours=${encodeURIComponent(hoursParam(rh))}&exclude_id=${p.leadId}`);
    const red = warnings.filter((w) => w.level === "red");
    if (red.length) { p.sel = pickFromLead(p.lead); p.warnings = []; return pickWarn(red.map((w) => esc(w.text))); }
    p.warnings = [];
    const r = await api(`/api/leads/${p.leadId}`, { method: "PATCH", body: { booking_date: sel.date, booking_time: sel.time, booking_room: room, booking_hours: maxH, booking_room_hours: rh,
      booking_room_packages: pk, ...(cnt.size ? { package: fmtPkg(cnt) } : {}) } });
    const before = !Object.keys(p.lead.booking_room_packages || {}).length && p.lead.package;   // выбран кнопками до брони
    p.lead = r.lead; p.saved = true; p.onSaved(r.lead);
    const notes = warnings.map((w) => esc(w.text));
    if (before && cnt.size && before !== fmtPkg(cnt)) notes.unshift(`Ранее был выбран пакет «${esc(before)}». В брони — «${esc(fmtPkg(cnt))}»`);
    if (p.mixedNow) notes.unshift("Выбраны разные пакеты. Требуется согласование с Татьяной");
    if (p.note) notes.unshift(p.note);
    p.note = null;
    p.mixedNow = false;
    p.acked ||= new Set();
    const fresh = notes.filter((t) => !p.acked.has(t));        // подтверждённые кнопкой «Ок» больше не показываем
    if (fresh.length) return pickWarn(fresh, "yellow");
  } catch (err) { toast(esc(err.message)); }
  finally { renderJournalDay(); if (!journal.pick?.warn) pickBar(); }
}
const pickFromLead = (l) => l.booking_date && l.booking_time && l.booking_room
  ? { date: l.booking_date, time: l.booking_time, rooms: splitMulti(l.booking_room), rh: { ...(l.booking_room_hours || {}) }, pk: { ...(l.booking_room_packages || {}) } } : null;
const hoursParam = (rh) => Object.entries(rh).map(([r, h]) => `${r}:${h}`).join(",") || "3";
// бронь этой заявки — обычным цветом (⏳ / ✓) с рамкой «Эта заявка»; не сохранена — полупрозрачная
function pickPreview(room, key, j, y) {
  const p = journal.pick, sel = p?.sel, l = p?.lead;
  if (!sel || sel.date !== key || !sel.rooms.includes(room)) return "";
  const hrs = sel.rh[room] || 3, s0 = toMin(sel.time), len = hrs * 60, paid = l.status === "бронь оплачена" || !!l.prepaid_amount;
  // ранний заезд и продление этой заявки (Андрей 20.12.2026: в окне выбора брони их не было видно)
  const b4 = +($("#l-body [data-k=extra_before] select")?.value ?? l.extra_before ?? 0) || 0;
  const aft = +($("#l-body [data-k=extra_after] select")?.value ?? l.extra_after ?? 0) || 0;
  const info = [l.child_age && `Исполняется ${esc(l.child_age)}`,
    (l.kids || l.adults) && [l.kids && `участников ${esc(l.kids)}`, l.adults && `сопровождающих ${esc(l.adults)}`].filter(Boolean).join(", "),
    l.booking_show && `Шоу: ${esc(l.booking_show)}`,
    l.prepaid_amount ? `Предоплата ${(+l.prepaid_amount).toLocaleString("ru-RU")} ₽` : "", l.manager && esc(l.manager)]
    .filter(Boolean).map((x) => `<div>${x}</div>`).join("");
  const cls = !p.saved ? "draft" : paid ? "paid" : l.hold?.expired ? "unpaid expired" : "unpaid hold";
  return `<div class="j-b own mine ${cls}" data-start="${sel.time}" data-len="${len}" style="top:${y(s0)}px;height:${len * J_PX - 2}px">
      <div class="j-h">${sel.time} – ${fromMin(s0 + len)}${sel.rooms.length > 1 ? ` · ${sel.rooms.length} комн.` : ""}<span class="j-hr">${paid ? "✓ " : ""}${hrs} ч<span class="j-acts">${hrs % 3 ? '<button type="button" data-act="minus1" title="Убрать час продления">−1 ч</button>' : ""}${hrs >= 6 ? '<button type="button" data-act="minus" title="Убрать пакет (3 часа)">−3 ч</button>' : ""}<button type="button" data-act="plus1" title="Продлить на час, +5 000 ₽">+1 ч</button><button type="button" data-act="plus" title="Ещё пакет (3 часа)">+3 ч</button><button type="button" data-act="del" title="Убрать эту комнату">✕</button></span></span></div>
${!paid ? holdBadge(l.hold) : ""}
      <button type="button" class="j-pkg ${sel.pk[room] ? "" : "none"}" data-act="askpkg">${sel.pk[room] ? "Пакет «" + esc(sel.pk[room]) + "»" : "Выбрать пакет"} ▾</button>${info}
      <div class="j-who"><b>${esc(l.name || "")}</b> ${esc(l.phone || "")}</div>
</div>
    ${b4 ? `<div class="j-extra" style="top:${y(s0 - b4)}px;height:${b4 * J_PX}px" title="Ранний заезд: комната занята">ранний заезд ${fromMin(s0 - b4)}</div>` : ""}
    ${aft ? `<div class="j-extra" style="top:${y(s0 + len)}px;height:${aft * J_PX}px" title="Продление: комната занята">продление до ${fromMin(s0 + len + aft)}</div>` : ""}
    <div class="j-clean" style="top:${y(s0 + len + aft)}px;height:${j.cleaning_minutes * J_PX}px">уборка</div>
    ${p.ask === room ? `<div class="j-pkgpop" style="top:${y(s0) + 34}px"><b>Пакет для комнаты ${esc(room)}</b><div>${pkgAllowed(sel.date).map((x) => {
      const col = TAB_COLORS[x] || NEUTRAL;
      return `<button type="button" data-act="pkg" data-p="${esc(x)}" class="${sel.pk[room] === x ? "on" : ""}" style="--c:${col[0]};--cf:${col[1]}"><i></i>${esc(x)}</button>`;
    }).join("")}</div>${pkgAllowed(sel.date).includes("Мини") ? "" : '<small>Мини — только с понедельника по четверг</small>'}</div>` : ""}`;
}
function pickBar() {
  const p = journal.pick, sel = p?.sel, bar = $("#jpick-bar");
  if (!p) return;
  if (!sel) { bar.innerHTML = '<span class="muted">Нажмите на свободное место — бронь поставится сразу. Ещё комната в то же время — бронь на несколько комнат.</span>'; return; }
  bar.innerHTML = `<span class="muted small">Свободное место — перенести бронь; то же время в другой комнате — добавить комнату; на блоке «+3 ч», «✕».</span>`;
}
// предупреждение крупно и «Ок»: красное — бронь не поставлена (остаётся прежней), жёлтое — поставлена, но обратите внимание
function pickWarn(texts, level = "red") {
  const p = journal.pick;
  p.warn = true;
  const icon = `<svg class="jw-ic ${level}" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4 21 20H3z"/><path d="M12 10v4M12 17v.01"/></svg>`;
  // каждое предупреждение — своей строкой: значок, крупный заголовок, пояснение («Требуется согласование…») мельче
  const rows = [].concat(texts).map((t) => {
    const [title, ...rest] = t.split(/\. (?=Требуется|Удобнее|Если )/);
    return `<div class="jw-row">${icon}<div><b>${title}</b>${rest.length ? `<span>${rest.join(". ")}</span>` : ""}</div></div>`;
  }).join("");
  $("#jpick-bar").innerHTML = `<div class="jw-list">${rows}</div><button type="button" class="btn primary" id="jpick-ok">Ок</button>`;
  $("#jpick-ok").onclick = () => { p.warn = false; if (level !== "red") [].concat(texts).forEach((t) => (p.acked ||= new Set()).add(t)); pickBar(); };
  renderJournalDay();
}
// закрыть: крестик или нажатие мимо журнала (на затемнение)
$("#dlg-journal").addEventListener("click", (e) => { if (e.target.id === "dlg-journal") e.target.close(); });
$("#dlg-journal").addEventListener("click", (e) => { if (e.target.closest("[data-close]")) $("#dlg-journal").close(); });

// Новая заявка сразу с бронью: из журнала
async function openNewLead(booking) {
  await $("#btn-new").onclick();
  const f = $("#new-form");
  for (const [k, v] of Object.entries(booking)) f.elements[k].value = v;
  const d = parseISO(booking.booking_date);
  const { warnings } = await api(`/api/bookings/check?date=${booking.booking_date}&room=${encodeURIComponent(booking.booking_room)}&time=${booking.booking_time}`);
  const box = $("#n-booking");
  box.innerHTML = `<b>Бронь: ${booking.booking_room}, ${WEEKDAYS_SHORT[d.getDay()]} ${fmtDate(booking.booking_date)}, ${booking.booking_time}–${fromMin(toMin(booking.booking_time) + 180)}</b>${warningsHTML(warnings) || '<div class="bw ok">✓ Правила соблюдены</div>'}`;
  box.classList.remove("hidden");
  $("#n-dates .dates").dataset.dates = booking.booking_date;
  $("#n-dates .dates-field").textContent = fmtDate(booking.booking_date);
}

function warningsHTML(list) {
  return (list || []).map((w) => `<div class="bw ${w.level}">${w.level === "red" ? "⛔" : "⚠️"} ${esc(w.text)}</div>`).join("");
}

function historyLine(h) {
  let text = `${esc(h.field)}: ${esc(h.old)} → ${esc(h.new)}`;
  if (h.field === "booking_deleted") {
    let b = {};
    try { b = JSON.parse(h.old || "{}"); } catch {}
    text = `🗑 удалена бронь: ${esc([b.booking_room, b.booking_date && fmtDate(b.booking_date), b.booking_time].filter(Boolean).join(", "))}`;
  }
  if (h.field === "booking_restored") text = "↩ бронь возвращена из удалённых";
  if (h.field === "merged") {
    let m = {};
    try { m = JSON.parse(h.new || "{}"); } catch {}
    text = `⧉ клиент оставил ещё заявку (${esc(siteLabel(m.channel || ""))}${m.form ? " · " + esc(m.form) : ""}) — объединена с этой`;
  }
  if (h.field === "handover") text = `↪ перенесена с предыдущей смены автоматически: ${esc(h.old || "без менеджера")} → ${esc(h.new)}`;
  if (h.field === "action") text = `✓ ${esc(actionText(h.old, h.new))}`;
  if (h.field === "viewed") text = `карточка была открыта ${fmtDur(+h.new)}`;
  if (h.field === "lead_deleted") text = `🗑 заявка удалена (была «${esc(h.old)}»)`;
  if (h.field === "lead_restored") text = `↩ заявка возвращена, статус «${esc(h.new)}»`;
  return `<div>${fmtDT(h.at)} · ${esc(h.user)} · ${text}</div>`;
}

// ------------------------------------------------------------ удалённые брони
async function renderDeleted() {
  const list = await api("/api/bookings/deleted");
  $("#del-list").innerHTML = list.length ? `<table class="list"><tr><th>Бронь</th><th>Клиент</th><th>Менеджер</th><th>Удалил</th><th></th></tr>${list.map((x) => {
    const d = x.booking_date ? parseISO(x.booking_date) : null;
    return `<tr><td><b>${esc(x.booking_room || "—")}</b><br>${d ? WEEKDAYS_SHORT[d.getDay()] + " " + fmtDate(x.booking_date) : "без даты"}, ${esc(x.booking_time || "—")}${x.package ? "<br>" + esc(x.package) : ""}</td>
      <td>${esc(x.name || "")}<br><span class="muted small">${esc(x.phone)}</span></td><td>${esc(x.manager || "—")}</td>
      <td>${esc(x.deleted_by)}<br><span class="muted small">${fmtDT(x.deleted_at)}</span></td>
      <td><button type="button" class="btn" data-restore="${x.event_id}" ${x.has_booking ? 'disabled title="У заявки уже другая бронь"' : ""}>Вернуть</button><div class="del-warn" id="dw-${x.event_id}"></div></td></tr>`;
  }).join("")}</table>` : '<p class="muted">Удалённых броней нет.</p>';
}
$("#j-deleted").onclick = async () => { await renderDeleted(); $("#dlg-deleted").showModal(); };
$("#del-list").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-restore]");
  if (!b) return;
  const id = b.dataset.restore, force = b.dataset.force === "1";
  const r = await fetch(`/api/bookings/deleted/${id}/restore${force ? "?force=true" : ""}`, { method: "POST", credentials: "same-origin" });
  const data = await r.json().catch(() => ({}));
  if (r.status === 409 && data.conflict) {
    $(`#dw-${id}`).innerHTML = warningsHTML(data.warnings);
    b.textContent = "Всё равно вернуть"; b.dataset.force = "1"; b.classList.add("danger");
    return;
  }
  if (!r.ok) return toast(esc(data.detail || "Не получилось вернуть"));
  toast("Бронь возвращена в журнал");
  await renderDeleted();
  renderJournal();
});

// подпись ползунка времени обновляется при движении
document.addEventListener("input", (e) => {
  if (!e.target.matches?.('input[type=range].seg-other')) return;
  const v = +e.target.value, lab = e.target.parentElement.querySelector(".seg-range-label");
  if (lab) lab.textContent = `${fromMin(v)}–${fromMin(v + 180)}`;
});

// окно заявки: клик мимо окна закрывает его; перед закрытием дописываем несохранённое
$("#dlg-lead").addEventListener("click", (e) => {
  const d = e.currentTarget, r = d.getBoundingClientRect();
  if (e.target === d && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) d.close();
});
$("#dlg-lead").addEventListener("close", async () => {
  if (state.flushLead) { const f = state.flushLead; state.flushLead = null; await f(); }
  const lid = +$("#l-body").dataset.lead;
  if (lid) api(`/api/leads/${lid}/tg-flush`, { method: "POST" }).catch(() => {});   // итог брони — в Telegram
  const v = await endView();
  // поработал с карточкой, а действие не отметил — спрашиваем один раз при закрытии
  if (!v || !v.can || v.acted || v.sec < 10) return;
  const l = (await api(`/api/leads/${v.id}`).catch(() => null))?.lead;
  if (l && (l.group === "new" || l.group === "act") && l.status !== "бронь оплачена") askAction(l, true); else loadLeads();
});


// ------------------------------------------------------------ итоги менеджеров (только владелец)
const team = { month: null, from: "", to: "", mode: "month" };   // mode: today | month | range
const MONTH_IN = ["в январе", "в феврале", "в марте", "в апреле", "в мае", "в июне", "в июле", "в августе", "в сентябре", "в октябре", "в ноябре", "в декабре"];
const pctTxt = (v) => (v == null ? "—" : v + "%");
const minTxt = (v) => (v == null ? "—" : v < 60 ? v + " мин" : v < 1440 ? Math.floor(v / 60) + " ч " + (v % 60 ? (v % 60) + " мин" : "") : Math.round(v / 1440) + " дн");
function delta(cur, prev, unit = "%", lowerBetter = false) {
  if (cur == null || prev == null || cur === prev) return "";
  const d = cur - prev, good = lowerBetter ? d < 0 : d > 0;
  return `<span class="t-delta ${good ? "up" : "down"}">${d > 0 ? "+" : "−"}${Math.abs(d)}${unit}</span>`;
}
// пакеты менеджера одной строкой: «Премиум 2 · Медиум 1» (только те, что продал)
const pkgLine = (p) => {
  const s = Object.entries(p || {}).filter(([, n]) => n).map(([k, n]) => `${k} ${n}`).join(" · ");
  return s ? `<small class="t-pkg-line">${s}</small>` : "";
};

// пакеты столбиком справа от броней в карточке менеджера: «Премиум 3»
const pkgList = (p, m = {}) => {
  const rows = Object.entries(p || {}).filter(([, n]) => n).map(([k, n]) => `<div><span>${esc(k)}</span><b>${n}</b></div>`);
  if (m.cancel_keep) rows.push(`<div title="Праздник отменили, предоплата осталась у нас"><span>Отмена</span><b>${m.cancel_keep}</b></div>`);
  if (m.no_package) rows.push(`<div class="nopk" title="Пакет не выбран в журнале"><span>Без пакета</span><b>${m.no_package}</b></div>`);
  return rows.length ? `<div class="tf-pk">${rows.join("")}</div>` : "";
};

// пакетов всего: бронь на две комнаты — 2 пакета
const pkSum = (p) => Object.values(p || {}).reduce((a, b) => a + b, 0);
const pkWord = (k) => k % 10 === 1 && k % 100 !== 11 ? "пакет" : k % 10 >= 2 && k % 10 <= 4 && (k % 100 < 12 || k % 100 > 14) ? "пакета" : "пакетов";

async function renderTeam() {
  const now = serverNow();
  team.month ||= `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
  const q = team.mode === "month" ? "month=" + team.month : `date_from=${team.from}&date_to=${team.to}`;
  const { cur, prev, paid_moves: moves = [], cancels = [] } = await api("/api/manager-stats?" + q);
  const [y, mo] = team.month.split("-").map(Number);
  // заголовок: «Сегодня | Декабрь» и календарик; стрелки листают месяцы, когда выбран месяц
  $("#t-month").textContent = new Date(y, mo - 1, 1).toLocaleDateString("ru-RU", { month: "long" }).replace(/^./, (c) => c.toUpperCase()) + (y !== now.getFullYear() ? " " + y : "");
  $$("#t-quick [data-tq]").forEach((b) => b.classList.toggle("on", b.dataset.tq === team.mode));
  $("#t-head-month").classList.toggle("is-month", team.mode === "month");
  const dm = (d) => fmtDate(d).slice(0, 5);
  $("#t-range").innerHTML = CAL_ICON_BIG + (team.mode === "range" ? (team.from === team.to ? dm(team.from) : `${dm(team.from)} – ${dm(team.to)}`) : "");
  $("#t-range").classList.toggle("on", team.mode === "range");
  // подписи: «в декабре» / «сегодня» / «за 01.12–07.12»; сравнение — «ноябрь» / «вчера» / «24.11–30.11»
  const span = (a, b) => (a === b ? dm(a) : `${dm(a)}–${dm(b)}`);
  const monIn = team.mode === "month" ? MONTH_IN[mo - 1] : team.mode === "today" ? "сегодня" : "за " + span(cur.from, cur.to);
  const t = cur.total, pt = prev.total;
  // под каждой цифрой — значение прошлого периода для сравнения: «ноябрь: 45» (Андрей, 06.12.2026)
  const prevName = team.mode === "month" ? new Date(y, mo - 2, 1).toLocaleDateString("ru-RU", { month: "long" })
    : team.mode === "today" ? "вчера" : span(prev.from, prev.to);
  const pm = (v) => `<small class="t-prev">${prevName}: ${v ?? "—"}</small>`;
  const kpi = (label, val, sub = "") => `<div class="t-kpi"><span>${label}</span><b>${val}</b>${sub}</div>`;
  const bar = (v, color) => `<div class="t-bar"><i style="width:${Math.max(0, Math.min(100, v || 0))}%;background:${color}"></i></div>`;
  const prevOf = (id) => prev.managers.find((x) => x.id === id) || {};
  const rows = cur.managers.filter((m) => m.leads || m.active);
  // сигнал руководителю: оплаченную бронь перенесли или сняли после дня оплаты (или пытались)
  const alarm = moves.length ? `
    <div class="t-alarm"><h3>⚠️ Переносы оплаченных броней ${monIn}: ${moves.length}</h3>
      <p class="muted small">День оплаты определяет, в каком месяце бронь засчитана. Менеджеры и администраторы прошедший день оплаты менять не могут.</p>
      <ul>${moves.map((x) => `<li><a href="#" data-open-lead="${x.lead_id}">№${x.lead_id} ${esc(x.name)}</a> · ${esc(x.what)}
        <span class="muted small">— ${esc(x.who)}, ${new Date(x.at).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })}${x.manager ? ", менеджер " + esc(x.manager) : ""}</span></li>`).join("")}</ul></div>` : "";
  const cRow = (x) => `<li><a href="#" data-open-lead="${x.lead_id}">№${x.no} ${esc(x.name || "")}</a>
      <span class="muted small">${x.party ? "праздник " + fmtDate(x.party).slice(0, 5) + " · " : ""}${x.amount ? Number(x.amount).toLocaleString("ru-RU") + " ₽ · " : ""}${esc(x.manager)}</span></li>`;
  const keep = cancels.filter((x) => x.kind === "keep"), refund = cancels.filter((x) => x.kind === "refund");
  const cancelBlock = cancels.length ? `
    <div class="t-cancels"><h3>Отказы ${monIn}: ${cancels.length}</h3>
      <div class="t-cancel-cols">
        <div class="keep"><h4>Без возврата: ${keep.length}</h4><p class="muted small">предоплата у нас — бронь засчитана менеджеру</p><ul>${keep.map(cRow).join("") || '<li class="muted small">нет</li>'}</ul></div>
        <div class="refund"><h4>С возвратом: ${refund.length}</h4><p class="muted small">предоплату вернули — бронь не засчитана</p><ul>${refund.map(cRow).join("") || '<li class="muted small">нет</li>'}</ul></div>
      </div></div>` : "";
  $("#team").innerHTML = `
    <h3 class="t-sec">Брони</h3>
    <div class="t-kpis t-book">
      <div class="t-kpi t-sold">
        <span>Оформлено броней (пакетов) ${monIn} на любые даты</span>
        <b>${t.sold} <em>(${pkSum(t.packages)})</em></b>
        ${pm(`${pt.sold} (${pkSum(pt.packages)})`)}
        <div class="t-pk4">${Object.entries(t.packages || {}).map(([k, n]) => `<div><b>${n}</b><span>${k}</span></div>`).join("")}</div>
      </div>
      ${kpi(`Праздников | пакетов ${monIn}`, `${t.party} <em class="t-sep">|</em> ${t.party_packages ?? t.party}`, `<small>оплаченные брони с датой ${team.mode === "month" ? monIn : "праздника в эти дни"}${t.hold ? ` · ещё ${t.hold} без предоплаты` : ""}</small>${pm(`${pt.party} | ${pt.party_packages ?? pt.party}`)}`)}
    </div>
    <h3 class="t-sec">Заявки, поступившие ${monIn}</h3>
    <div class="t-kpis">
      ${kpi("Заявок", t.leads, pm(pt.leads))}
      ${kpi("Квалифицированных", t.qualified, `<small>${pctTxt(t.leads ? Math.round(t.qualified / t.leads * 100) : null)} от заявок</small>${pm(pt.qualified)}`)}
      ${kpi("Конверсия в бронь", pctTxt(t.conversion), `<small>оплаченные брони ÷ квалиф.</small>${pm(pctTxt(pt.conversion))}`)}
      ${kpi("Обработка, медиана", minTxt(t.speed_median_min), pm(minTxt(pt.speed_median_min)))}
      ${kpi("Качество карточки", pctTxt(t.quality), pm(pctTxt(pt.quality)))}
      ${kpi("Отзывы", pctTxt(t.review_share), `<small>${t.reviews} из ${t.holidays_past} прошедших</small>`)}
    </div>
    <div class="t-grid">${rows.map((m) => {
      const p = prevOf(m.id);
      return `<article class="t-card">
        <header><i style="background:${esc(m.color)}"></i><h3>${esc(m.name)}</h3><span class="muted small">${m.leads} заяв.</span></header>
        <div class="t-hero"><b>${pctTxt(m.conversion)}</b><span>конверсия в бронь · ${prevName}: ${pctTxt(p.conversion)}</span></div>
        <div class="t-fun2">
          <div class="tf-l"><b class="${String(m.leads).length + String(m.qualified).length >= 6 ? "is-xl" : String(m.leads).length + String(m.qualified).length >= 5 ? "is-l" : ""}"><i>${m.leads}</i><em>|</em>${m.qualified}</b><span>заявок | квалиф.</span></div>
          <div class="tf-r"><div class="tf-bk"><b>${m.units}</b><span>${pkWord(m.units)}</span></div>${pkgList(m.packages, m)}</div>
        </div>
        <dl>
          <dt>Скорость обработки</dt><dd>${minTxt(m.speed_median_min)} <span class="t-prev-i">${prevName}: ${minTxt(p.speed_median_min)}</span></dd>
          <dd class="t-sub">${m.processed} из ${m.leads} обработаны · ${pctTxt(m.fast_share)} за первый час</dd>
          <dt>Качество карточки</dt><dd>${pctTxt(m.quality)} <span class="t-prev-i">${prevName}: ${pctTxt(p.quality)}</span></dd>${bar(m.quality, "#1d1d1f")}
          ${m.often_missing.length ? `<dd class="t-sub">Чаще пусто: ${m.often_missing.map(esc).join(", ")}</dd>` : ""}
          <dt>Отзывы</dt><dd>${pctTxt(m.review_share)}</dd>${bar(m.review_share, "#34c759")}
          <dd class="t-sub">${m.reviews} из ${m.holidays_past} прошедших праздников</dd>
        </dl></article>`;
    }).join("") || '<p class="muted">В этом месяце заявок нет.</p>'}</div>
    <div class="t-two">
      <section class="t-card"><h3>По источникам</h3>${cur.sources.length ? `<table class="t-tab"><tr><th></th><th>Заявок</th><th>Стали бронью</th></tr>${cur.sources.map((x) => `<tr class="t-src" data-src="${x.source_id}" title="Показать эти заявки"><td>${esc(x.name)}</td><td>${x.leads}</td><td>${x.booked}</td></tr>`).join("")}</table>` : '<p class="muted">Заявок нет</p>'}</section>
      <section class="t-card"><h3>Причины отказа</h3>${cur.refusals.length ? `<table class="t-tab">${cur.refusals.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${v}</td></tr>`).join("")}</table>` : '<p class="muted">Отказов нет</p>'}</section>
    </div>
    ${cancelBlock}
    ${alarm}
    <details class="t-rules"><summary>Как считается</summary>
      <p><b>Оформлено броней</b> — брони, предоплату по которым внесли в этом месяце, на праздник в любом месяце. <b>Праздников в месяце</b> — оплаченные брони с датой праздника в этом месяце, когда бы их ни оформили; «+N» — ещё держат время без предоплаты.</p>
      <p><b>Квалифицированная заявка</b> — все, кроме статусов: ${cur.rules.unqualified.map(esc).join(", ")}.</p>
      <p><b>Пакеты у сотрудника</b> — как в зарплате: бронь на две комнаты — 2 пакета. Поэтому пакетов бывает больше, чем броней вверху сводки.</p>
      <p><b>Бронь засчитывается в месяце оплаты</b> — когда внесли предоплату, даже если заявка пришла раньше, а праздник позже. <b>Конверсия</b> — брони, оплаченные в этом месяце ÷ квалифицированные заявки этого месяца (заявки — по дате поступления, у менеджера, который ведёт их сейчас).</p>
      <p><b>Обработанная заявка</b> — заполнены ${cur.rules.processed.map(esc).join(", ")}. Скорость — сколько прошло от поступления до этого момента (медиана: половина заявок быстрее, половина медленнее).</p>
      <p><b>Качество карточки</b> — доля заполненных полей у квалифицированных заявок: ${cur.rules.quality.map(esc).join(", ")}; у броней ещё ${cur.rules.quality_booking.map(esc).join(", ")}.</p>
      <p><b>Отзывы</b> — у скольких броней с уже прошедшим праздником заполнен отзыв. Под цифрами — значение прошлого месяца.</p>
    </details>`;
  $$("#team [data-open-lead]").forEach((a) => (a.onclick = (e) => { e.preventDefault(); openLead(+a.dataset.openLead); }));
  $$("#team .t-src").forEach((tr) => (tr.onclick = () => {
    // заявки этого источника за месяц сводки — в «Заявках», таблицей (там видны все, не только рабочие колонки)
    $("#f-source").value = tr.dataset.src;
    $('#tabs [data-tab="leads"]').click();
    $('#f-view [data-v="table"]')?.click();
    setPeriod(cur.from, cur.to);   // тот же период, что в сводке
  }));
}
$("#t-prev").onclick = () => { const [y, m] = team.month.split("-").map(Number); const d = new Date(y, m - 2, 1); team.month = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; team.mode = "month"; renderTeam(); };
$("#t-next").onclick = () => { const [y, m] = team.month.split("-").map(Number); const d = new Date(y, m, 1); team.month = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; team.mode = "month"; renderTeam(); };
$("#t-quick").addEventListener("click", (e) => {
  const b = e.target.closest("[data-tq]");
  if (!b) return;
  const n = serverNow();
  if (b.dataset.tq === "today") { team.mode = "today"; team.from = team.to = isoDay(n); }
  else team.mode = "month";
  renderTeam();
});
$("#t-range").onclick = (e) => {
  e.stopPropagation();
  openRange($("#t-range"), $("#t-range-pop"), team.mode === "range" ? team.from : `${team.month}-01`, (a, b) => { Object.assign(team, { mode: "range", from: a, to: b }); renderTeam(); });
};
bindRangePop($("#t-range-pop"));


// ------------------------------------------------------------ зарплата (разработчик и директор, 09.12.2026)
// Смена — 1 000 ₽; оформленные брони по дню оформления: первые 2 брони дня — по 500 ₽, с 3-й брони дня — по 3 000 ₽.
const sal = { month: null };
async function renderSalary() {
  const now = serverNow();
  sal.month ||= `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
  const [y, mo] = sal.month.split("-").map(Number);
  $("#s-month").textContent = new Date(y, mo - 1, 1).toLocaleDateString("ru-RU", { month: "long", year: "numeric" }).replace(" г.", "");
  const r = await api("/api/salary?month=" + sal.month);
  const rub = (x) => (x || 0).toLocaleString("ru-RU") + " ₽", n = (x) => (x || 0).toLocaleString("ru-RU");
  const R = r.rates, word = (k, a, b, c) => (k % 10 === 1 && k % 100 !== 11 ? a : k % 10 >= 2 && k % 10 <= 4 && (k % 100 < 12 || k % 100 > 14) ? b : c);
  const card = (m) => `
    <article class="sal-card">
      <header class="sal-head"><span class="sal-dot" style="background:${esc(m.color || "#5b4be8")}"></span><b>${esc(m.name)}</b></header>
      <div class="sal-big">
        <div><b>${m.shifts}</b><span>${word(m.shifts, "смена", "смены", "смен")}</span></div>
        <div><b>${m.sold}</b><span>${word(m.sold, "бронь", "брони", "броней")}</span></div>
        <div><b>${m.conversion == null ? "—" : m.conversion + "%"}</b><span>квалиф. → бронь</span></div>
      </div>
      <p class="sal-pk">${m.sold} ${word(m.sold, "бронь", "брони", "броней")} <span>(${Object.entries(m.packages || {}).map(([k, c]) => `${k} ${c}`).join(" · ")}${m.cancel_keep ? ` · отмена без возврата ${m.cancel_keep}` : ""}${m.no_package ? ` · <b class="sal-red">без пакета ${m.no_package}</b>` : ""})</span></p>
      <div class="sal-calc">
        <div><span>${m.shifts} ${word(m.shifts, "смена", "смены", "смен")} × ${n(R.shift)} ₽</span><b>${rub(m.pay_shifts)}</b></div>
        <div><span>${m.cheap} ${word(m.cheap, "бронь", "брони", "броней")} × ${n(R.cheap)} ₽ <i>первые ${R.cheap_per_day * m.shifts}: ${R.cheap_per_day} × ${m.shifts} ${word(m.shifts, "смена", "смены", "смен")}</i></span><b>${rub(m.pay_cheap)}</b></div>
        ${(m.over || []).filter((o) => o.rate).map((o) => `<div><span>${o.count} × ${n(o.rate)} ₽ <i>сверх плана · ${esc(o.package)}</i></span><b>${rub(o.sum)}</b></div>`).join("")}
        ${(m.corrections || []).map((c) => `<div class="sal-corr"><span>Перерасчёт за ${new Date(c.month + "-01").toLocaleDateString("ru-RU", { month: "long" })} <i>${c.leads.map((x) => `№${x.no} ${esc(x.name || "")} — отмена ${x.kind === "keep" ? "без возврата" : "с возвратом"}`).join("; ")}</i></span><b>${c.sum < 0 ? "−" : ""}${rub(Math.abs(c.sum))}</b></div>`).join("")}
        ${m.cancel_keep ? `<div class="sal-cancel keep"><span><b>${m.cancel_keep}</b> ${word(m.cancel_keep, "отмена", "отмены", "отмен")} без возврата <i>засчитана как бронь, по ${n(R.cheap)} ₽</i></span></div>` : ""}
        ${m.cancel_refund ? `<div class="sal-cancel refund"><span><b>${m.cancel_refund}</b> ${word(m.cancel_refund, "отмена", "отмены", "отмен")} с возвратом <i>не засчитывается</i></span></div>` : ""}
        ${m.no_package ? `<div class="sal-nopkg"><span><b>${m.no_package}</b> ${word(m.no_package, "бронь", "брони", "броней")} без пакета <i>выберите пакет в журнале — тогда посчитается</i></span><b>?</b></div>` : ""}
      </div>
      <footer class="sal-total"><span>Зарплата</span><b>${rub(m.total)}</b></footer>
    </article>`;
  $("#salary").innerHTML = `
    <div class="sal-fund"><div><span>Фонд зарплаты ${MONTH_IN[mo - 1]}</span><b>${rub(r.fund)}</b></div>
      <p class="muted small">Смена по расписанию — ${n(R.shift)} ₽. Брони — по дню оформления (предоплаты): по ${n(R.cheap)} ₽ — первые ${R.cheap_per_day} брони на каждую смену за период (3 смены — ${R.cheap_per_day * 3} броней), брони сверх этого — по пакету, начиная с самых дорогих: Премиум — ${n(R.over["Премиум"])} ₽, Медиум — ${n(R.over["Медиум"])} ₽, Стандарт — ${n(R.over["Стандарт"])} ₽, Мини — ${n(R.over["Мини"])} ₽. Отменённый праздник без возврата предоплаты — 500 ₽, в очереди после Мини, в месяце отмены; с возвратом — не засчитывается. Если бронь уже оплатили менеджеру в прошлом месяце, тот месяц считается заново без неё, а разница удерживается строкой «Перерасчёт». Бронь без пакета сверх плана не оплачивается, пока в журнале не выбран пакет. Бронь считается по пакетам: «Премиум + Медиум» — 2 брони. Конверсия — из квалифицированных заявок месяца в брони.</p></div>
    <div class="sal-grid">${r.managers.map(card).join("") || '<p class="muted">Нет менеджеров со сменами или бронями в этом месяце.</p>'}</div>`;
}
$("#s-prev").onclick = () => { const [y, m] = sal.month.split("-").map(Number); const d = new Date(y, m - 2, 1); sal.month = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; renderSalary(); };
$("#s-next").onclick = () => { const [y, m] = sal.month.split("-").map(Number); const d = new Date(y, m, 1); sal.month = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; renderSalary(); };


// ------------------------------------------------------------ калькулятор стоимости в карточке
const NO_ADULT_FEE = "без доплаты за сопровождающих";   // метка заявки: доплату за сопровождающих убрали крестиком
// Цены — state.meta.prices (как на сайте). Считает по брони: пакет каждой комнаты, длительность, гости, шоу.
function calcLead(l) {
  const P = state.meta.prices, pk = l.booking_room_packages || {}, rh = l.booking_room_hours || {};
  const rooms = splitMulti(l.booking_room).filter((r) => pk[r]);
  const quick = !(l.booking_date && rooms.length);                   // брони нет — считаем по пакету из кнопок
  if (quick && !parsePkg(l.package).size) return null;
  const day = quick ? quickDate(l) : l.booking_date;
  const weekend = day ? isWeekendDay(day) : false, money = (x) => x.toLocaleString("ru-RU") + " ₽";
  const lines = [], add = (text, sum) => { lines.push([text, sum]); };
  // пакеты: 6 часов в комнате — два пакета; час сверх — продление
  const cnt = new Map(); let extraHours = 0;
  if (quick) parsePkg(l.package).forEach((n, name) => { if (state.meta.prices.packages[name]) cnt.set(name, n); });
  else rooms.forEach((r) => { const h = rh[r] || 3; cnt.set(pk[r], (cnt.get(pk[r]) || 0) + Math.floor(h / 3)); extraHours += h % 3; });
  if (!cnt.size) return null;
  let maxExtra = 0;
  for (const name of state.meta.packages) {
    const n = cnt.get(name); if (!n) continue;
    const pr = P.packages[name], one = (weekend && pr.weekend) || pr.weekday;   // Мини в выходной — по будней цене, с пометкой
    add(`Пакет «${name}»${n > 1 ? " ×" + n : ""}, ${weekend ? "выходной" : "будни"}${n > 1 ? `: ${n} × ${money(one)}` : ""}`, n * one);
    maxExtra = Math.max(maxExtra, pr.extra);
  }
  if (extraHours) add(`Продление: ${extraHours} ч × ${money(P.extra_hour)}`, extraHours * P.extra_hour);
  // гости: включено 7 участников и 7 сопровождающих на праздник, сколько бы пакетов ни было
  const inc = P.included, kids = +l.kids || 0, adults = +l.adults || 0;
  if (kids > inc) add(`Участники сверх ${inc}: ${kids - inc} × ${money(maxExtra)}`, (kids - inc) * maxExtra);
  // доплату за сопровождающих можно убрать крестиком; поменяли число сопровождающих — снова считается
  const waived = (l.tags || []).includes(NO_ADULT_FEE);
  if (adults > inc && !waived) { add(`Сопровождающие сверх ${inc}: ${adults - inc} × ${money(P.extra_adult)}`, (adults - inc) * P.extra_adult); lines.at(-1).push("adults"); }
  // шоу: в каждый пакет, кроме Мини, включено одно (2 пакета — 2 шоу); Тесла-шоу — всегда доплата
  const shows = splitMulti(l.booking_show), other = shows.filter((x) => x !== "Тесла-шоу");
  const free = [...cnt].reduce((a, [name, n]) => a + (name === "Мини" ? 0 : n), 0), paid = Math.max(0, other.length - free);
  if (shows.includes("Тесла-шоу")) add("Тесла-шоу", P.tesla);
  if (other.length && free) lines.push([`Шоу в пакете: ${Math.min(other.length, free)} из ${free}`, 0]);
  if (paid) add(`Шоу сверх пакета: ${paid} × ${money(P.extra_show)}`, paid * P.extra_show);
  const notes = [];
  if (quick) {
    const one = [...cnt.keys()][0], pr = P.packages[one];
    notes.push(day ? `Предварительно, на ${day.slice(8, 10)}.${day.slice(5, 7)} — дата и время ещё не в журнале`
      : pr.weekend ? `Предварительно, будни. В выходные пакет «${one}» — ${money(pr.weekend)}` : "Предварительно, будни");
    if (day && weekend && !pr.weekend) notes.push(`Пакет «${one}» — только по будням`);
  }
  if (!l.kids || !l.adults) notes.push("Гости не указаны — считаю без доплат за гостей");
  if (adults > inc && waived) notes.push(`За ${adults - inc} сопровождающих сверх ${inc} не берём. Чтобы снова посчитать — измените число сопровождающих`);
  return { lines, total: lines.reduce((a, [, x]) => a + x, 0), notes, money };
}
// Отмена праздника (Андрей 20.12.2026) — только разработчик и директор. Без возврата — предоплата у нас,
// бронь засчитывается менеджеру (без пакета); с возвратом — не засчитывается. Время в журнале освобождается.
function cancelBits(l) {
  const money = l.prepaid_amount ? ` ${Number(l.prepaid_amount).toLocaleString("ru-RU")} ₽` : "";
  if (l.cancel_kind) return `<div class="cancel-note ${l.cancel_kind}"><b>Праздник отменён ${fmtDate(l.cancelled_at.slice(0, 10)).slice(0, 5)}</b> — ${
    l.cancel_kind === "keep" ? `без возврата: предоплата${money} осталась у нас, бронь засчитана менеджеру по 500 ₽` : `с возвратом: предоплату${money} вернули, бронь не засчитана`}</div>`;
  const free = isOwner()
    ? `<label class="free-tag ${l.free ? "on" : ""}"><input type="checkbox" id="l-free" ${l.free ? "checked" : ""}><span>Бесплатная бронь <small>свои, бартер — не считать в статистике и зарплате</small></span><i class="exc-sw"></i></label>`
    : l.free ? '<div class="free-note">Бесплатная бронь — в статистике и зарплате не считается</div>' : "";
  return free + (l.status === "бронь оплачена" ? '<button type="button" class="cancel-btn" id="l-cancel">✕ Отменить бронь</button>' : "");
}
function cancelDialog(l, done, onNo) {
  const box = document.createElement("div");
  box.className = "cancel-dlg";
  box.innerHTML = `<div class="cancel-card"><h3>Вы точно хотите отменить бронь?</h3>
    <p class="muted">${esc(l.name || "Клиент")}${l.booking_date ? ` · ${fmtDate(l.booking_date)}${l.booking_time ? ", " + esc(l.booking_time) : ""}${l.booking_room ? " · " + esc(l.booking_room) : ""}` : ""}. Время в журнале освободится.</p>
    <button type="button" class="cancel-opt keep" data-kind="keep"><b>Да, без возврата</b><span>предоплата остаётся у нас — бронь засчитывается менеджеру по 500 ₽</span></button>
    <button type="button" class="cancel-opt refund" data-kind="refund"><b>Да, с возвратом предоплаты</b><span>деньги возвращаем — бронь не засчитывается</span></button>
    <button type="button" class="btn cancel-no">Нет, оставить</button></div>`;
  (document.querySelector("dialog[open]") || document.body).append(box);   // карточка — в верхнем слое, окно — поверх неё
  box.onclick = async (e) => {
    if (e.target === box || e.target.closest(".cancel-no")) { box.remove(); onNo?.(); return; }
    const kind = e.target.closest("[data-kind]")?.dataset.kind;
    if (!kind) return;
    try {
      const r = await api(`/api/leads/${l.id}/cancel`, { method: "POST", body: { kind } });
      box.remove(); toast(kind === "keep" ? "Бронь отменена, предоплата осталась у нас" : "Бронь отменена с возвратом предоплаты");
      done(r.lead);
    } catch (err) { toast(esc(err.message)); }
  };
}

// Акции в карточке (Андрей 16.12.2026): вместо постоянной экскурсии — окошко с акциями, которые сейчас идут на
// сайте (файл сайта /api/promos.json, панель забирает его сама). У старой заявки видна и её прошедшая акция.
const EXC_TAG = "экскурсия";
const GIFT_ICON = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="8" width="18" height="4" rx="1"/><path d="M12 8v13M19 12v7a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2v-7M7.5 8a2.5 2.5 0 0 1 0-5C10 3 12 8 12 8s2-5 4.5-5a2.5 2.5 0 0 1 0 5"/></svg>';
function promoBox(l) {
  const tags = l.tags || [], now = state.meta.promos || [{ tag: EXC_TAG, title: "Экскурсия + 10 минут катания", when: true }];
  const old = (state.meta.promos_all || []).filter((p) => tags.includes(p.tag) && !now.some((x) => x.tag === p.tag));
  const list = [...now, ...old];
  if (!list.length) return "";
  const dates = (p) => p.party_from ? `праздник ${p.party_from === p.party_to || !p.party_to ? fmtDate(p.party_from).slice(0, 5) : `${fmtDate(p.party_from).slice(0, 5)}–${fmtDate(p.party_to).slice(0, 5)}`}` : "";
  return `<div class="exc-box promo-box"><span class="f-cap">Акции</span>${list.map((p) => {
    const on = tags.includes(p.tag), ended = old.includes(p);
    const sub = [ended ? "акция закончилась" : "", dates(p), p.text].filter(Boolean).join(" · ");
    const row = `<label class="excursion-tag promo-tag ${ended ? "ended" : ""}" title="${esc(p.text || "")}"><input type="checkbox" data-ptag="${esc(p.tag)}" ${on ? "checked" : ""}><span class="exc-ico">${GIFT_ICON}</span><span class="exc-txt">${esc(p.title)}${sub ? `<small>${esc(sub)}</small>` : ""}</span><i class="exc-sw"></i></label>`;
    return row + (p.tag === EXC_TAG ? `<div class="exc-when ${on ? "" : "hidden"} ${l.excursion_at ? "" : "need"}" data-k="excursion_at" data-type="datetime"><span class="f-cap">Дата и время экскурсии</span>${contactPicker(l.excursion_at ? l.excursion_at.slice(0, 16) : "")}</div>` : "");
  }).join("")}</div>`;
}

// Быстрая бронь (Андрей 16.12.2026): календарик справа от пакетов → дата → свободные 3-часовые слоты
// утро / обед / вечер под калькулятором → время → комната. Бронь сохраняется сразу, без журнала.
const quick = { id: null, day: "", open: null, free: null, onBooked: null };
const QS_PARTS = [["Утро", 0, 13 * 60], ["Обед", 13 * 60, 17 * 60], ["Вечер", 17 * 60, 24 * 60]];
function quickInit(l, onBooked) {
  Object.assign(quick, { id: l.id, day: "", open: null, free: null, onBooked });
  const btn = $("#l-qd"), pop = $("#l-qd-pop");
  if (!btn) return;
  // Андрей 16.12.2026: календарик всегда на месте. Та же дата ещё раз — снять: бронь (если есть) или выбранную дату;
  // другая дата — свободное время на неё (у брони — перенос: время → комната).
  btn.closest(".qd-wrap").classList.toggle("hidden", !onBooked);
  bindRangePop(pop);
  btn.onclick = (e) => {
    e.stopPropagation();
    const sel = quick.day || l.booking_date || "";
    openRange(btn, pop, sel || quickDate(l) || isoDay(serverNow()), (d) => d === sel ? quickClear(l) : quickDay(l, d), true);
    if (!pop.classList.contains("hidden") && sel) { rng.start = sel; renderRange(); }      // выбранная дата обведена
  };
  $("#l-slots").onclick = (e) => quickClick(l, e);
  quickSlots(l);
}
async function quickClear(l) {
  if (quick.day && quick.day !== l.booking_date || !l.booking_date) {          // просто выбранная дата — убрать
    Object.assign(quick, { day: "", open: null, free: null });
    pkqRender(l); calcRender(l); return quickSlots(l);
  }
  const drop = async () => {
    try {
      const r = await api(`/api/leads/${l.id}/booking/delete`, { method: "POST" });
      Object.assign(quick, { day: "", open: null, free: null });
      quick.onBooked?.(r.lead); quickSlots(r.lead);
      toast("Бронь снята — вернуть можно в журнале, «Удалённые»");
    } catch (err) { toast("Не снялась: " + esc(err.message)); }
  };
  if (l.status === "бронь оплачена" || l.prepaid_amount) return toast("Бронь с предоплатой. Чтобы снять — нажмите сюда", drop);
  drop();
}
async function quickDay(l, d) {
  Object.assign(quick, { day: d, open: null, free: null });
  pkqRender(l); calcRender(l); quickSlots(l);
  try { quick.free = (await api(`/api/bookings/free?date=${d}&exclude_id=${l.id}`)).rooms; }
  catch (err) { quick.free = {}; toast(esc(err.message)); }
  if (quick.id === l.id && quick.day === d) quickSlots(l);
}
function quickSlots(l) {
  const box = $("#l-slots"); if (!box) return;
  if (!quick.day || quick.id !== l.id || quick.day === l.booking_date) { box.classList.add("hidden"); return; }
  box.classList.remove("hidden");
  const d = parseISO(quick.day), head = `<div class="qs-head"><b>${d.getDate()} ${MONTHS_GEN[d.getMonth()]}, ${WEEKDAYS_SHORT[d.getDay()]}</b><span>${l.booking_date ? "перенос брони" : "свободно, 3 часа"}</span></div>`;
  if (!quick.free) { box.innerHTML = head + '<div class="qs-none">Смотрю журнал…</div>'; return; }
  const byTime = new Map();
  for (const [room, times] of Object.entries(quick.free)) for (const t of times) byTime.set(t, [...(byTime.get(t) || []), room]);
  const times = [...byTime.keys()].sort();
  const rows = QS_PARTS.map(([name, a, b]) => {
    const ts = times.filter((t) => toMin(t) >= a && toMin(t) < b);
    const chips = ts.map((t) => `<button type="button" class="qs-t ${quick.open === t ? "on" : ""}" data-t="${t}"><b>${t}–${fromMin(toMin(t) + 180)}</b><i>${byTime.get(t).map((r) => `<s style="background:${roomColor(r)}" title="${esc(r)}"></s>`).join("")}</i></button>`).join("");
    const pick = ts.includes(quick.open) ? `<div class="qs-rooms">${byTime.get(quick.open).map((r) => `<button type="button" class="qs-r" data-room="${esc(r)}"><s style="background:${roomColor(r)}"></s>${esc(r)}</button>`).join("")}</div>` : "";
    return `<div class="qs-row"><span class="qs-p">${name}</span><div class="qs-ch">${chips || '<span class="qs-none">занято</span>'}</div>${pick}</div>`;
  }).join("");
  box.innerHTML = head + rows;
}
async function quickClick(l, e) {
  const t = e.target.closest("[data-t]")?.dataset.t;
  if (t) { quick.open = quick.open === t ? null : t; return quickSlots(l); }
  const room = e.target.closest("[data-room]")?.dataset.room;
  if (!room || !quick.open) return;
  const bp = Object.values(l.booking_room_packages || {});
  if (l.booking_date && splitMulti(l.booking_room).length > 1) return toast("Бронь на несколько комнат — переносится в журнале");
  const pkg = l.booking_date && bp[0] ? bp[0] : [...parsePkg(l.package).keys()][0];      // перенос — с пакетом брони
  if (!pkg) return toast("Сначала выберите пакет");
  if (!pkgAllowed(quick.day).includes(pkg)) return toast(`Пакет «${pkg}» — только по будням. Выберите другой`);
  const day = quick.day, time = quick.open;
  try {
    const { warnings } = await api(`/api/bookings/check?date=${day}&room=${encodeURIComponent(room)}&time=${time}&hours=${encodeURIComponent(room + ":3")}&exclude_id=${l.id}`);
    const red = warnings.filter((w) => w.level === "red");
    if (red.length) { toast(esc(red[0].text)); return quickDay(l, day); }
    const r = await api(`/api/leads/${l.id}`, { method: "PATCH", body: { booking_date: day, booking_time: time, booking_room: room, booking_hours: 3,
      booking_room_hours: { [room]: 3 }, booking_room_packages: { [room]: pkg }, package: pkg } });
    Object.assign(quick, { day: "", open: null, free: null });
    quick.onBooked?.(r.lead);
    quickSlots(r.lead);
    toast(`Забронировано: ${fmtDate(day)}, ${time}–${fromMin(toMin(time) + 180)}, ${esc(room)} · ${esc(pkg)}`
      + (warnings.length ? ". " + esc(warnings[0].text) : ""));
  } catch (err) { toast("Не сохранилось: " + esc(err.message)); }
}

// Быстрый расчёт (Андрей 16.12.2026): клиент приценивается — менеджер жмёт пакет, калькулятор считает сразу.
// При брони в журнале пакет выбирают заново — он главнее; тогда кнопки только показывают пакет брони.
const quickDate = (l) => l.booking_date || (quick.id === l.id && quick.day) || (l.holiday_dates || [])[0] || "";
function pkqRender(l) {
  const box = $("#l-pkq"); if (!box) return;
  const P = state.meta.prices?.packages || {}, booked = Object.keys(l.booking_room_packages || {}).length > 0;
  const cur = booked ? new Set(Object.values(l.booking_room_packages)) : new Set(parsePkg(l.package).keys());
  const d = quickDate(l), wk = d ? isWeekendDay(d) : null, k = (x) => Math.round(x / 1000) + " т";
  box.innerHTML = (state.meta.packages || []).map((name) => {
    const pr = P[name] || {}, mini = !pr.weekend;
    const price = wk == null ? (mini ? k(pr.weekday) + " будни" : `${k(pr.weekday)} / ${k(pr.weekend)}`)
      : wk && mini ? "только будни" : k(wk ? pr.weekend : pr.weekday);
    // Андрей 16.12.2026: цены на кнопках не нужны — их показывает калькулятор; Мини в выходной — бледный
    const off = wk && mini;
    return `<button type="button" class="pkq ${cur.has(name) ? "on" : ""} ${off ? "off" : ""}" data-pkq="${esc(name)}" title="${esc(price)}" ${booked ? 'aria-disabled="true"' : ""}><b>${esc(name)}</b></button>`;
  }).join("");
  box.onclick = async (e) => {
    const b = e.target.closest("[data-pkq]"); if (!b) return;
    if (booked) return toast("Пакет брони меняется в журнале записи");
    const name = b.dataset.pkq, next = cur.size === 1 && cur.has(name) ? "" : name;   // повторное нажатие — снять
    try {
      const r = await api(`/api/leads/${l.id}`, { method: "PATCH", body: { package: next } });
      Object.assign(l, r.lead); updateRow(r.lead); pkqRender(l); calcRender(l);
    } catch (err) { toast("Не сохранилось: " + esc(err.message)); }
  };
}
function calcRender(l) {
  const box = $("#l-calc"); if (!box) return;
  box.onclick = async (e) => {
    if (!e.target.closest("[data-waive]")) return;
    const tags = (l.tags || []).filter((x) => x !== NO_ADULT_FEE).concat(NO_ADULT_FEE);
    try { const r = await api(`/api/leads/${l.id}`, { method: "PATCH", body: { tags: tags.join(",") } }); Object.assign(l, r.lead); updateRow(r.lead); calcRender(l); }
    catch (err) { toast("Не сохранилось: " + esc(err.message)); }
  };
  const c = calcLead(l);
  box.innerHTML = c
    ? `<div class="calc-lines">${c.lines.map(([t, x, key]) => `<div><span>${esc(t)}</span><b>${x ? c.money(x) : "включено"}${key === "adults" ? '<button type="button" class="calc-x" data-waive="adults" title="Не брать доплату за сопровождающих">✕</button>' : ""}</b></div>`).join("")}${c.notes.map((n) => `<small>${esc(n)}</small>`).join("")}</div>
       <div class="calc-total"><span>Итого</span><b>${c.money(c.total)}</b>${l.prepaid_amount ? `<small>предоплата ${c.money(+l.prepaid_amount)} · к доплате ${c.money(Math.max(0, c.total - l.prepaid_amount))}</small>` : ""}</div>`
    : quick.id === l.id && quick.day ? `<div class="calc-empty calc-pick"><span>Выберите пакет</span></div>`
    : `<div class="calc-empty"><b>Калькулятор</b><span>Выберите пакет — посчитаю стоимость с расшифровкой</span></div>`;
}
