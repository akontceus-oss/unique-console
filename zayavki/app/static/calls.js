"use strict";
// Записи разговоров (ВАТС МегаФон): вкладка разработчика и директора + «История разговоров» в карточке заявки.
// Запись играет прямо на странице: панель сама забирает файл у АТС (/api/calls/<id>/record), скачивать не нужно.

const callsUI = { from: "", to: "", quick: "today", direction: "", kind: "", manager: "", q: "", offset: 0, rows: [], found: 0 };
const CALL_SPEEDS = [1, 1.25, 1.5, 2];
const callDur = (s) => { s = Math.max(0, Math.round(s || 0)); const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60); return (h ? h + ":" + pad(m) : m) + ":" + pad(s % 60); };
const callTalk = (s) => { const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60); return h ? `${h} ч ${m} мин` : `${m} мин`; };
const CALL_ICONS = {
  in: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 7 7 17M7 9v8h8"/></svg>',
  out: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 17 17 7M9 7h8v8"/></svg>',
  play: '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><path d="M8 5.5v13a1 1 0 0 0 1.5.86l10.5-6.5a1 1 0 0 0 0-1.72L9.5 4.64A1 1 0 0 0 8 5.5z"/></svg>',
  pause: '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><rect x="6.5" y="5" width="4" height="14" rx="1.2"/><rect x="13.5" y="5" width="4" height="14" rx="1.2"/></svg>',
  dl: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0-4-4m4 4 4-4M5 19h14"/></svg>',
};

// ------------------------------------------------------------ строка звонка (общая для вкладки и карточки)
function callRowHTML(c, { card = false } = {}) {
  const missed = c.answered === false, out = c.direction === "out";
  const who = card ? "" : `<div class="cr-who">${c.lead_id
    ? `<button type="button" class="cr-lead" data-lead="${c.lead_id}" title="Открыть заявку">${esc(c.client || "Заявка")}</button>`
    : '<span class="muted">нет заявки</span>'}<a class="cr-phone" href="tel:+${esc(c.phone_norm)}">${esc(c.phone)}</a></div>`;
  const state_ = c.status ? (missed ? esc(c.status_text) : "") : esc(c.status_text || "идёт звонок");
  const player = c.has_record ? `
      <div class="cr-player" data-src="${esc(c.record_src)}" data-dur="${c.duration_sec || 0}">
        <button type="button" class="cr-play" aria-label="Прослушать запись" title="Прослушать">${CALL_ICONS.play}</button>
        <div class="cr-track" role="slider" aria-label="Перемотка" tabindex="0"><i></i></div>
        <span class="cr-time">${callDur(c.duration_sec)}</span>
        <button type="button" class="cr-speed" title="Скорость">1×</button>
        <a class="cr-dl" href="${esc(c.record_src)}?dl=1" title="Скачать запись" aria-label="Скачать запись">${CALL_ICONS.dl}</a>
      </div>` : `<div class="cr-player none">${missed || !c.status ? "" : `<span class="cr-time">${callDur(c.duration_sec)}</span>`}<span class="muted small">${missed ? "" : c.status ? "нет записи" : ""}</span></div>`;
  return `<div class="call-row${missed ? " missed" : ""}${card ? " in-card" : ""}" data-call="${c.id}">
      <span class="cr-dir ${out ? "out" : "in"}" title="${out ? "Исходящий" : "Входящий"}">${CALL_ICONS[out ? "out" : "in"]}</span>
      <div class="cr-when"><b>${fmtTime(c.started_at)}</b>${card ? `<span class="muted small">${fmtDate(c.started_at)}</span>` : ""}<span class="cr-kind">${out ? "исходящий" : "входящий"}${state_ ? ` · <em>${state_}</em>` : ""}</span></div>
      ${who}
      <div class="cr-mgr"><span class="cr-spk" title="Кто говорил${c.ats_user ? " · логин в АТС: " + esc(c.ats_user) : ""}">${c.speaker_kind === "manager"
        ? `<i style="background:${esc(c.manager_color || "#8a8f98")}"></i>${esc(c.speaker)}`
        : c.speaker ? `<span class="cr-ats" title="Учётная запись АТС, не закреплённая за банкетным менеджером">${esc(c.speaker)}</span>` : '<span class="muted">—</span>'}</span>${!card && c.lead_manager && c.lead_manager !== c.manager ? `<span class="cr-own" title="Банкетный менеджер заявки">заявка: ${esc(c.lead_manager)}</span>` : ""}</div>
      ${player}
    </div>`;
}

// ------------------------------------------------------------ плеер: один звук на всю панель
const callAudio = new Audio();
callAudio.preload = "none";
let callNow = null;          // .cr-player, который сейчас играет
let callRate = +(localStorage.getItem("callRate") || 1) || 1;

function callPaint() {
  $$(".cr-player[data-src]").forEach((p) => {
    const on = p === callNow;
    p.classList.toggle("on", on);
    p.closest(".call-row")?.classList.toggle("playing", on);
    $(".cr-play", p).innerHTML = on && !callAudio.paused ? CALL_ICONS.pause : CALL_ICONS.play;
    $(".cr-speed", p).textContent = String(callRate).replace(".", ",") + "×";
    if (!on) { $(".cr-track i", p).style.width = "0"; $(".cr-time", p).textContent = callDur(+p.dataset.dur); }
  });
  callTick();
}
function callTotal() { return isFinite(callAudio.duration) && callAudio.duration > 0 ? callAudio.duration : +callNow?.dataset.dur || 0; }
function callTick() {
  if (!callNow || !callNow.isConnected) return;
  const total = callTotal();
  $(".cr-track i", callNow).style.width = total ? Math.min(100, (callAudio.currentTime / total) * 100) + "%" : "0";
  $(".cr-time", callNow).textContent = callDur(callAudio.currentTime) + " / " + callDur(total);
}
function callPlay(p, at) {
  if (callNow !== p) {
    callAudio.pause();
    callNow = p;
    callAudio.src = p.dataset.src;
  }
  callAudio.playbackRate = callRate;
  if (at != null) {
    const seek = () => { try { callAudio.currentTime = at; } catch { /* файл без перемотки */ } };
    if (callAudio.readyState >= 1) seek(); else callAudio.addEventListener("loadedmetadata", seek, { once: true });
  }
  callAudio.play().catch(() => {});
  callPaint();
  setTimeout(() => callFile(p.dataset.src).catch(() => {}), 1500);   // слушают — заодно готовим файл для «Скачать»
  p.classList.toggle("loading", callAudio.readyState < 3);      // первый раз панель забирает файл у АТС — пара секунд
}
// пока запись грузится — кнопка мигает; заиграла — перестаёт
["playing", "canplay", "error", "pause"].forEach((ev) => callAudio.addEventListener(ev, () => callNow?.classList.remove("loading")));
callAudio.addEventListener("waiting", () => callNow?.classList.add("loading"));
["timeupdate", "loadedmetadata", "durationchange"].forEach((ev) => callAudio.addEventListener(ev, callTick));
["play", "pause", "ended"].forEach((ev) => callAudio.addEventListener(ev, callPaint));
callAudio.addEventListener("error", () => {
  if (!callNow) return;
  toast("Запись не открылась: возможно, АТС её уже удалила");
  callNow = null;
  callPaint();
});

// «Скачать» (Андрей 16.12.2026): ссылка на файл в приложении с экрана «Домой» открывала чёрный экран на весь
// экран без «Назад», и с первого раза не срабатывала. Теперь файл забираем сами и отдаём в меню «Поделиться»
// (Сохранить в Файлы, Telegram…) — оно закрывается; на компьютере — обычное скачивание без перехода.
const callFiles = new Map();   // адрес записи → File, чтобы второй раз — мгновенно
async function callFile(src) {
  if (callFiles.has(src)) return callFiles.get(src);
  const r = await fetch(src + "?dl=1", { credentials: "same-origin" });
  if (!r.ok) throw new Error(r.status === 404 ? "Запись удалена в АТС" : "АТС не отдала запись — попробуйте ещё раз");
  const name = (/filename="([^"]+)"/.exec(r.headers.get("content-disposition") || "") || [])[1] || "razgovor.mp3";
  const f = new File([await r.blob()], name, { type: r.headers.get("content-type") || "audio/mpeg" });
  callFiles.set(src, f);
  return f;
}
async function callDownload(a) {
  const src = a.closest(".cr-player").dataset.src;
  if (a.classList.contains("busy")) return;
  const had = callFiles.has(src);
  a.classList.add("busy");
  try {
    const f = await callFile(src);
    // меню «Поделиться» — только на телефоне; на компьютере (и Mac в Safari) — обычное скачивание (Андрей 18.12.2026)
    if (matchMedia("(pointer: coarse)").matches && navigator.canShare?.({ files: [f] })) {
      try { await navigator.share({ files: [f] }); }
      catch (err) {
        // пока файл качался, телефон «забыл» нажатие — файл уже готов, второе нажатие откроет меню сразу
        if (err.name === "NotAllowedError" && !had) { a.classList.add("ready"); toast("Запись готова — нажмите «Скачать» ещё раз"); }
        else if (err.name !== "AbortError") toast(esc(err.message));
      }
    } else {
      const url = URL.createObjectURL(f), link = Object.assign(document.createElement("a"), { href: url, download: f.name });
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    }
  } catch (err) { toast(esc(err.message)); }
  finally { a.classList.remove("busy"); if (had) a.classList.remove("ready"); }
}

document.addEventListener("click", (e) => {
  const dl = e.target.closest(".cr-dl");
  if (dl) { e.preventDefault(); return callDownload(dl); }
  const p = e.target.closest(".cr-player[data-src]");
  if (p) {
    if (e.target.closest(".cr-play")) {
      if (callNow === p && !callAudio.paused) callAudio.pause(); else callPlay(p);
    } else if (e.target.closest(".cr-track")) {
      const tr = e.target.closest(".cr-track"), r = tr.getBoundingClientRect();
      const part = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
      callPlay(p, part * (callNow === p ? callTotal() : +p.dataset.dur || 0));
    } else if (e.target.closest(".cr-speed")) {
      callRate = CALL_SPEEDS[(CALL_SPEEDS.indexOf(callRate) + 1) % CALL_SPEEDS.length];
      localStorage.setItem("callRate", callRate);
      callAudio.playbackRate = callRate;
      callPaint();
    }
    return;
  }
  const lead = e.target.closest(".cr-lead");
  if (lead) openLead(+lead.dataset.lead);
});
// стрелки на дорожке: ±5 секунд
document.addEventListener("keydown", (e) => {
  const tr = e.target.closest?.(".cr-track");
  if (!tr || !["ArrowLeft", "ArrowRight", " ", "Enter"].includes(e.key)) return;
  e.preventDefault();
  const p = tr.closest(".cr-player");
  if (e.key === " " || e.key === "Enter") return callNow === p && !callAudio.paused ? callAudio.pause() : callPlay(p);
  if (callNow === p) callAudio.currentTime = Math.max(0, callAudio.currentTime + (e.key === "ArrowRight" ? 5 : -5));
});

// ------------------------------------------------------------ карточка заявки: «История разговоров»
async function loadCalls(leadId) {
  let calls = [];
  try { calls = (await api(`/api/leads/${leadId}/calls`)).calls; } catch { return; }
  const box = $("#l-calls");
  if (!box || !calls.length) return;
  const rec = calls.filter((c) => c.has_record).length;
  box.innerHTML = `<section class="calls"><div class="calls-head"><span class="f-cap">История разговоров</span><span class="muted small">${calls.length} ${plural(calls.length, "звонок", "звонка", "звонков")}${rec ? `, с записью — ${rec}` : ""}</span></div>
    ${calls.map((c) => callRowHTML(c, { card: true })).join("")}</section>`;
  callPaint();
}
function plural(n, one, few, many) {
  const a = n % 10, b = n % 100;
  return a === 1 && b !== 11 ? one : a >= 2 && a <= 4 && (b < 12 || b > 14) ? few : many;
}

// ------------------------------------------------------------ вкладка «Записи разговоров»
function callsSetQuick(q) {
  const today = parseISO(isoDay(serverNow()));
  const back = (n) => { const d = new Date(today); d.setDate(d.getDate() - n); return isoDay(d); };
  callsUI.quick = q;
  if (q === "today") [callsUI.from, callsUI.to] = [back(0), back(0)];
  if (q === "yesterday") [callsUI.from, callsUI.to] = [back(1), back(1)];
  if (q === "week") [callsUI.from, callsUI.to] = [back(6), back(0)];
  if (q === "month") [callsUI.from, callsUI.to] = [back(29), back(0)];
}

async function renderCalls() {
  if (!callsUI.from) {
    callsSetQuick("week");
    $("#c-manager").innerHTML = '<option value="">Все менеджеры</option>' + state.meta.managers.filter((x) => x.active).map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("") + '<option value="-1">Без менеджера</option>';
  }
  callsUI.offset = 0;
  await loadCallsPage();
}

async function loadCallsPage(more = false) {
  const u = callsUI;
  $("#c-from").value = u.from; $("#c-to").value = u.to;
  $$("#c-quick button").forEach((b) => b.classList.toggle("on", b.dataset.cq === u.quick));
  $$("#c-dir button").forEach((b) => b.classList.toggle("on", b.dataset.cd === u.direction));
  $$("#c-kind button").forEach((b) => b.classList.toggle("on", b.dataset.ck === u.kind));
  const qs = new URLSearchParams({ date_from: u.from, date_to: u.to, direction: u.direction, kind: u.kind, q: u.q, limit: 100, offset: more ? u.offset : 0 });
  if (u.manager) qs.set("manager_id", u.manager);
  let r;
  try { r = await api("/api/calls?" + qs); } catch (err) { $("#calls").innerHTML = `<p class="note">Не загрузилось: ${esc(err.message)}</p>`; return; }
  u.rows = more ? u.rows.concat(r.calls) : r.calls;
  u.offset = u.rows.length;
  u.found = r.found;
  const st = r.stats, setup = r.setup;
  $("#c-stats").innerHTML = [
    ["Всего звонков", st.total, ""], ["Входящие", st.incoming, ""], ["Исходящие", st.outgoing, ""],
    ["Пропущенные", st.missed, st.missed ? "bad" : ""], ["С записью", st.with_record, ""], ["Разговоры", callTalk(st.talk_sec), ""],
  ].map(([cap, v, cls]) => `<div class="c-stat ${cls}"><b>${v}</b><span>${cap}</span></div>`).join("");
  $("#c-sync").classList.toggle("hidden", !setup.ats);
  const notes = [];
  if (!setup.webhook) notes.push("АТС ещё не подключена: ключи не введены. Они вводятся в консоли, «Подключения → ВАТС МегаФон». Как подключить — в конце страницы.");
  else if (!setup.last_call_at) notes.push("Панель готова принимать звонки, но АТС пока не прислала ни одного. Проверьте в кабинете МегаФона «Настройки → Интеграция с CRM»: адрес панели и ключ.");
  if (setup.unlinked_users.length) notes.push(`Звонки сотрудников АТС без менеджера: <b>${setup.unlinked_users.map(esc).join(", ")}</b>. Впишите эти логины во вкладке «Менеджеры», колонка «Логин в АТС».`);
  // по дням: «Сегодня, 14 декабря»
  const today = isoDay(serverNow()), days = [];
  u.rows.forEach((c) => {
    const d = c.started_at.slice(0, 10);
    if (!days.length || days[days.length - 1].d !== d) days.push({ d, rows: [] });
    days[days.length - 1].rows.push(c);
  });
  const dayName = (d) => { const x = parseISO(d); const t = `${x.getDate()} ${MONTHS_GEN[x.getMonth()]}`; return d === today ? "Сегодня, " + t : `${t}, ${DOW[x.getDay()]}`; };
  $("#calls").innerHTML = notes.map((n) => `<p class="note">${n}</p>`).join("") + (u.rows.length
    ? days.map((g) => `<h3 class="c-day">${dayName(g.d)} <span class="muted">${g.rows.length}</span></h3><div class="c-list">${g.rows.map((c) => callRowHTML(c)).join("")}</div>`).join("")
      + (u.found > u.rows.length ? `<button type="button" class="btn" id="c-more">Показать ещё (${u.found - u.rows.length})</button>` : "")
    : `<p class="c-empty muted">${st.total ? "По этим условиям звонков нет." : "За этот период звонков нет."}</p>`)
    + (setup.webhook && setup.last_call_at ? "" : callsHelpHTML());
  callPaint();
}

function callsHelpHTML() {
  return `<details class="c-help" ${callsUI.rows.length ? "" : "open"}><summary>Как подключить ВАТС МегаФон</summary><ol>
    <li>В кабинете ВАТС должны быть включены опции <b>«Интеграция с CRM»</b> и <b>«Запись разговоров»</b>.</li>
    <li>Кабинет ВАТС, «Настройки → Интеграция с CRM → Ваша CRM / REST API»: «Адрес вашей CRM» — <code>${esc(location.origin)}/api/telephony/megafon</code>, «Ключ для авторизации в вашей CRM» придумайте сами (длинный).</li>
    <li>В консоли, «Подключения → ВАТС МегаФон», впишите адрес АТС и оба ключа с той же страницы кабинета и нажмите «Проверить» — консоль передаст их панели.</li>
    <li>Во вкладке «Менеджеры» у каждого впишите «Логин в АТС» — так звонок попадёт к своему менеджеру.</li></ol></details>`;
}

(function bindCalls() {
  if (!$("#tab-calls")) return;
  $("#c-quick").onclick = (e) => { const b = e.target.closest("[data-cq]"); if (b) { callsSetQuick(b.dataset.cq); renderCalls(); } };
  $("#c-dir").onclick = (e) => { const b = e.target.closest("[data-cd]"); if (b) { callsUI.direction = b.dataset.cd; renderCalls(); } };
  $("#c-kind").onclick = (e) => { const b = e.target.closest("[data-ck]"); if (b) { callsUI.kind = b.dataset.ck; renderCalls(); } };
  ["#c-from", "#c-to"].forEach((sel) => ($(sel).onchange = () => {
    let [a, b] = [$("#c-from").value, $("#c-to").value];
    if (!a || !b) return;
    if (a > b) [a, b] = [b, a];
    [callsUI.from, callsUI.to, callsUI.quick] = [a, b, ""];
    renderCalls();
  }));
  $("#c-manager").onchange = (e) => { callsUI.manager = e.target.value; renderCalls(); };
  let t;
  $("#c-q").oninput = (e) => { clearTimeout(t); t = setTimeout(() => { callsUI.q = e.target.value.trim(); renderCalls(); }, 300); };
  $("#calls").addEventListener("click", (e) => { if (e.target.id === "c-more") loadCallsPage(true); });
  $("#c-sync").onclick = async () => {
    const btn = $("#c-sync");
    btn.disabled = true; btn.textContent = "Загружаю…";
    try {
      const r = await api("/api/calls/sync", { method: "POST", body: { date_from: callsUI.from, date_to: callsUI.to } });
      toast((r.added || r.updated ? `Из АТС: новых звонков — ${r.added}, дополнено — ${r.updated}` : "Новых звонков в АТС за этот период нет") + (r.skipped ? `. Не записано: ${r.skipped}` : ""));
    } catch (err) { toast("Не получилось: " + esc(err.message)); }
    btn.disabled = false; btn.textContent = "Догрузить из АТС";
    renderCalls();
  };
})();
