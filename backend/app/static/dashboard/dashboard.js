"use strict";

const get = (id) => document.getElementById(id);
const navigation = document.querySelector(".page-nav");
const navLinks = Array.from(navigation.querySelectorAll("a[data-nav]"));
const pagePaths = new Map(navLinks.map((link) => [link.pathname, link.dataset.nav]));
const dashboardPages = document.querySelectorAll("[data-page]");
let currentPage = document.body.dataset.currentPage;
const number = new Intl.NumberFormat("ru-RU");
const hourNumber = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
const clock = new Intl.DateTimeFormat("ru-RU", {hour: "2-digit", minute: "2-digit", second: "2-digit"});
const dateTime = new Intl.DateTimeFormat("ru-RU", {
  day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit",
});
const regions = new Intl.DisplayNames(["ru"], {type: "region", fallback: "none"});
const labels = {
  pending: ["Ожидает отправки", "warm"], sending: ["На сверке", "cool"],
  confirmed: ["Бан подтверждён", "good"], superseded: ["Уже заблокирован", ""],
  failed: ["Ошибка", "error"], cancelled: ["Отменено", ""], recorded: ["Зафиксировано", ""],
};
const verdicts = {
  confirmed_cheating: "Чит подтверждён", false_positive: "Ложное срабатывание",
  inconclusive: "Недостаточно доказательств",
};
const evidenceTime = new Intl.DateTimeFormat("ru-RU", {dateStyle: "medium", timeStyle: "medium"});
const calendarDate = new Intl.DateTimeFormat("ru-RU", {dateStyle: "medium"});
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const compactLayout = matchMedia("(max-width: 760px)");
const rowMotion = {duration: 360, easing: "cubic-bezier(.22, 1, .36, 1)"};
const rowContents = new WeakMap();
let snapshot = null;
let snapshotReceivedAt = 0;
let autobanSaving = false;
let pollSaving = false;
let pollDirty = false;
const whitelistSaving = new Set();
let lastTableKey = null;
let lastView = null;
let lastSubscribersKey = null;
let lastDecisionsKey = null;
let adminKey = null;
let adminSubscribers = null;

function element(tag, content, className) {
  const node = document.createElement(tag);
  node.textContent = content;
  if (className) node.className = className;
  return node;
}

function badge(status) {
  const [label, tone] = labels[status] || [status, ""];
  const node = element("span", label, "status");
  node.dataset.tone = tone;
  return node;
}

function valueCell(value) {
  return element("td", value ?? "—", value == null ? "placeholder" : "");
}

function labelCells(row, labels) {
  row.setAttribute("role", "row");
  for (const [index, cell] of Array.from(row.cells).entries()) {
    cell.setAttribute("role", "cell");
    if (labels[index]) {
      const label = element("span", labels[index], "mobile-cell-label");
      label.setAttribute("aria-hidden", "true");
      cell.prepend(label);
    }
  }
}

function formatHours(milliseconds, lowerBound = false) {
  if (!Number.isFinite(milliseconds) || milliseconds < 0) return "—";
  const hours = lowerBound ? Math.floor(milliseconds / 36000) / 100 : milliseconds / 3600000;
  return (lowerBound ? "≥ " : "") + hourNumber.format(hours);
}

function rustAppLink(section, query, title) {
  const link = element("a", "", "rustapp-link");
  const url = new URL(`/${encodeURIComponent(snapshot.project)}/${section}`, "https://rustapp.io");
  url.search = new URLSearchParams(query);
  link.href = url.href;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.title = title;
  link.setAttribute("aria-label", title);
  const logo = element("img", "");
  logo.alt = "";
  logo.width = logo.height = 16;
  logo.src = "/dashboard-assets/rustapp.ico";
  link.append(logo);
  return link;
}

function rosterRow(record) {
  const row = element("tr", "");
  row.dataset.trusted = String(record.trusted);
  row.dataset.priority = String(record.priority);
  const identity = element("td", "");
  const identityGroup = element("div", "", "player-cell");
  const avatarGroup = element("div", "", "player-avatar-group");
  const avatar = element("span", Array.from(record.name?.trim() || "?")[0].toLocaleUpperCase("ru"), "avatar");
  avatar.setAttribute("aria-hidden", "true");
  if (record.avatar_url) {
    const image = element("img", "");
    image.alt = "";
    image.width = image.height = 32;
    image.referrerPolicy = "no-referrer";
    image.loading = "lazy";
    image.addEventListener("error", () => image.remove(), {once: true});
    image.src = record.avatar_url;
    avatar.append(image);
  }
  const reportCount = record.reports == null ? "—" : number.format(record.reports);
  const reports = element("span", reportCount, "report-count");
  reports.dataset.positive = record.reports > 0;
  reports.title = record.reports == null ? "Репорты ещё не собраны" : `Получено репортов: ${reportCount}`;
  reports.setAttribute("role", "img");
  reports.setAttribute("aria-label", reports.title);
  avatarGroup.append(avatar, reports);

  const info = element("div", "", "player-info");
  const nameLine = element("div", "", "player-name-line");
  const name = record.name || "Имя неизвестно";
  const profile = rustAppLink("players", {player: record.steam_id}, `Открыть ${name} в RustApp`);
  nameLine.append(element("span", name, "player-name"), profile);
  const state = element("span", record.status === "afk" ? "AFK" : "Онлайн", "player-state");
  state.dataset.afk = record.status === "afk";
  const checkAge = element("span", "", "check-age");
  checkAge.setAttribute("role", "img");
  const checkClock = element("span", "", "check-clock");
  checkClock.setAttribute("aria-hidden", "true");
  checkAge.append(checkClock, element("span", "", "check-seconds"));
  const meta = element("div", "", "player-meta");
  meta.append(state, checkAge);
  info.append(nameLine, meta);
  identityGroup.append(avatarGroup, info);
  identity.append(identityGroup);

  const whitelist = element("td", "", "whitelist-cell");
  const manual = record.whitelist_reason === "manual";
  if (!dashboardCanEdit() || (record.trusted && !manual)) {
    const icon = element("span", record.trusted ? "✓" : "—", "trust");
    icon.title = record.whitelist_reason === "license" ? "Белый список по лицензии"
      : record.whitelist_reason === "playtime" ? "Белый список по игровому времени"
      : record.trusted ? "В белом списке" : "Вне белого списка";
    icon.setAttribute("role", "img");
    icon.setAttribute("aria-label", icon.title);
    whitelist.append(icon);
  } else {
    const button = element("button", manual ? "×" : "✓", "whitelist-action");
    button.type = "button";
    button.dataset.steamId = record.steam_id;
    button.dataset.remove = String(manual);
    button.title = manual ? "Убрать ручную отметку из белого списка" : "Добавить в белый список";
    button.setAttribute("aria-label", `${button.title} — ${name}`);
    button.disabled = whitelistSaving.has(record.steam_id);
    button.addEventListener("click", () => changeWhitelist(record.steam_id, !manual));
    whitelist.append(button);
  }

  const code = (record.country_code || "").toUpperCase();
  const validCode = /^[A-Z]{2}$/.test(code);
  const country = element("td", "", "country");
  const countryLabel = (validCode ? regions.of(code) : null) || record.country_name;
  if (!countryLabel) country.classList.add("placeholder");
  country.append(document.createTextNode(countryLabel || "—"));
  const kills = record.kills == null ? "—" : number.format(record.kills);
  const deaths = record.deaths == null ? "—" : number.format(record.deaths);
  const combat = element("td", "", "combat-cell number");
  combat.append(element("span", kills), element("span", "/", "combat-separator"),
    element("span", deaths));
  combat.title = record.priority ? "Вне белого списка: больше 5 убийств и меньше 2 смертей"
    : "Убийства и смерти за 24 часа по собранным данным";
  const hours = formatHours(record.project_played_ms, record.playtime_lower_bound || record.playtime_days < 365);
  const playtime = element("td", hours, "playtime-cell number");
  const asOf = record.playtime_as_of && hours !== "—" ? new Date(record.playtime_as_of).toLocaleString("ru-RU") : null;
  playtime.title = asOf
    ? `Часы RustApp по всем серверам проекта на ${asOf}.`
    : "Годовые часы RustApp пока неизвестны.";
  if (record.active_session_ms != null) {
    playtime.title += ` Текущая сессия по RustApp: ${formatHours(record.active_session_ms)} ч.`;
  }
  if (record.trained) playtime.title += " Исследовательский срез готов.";
  const provider = valueCell(record.provider || null);
  provider.classList.add("provider");
  row.append(identity, combat, playtime, element("td", record.steam_id, "steam"), whitelist, provider, country);
  labelCells(row, [null, "K/D", "Часы за год", null, null, "Провайдер", "Страна"]);
  return row;
}

function decisionRow(record) {
  const row = element("tr", "");
  const explanation = element("td", "");
  const open = element("button", `${record.pattern} · №${record.id}`, "decision-link");
  open.type = "button";
  open.addEventListener("click", () => openDecision(record.id));
  explanation.append(open);
  if (record.reason) explanation.append(element("span", record.reason, "detail"));
  const status = element("td", "");
  status.append(badge(record.state));
  if (record.ban_id) {
    const external = element("div", "", "ban-summary");
    const link = rustAppLink("bans", {
      "ban-view-id": record.ban_id,
      "ban-view-project": snapshot.project,
    }, `Открыть бан №${record.ban_id} в RustApp`);
    external.append(element("span", `Бан №${record.ban_id}`, "detail"), link);
    status.append(external);
  }
  if (record.verdict) status.append(element("span", verdicts[record.verdict], "detail"));
  row.append(element("td", record.steam_id, "steam"), explanation, status,
    valueCell(record.at ? dateTime.format(record.at) : null));
  labelCells(row, [null, null, null, "Срабатывание"]);
  return row;
}

function evidenceDate(value) {
  return Number.isFinite(value) ? evidenceTime.format(value) : "—";
}

function factsList(entries) {
  const list = element("dl", "", "evidence-facts");
  for (const [label, value] of entries) {
    if (value != null) list.append(element("dt", label), element("dd", value));
  }
  return list;
}

function renderDecision(record) {
  const body = get("decision-evidence");
  body.replaceChildren(factsList([
    ["SteamID", record.steam_id], ["Сервер", record.server_id],
    ["Вход в игру", evidenceDate(record.joined_at)], ["Состояние", labels[record.state]?.[0]],
    ["Бан RustApp", record.ban_id], ["Проверенный исходный бан", record.reference_ban_id],
  ]));
  if (record.eligibility) {
    const check = record.eligibility;
    const cancellation = {
      review_rejected: "Вердикт модератора не подтверждает нарушение",
      whitelisted: "Игрок в белом списке",
      session_changed: "Игрок уже не в исходной активной сессии",
      client_unconfirmed: "RustApp не подтвердил пиратский клиент",
      server_changed: "Игрок не на сервере наблюдения",
      report_session_expired: "Истекло допустимое время сессии для P11",
      profile_changed: "Данные профиля больше не соответствуют условиям отправки",
      reference_ban_unavailable: "Не подтверждён действующий исходный бан",
      no_ban_rule: "Ни одно актуальное правило не разрешает отправку",
      has_teammate: "RustApp подтвердил наличие тиммейта",
      team_unavailable: "RustApp не подтвердил состав команды",
      non_positive_kd: "Смертей столько же или больше, чем убийств",
      combat_unavailable: "Не удалось подтвердить убийства и смерти за боевое окно",
      stats_unavailable: "Годовая статистика RustApp недоступна",
      incomplete_stats: "Годовая статистика RustApp неполная",
      session_unavailable: "RustApp не подтвердил длительность текущей сессии",
      protected: "Достигнут порог белого списка по часам",
    };
    const hours = check.project_ms != null ? formatHours(check.project_ms)
      : ["stats_unavailable", "incomplete_stats"].includes(check.outcome) ? "Недостаточно данных" : null;
    body.append(factsList([
      ["Проверка допуска к бану", evidenceDate(check.checked_at)],
      ["Причина отмены", record.state === "cancelled" ? cancellation[check.outcome] : null],
      ["Подробности проверки", check.diagnostic],
      ["Статус RustApp", check.http_status],
      ["Убийства / смерти", check.combat_kills == null ? null : `${check.combat_kills} / ${check.combat_deaths}`],
      ["Окно подсчёта", check.combat_from == null ? null : `${evidenceDate(check.combat_from)} — ${evidenceDate(check.combat_to)}`],
      ["Часы RustApp за 365 дней", hours],
      ["В том числе текущая сессия, ч", check.active_session_ms == null ? null : formatHours(check.active_session_ms)],
      ["Пиратский клиент подтверждён", check.pirated ? "Да" : null],
    ]));
  } else if (record.state === "cancelled") {
    body.append(element("p", "Причина отмены для этого решения не была сохранена."));
  }
  if (record.reason) body.append(element("p", record.reason));
  for (const rule of record.rules) {
    const section = element("section", "");
    const settings = rule.settings;
    const evidence = rule.evidence;
    section.append(element("h3", `${rule.code} · версия ${settings.version ?? "—"}`));
    section.append(factsList([
      ["Срабатывание", evidenceDate(rule.at)], ["Окно, мин", settings.minutes],
      ["Число жертв", settings.victims], ["Дистанция от, м", settings.meters],
      ["Попаданий на жертву", settings.hits], ["Минимум убийств", settings.kills],
      ["Порог попаданий в голову, %", settings.percent], ["Возраст профиля, мин", settings.age_minutes],
      ["Допуск даты Steam, с", settings.tolerance_seconds],
      ["Срок после бана, календарных месяцев", settings.months],
      ["Срок репорта после смерти, мин", settings.report_minutes],
      ["Лимит текущего подключения, мин", settings.session_minutes],
      ["Начало подключения", evidence.session_started_at && evidenceDate(evidence.session_started_at)],
      ["Игроков убито в голову", evidence.head_victims],
      ["Игроков убито с нужной дистанции", evidence.distant_victims],
      ["Провайдер, страна и город", evidence.network?.join(", ")],
      ["Условие P13", {whitelisted_victim: "Жертва из белого списка", distinct_victims: "Серия убийств"}[evidence.variant]],
      ["Дата регистрации Steam", evidence.signed_at && evidenceDate(evidence.signed_at)],
      ["Профиль создан", evidence.first_seen && evidenceDate(evidence.first_seen)],
      ["Начало полного окна", evidence.window_start && evidenceDate(evidence.window_start)],
      ["Убийства в голову", evidence.total != null ? `${evidence.heads} из ${evidence.total}` : null],
      ["Исходные баны", evidence.prior_bans?.map((id) => `№${id}`).join(", ")],
      ["Закрытый Steam без даты", evidence.private_without_date ? "Да" : null],
    ]));
    for (const ban of evidence.bans) {
      section.append(element("p", `Бан №${ban.id} · ${evidenceDate(ban.at)} · Steam ${evidenceDate(ban.signed_at)}`));
    }
    if (evidence.kills.length) {
      const list = element("ul", "", "evidence-list");
      for (const kill of evidence.kills) {
        const distance = kill.distance == null ? "" : ` · ${number.format(kill.distance)} м`;
        const head = kill.head ? " · В голову" : "";
        const hitCount = rule.code === "P10" ? kill.distinct_head_hits_only : kill.head_hits_only;
        const hits = hitCount ? ` · Попаданий в голову ${hitCount}` : "";
        list.append(element("li", `${evidenceDate(kill.created_at)} · №${kill.id} · ${kill.victim} · ${kill.weapon || "—"}${distance}${head}${hits}`));
      }
      section.append(list);
    }
    if (evidence.reports?.length) {
      const list = element("ul", "", "evidence-list");
      for (const report of evidence.reports) {
        const author = report.author ? ` · Автор ${report.author}` : "";
        const timing = report.kill_id == null ? ""
          : ` · Через ${number.format(report.delay_ms / 1000)} с после убийства №${report.kill_id}`;
        list.append(element("li", `Репорт №${report.id} · ${evidenceDate(report.at)}${author}${timing}`));
      }
      section.append(list);
    }
    body.append(section);
  }
  get("verdict").value = record.verdict || "";
  get("verdict-note").value = record.verdict_note || "";
  get("decision-review").hidden = Boolean(snapshot?.read_only);
  decisionMessage(record.verdict_at ? `Сохранено ${evidenceDate(record.verdict_at)}` : "");
}

function decisionMessage(message, error = false) {
  const notice = get("decision-message");
  notice.textContent = message;
  notice.dataset.error = error;
}

async function fetchDecision(id, options) {
  const response = await fetch(`/api/dashboard/decisions/${id}`, options);
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Проверьте данные формы");
  return result;
}

async function openDecision(id) {
  const card = get("decision-card");
  card.dataset.id = id;
  get("decision-title").textContent = `Решение №${id}`;
  get("decision-evidence").replaceChildren();
  get("decision-review").hidden = true;
  decisionMessage("Загружаем доказательства…");
  card.showModal();
  try {
    const record = await fetchDecision(id);
    if (card.open && card.dataset.id === String(id)) renderDecision(record);
  } catch (error) {
    if (card.open && card.dataset.id === String(id)) decisionMessage(error.message, true);
  }
}

get("decision-review").addEventListener("submit", async (event) => {
  event.preventDefault();
  const card = get("decision-card");
  const id = card.dataset.id;
  const save = get("save-verdict");
  save.disabled = true;
  try {
    const record = await fetchDecision(id, {
      method: "PUT", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({verdict: get("verdict").value, note: get("verdict-note").value}),
    });
    if (card.open && card.dataset.id === id) renderDecision(record);
  } catch (error) {
    if (card.open && card.dataset.id === id) decisionMessage(error.message, true);
  } finally {
    save.disabled = false;
  }
});

function updateCheckTimers() {
  if (!snapshot) return;
  const now = Date.parse(snapshot.updated_at) + performance.now() - snapshotReceivedAt;
  for (const badge of get("rows").querySelectorAll(".check-age")) {
    const checked = Number(badge.dataset.checkedAt);
    const seconds = checked > 0 ? Math.max(0, Math.floor((now - checked) / 1000)) : null;
    const label = seconds == null ? "—" : String(seconds);
    const value = badge.querySelector(".check-seconds");
    if (value.textContent === label) continue;
    value.textContent = label;
    badge.title = seconds == null ? "Автоматической проверки ещё не было"
      : `С последней автоматической проверки: ${seconds} с`;
    badge.setAttribute("aria-label", badge.title);
  }
}

function rosterTableRow({record, divider}) {
  if (!divider) return rosterRow(record);
  const row = element("tr", "", "group-divider");
  const title = element("td", "Белый список");
  title.colSpan = 7;
  row.append(title);
  labelCells(row, []);
  return row;
}

function syncActivityRows(body, items, createRow, animate = false) {
  const current = new Map(Array.from(body.rows, (row) => [row.dataset.key, row]));
  const focused = document.activeElement;
  const focusedKey = body.contains(focused) ? focused.closest("tr")?.dataset.key : null;
  const positions = new Map();
  if (animate) {
    for (const [key, row] of current) positions.set(key, row.getBoundingClientRect().top);
  }
  const rows = items.map((item) => {
    const {key, record} = item;
    const signature = JSON.stringify([item.editable, {...record, checked_at: null}]);
    let row = current.get(key);
    current.delete(key);
    if (!row || rowContents.get(row) !== signature) {
      row?.remove();
      row = createRow(item);
      row.dataset.key = key;
      rowContents.set(row, signature);
    }
    const timer = row.querySelector(".check-age");
    if (timer) timer.dataset.checkedAt = record.checked_at ?? "";
    return row;
  });
  for (const row of current.values()) row.remove();
  let cursor = body.firstElementChild;
  for (const row of rows) {
    if (row === cursor) cursor = cursor.nextElementSibling;
    else if (row.parentElement === body && body.moveBefore) body.moveBefore(row, cursor);
    else body.insertBefore(row, cursor);
  }
  if (focusedKey && !body.contains(document.activeElement)) {
    const row = rows.find((row) => row.dataset.key === focusedKey);
    const selector = focused.matches("a.rustapp-link") ? "a.rustapp-link"
      : focused.matches("button") ? "button:not(:disabled)" : "a";
    const control = row?.querySelector(selector) ?? row?.querySelector("a, button:not(:disabled)");
    control?.focus({preventScroll: true});
  }
  if (!animate) return;
  const viewport = body.closest(".table-scroll").getBoundingClientRect();
  for (const row of rows) {
    if (row.classList.contains("group-divider")) continue;
    // Cancel only the movement this table started, before measuring the final position.
    for (const animation of row.getAnimations()) animation.cancel();
    const rect = row.getBoundingClientRect();
    if (rect.bottom < viewport.top || rect.top > viewport.bottom) continue;
    const start = positions.get(row.dataset.key);
    if (start == null) {
      row.animate([{opacity: .35, transform: "translateY(8px)"}, {opacity: 1, transform: "none"}], rowMotion);
    } else if (Math.abs(start - rect.top) > 1) {
      row.animate([{transform: `translateY(${start - rect.top}px)`}, {transform: "none"}], rowMotion);
    }
  }
}

function renderRoster() {
  const query = get("search").value.trim().toLocaleLowerCase("ru");
  const records = snapshot?.players.filter((record) => record.steam_id.includes(query)
    || record.name?.toLocaleLowerCase("ru").includes(query)) ?? [];
  const editable = dashboardCanEdit();
  const viewKey = JSON.stringify([snapshot?.project, query, editable]);
  const currentKey = JSON.stringify([viewKey, records]);
  if (currentKey !== lastTableKey) {
    const items = [];
    let showDivider = records.some((record) => !record.trusted);
    for (const record of records) {
      if (showDivider && record.trusted) {
        items.push({key: "whitelist", divider: true});
        showDivider = false;
      }
      items.push({key: record.steam_id, record, editable});
    }
    const body = get("rows");
    const animate = !reducedMotion.matches && !compactLayout.matches
      && (lastView === viewKey || !body.hasChildNodes());
    syncActivityRows(body, items, rosterTableRow, animate);
    lastTableKey = currentKey;
    lastView = viewKey;
  }
  updateCheckTimers();
  const empty = get("empty");
  const waiting = !snapshot && get("connection").dataset.state !== "error";
  get("roster-loading").hidden = !waiting;
  empty.hidden = waiting || records.length > 0;
  empty.textContent = !snapshot ? "Данные пока недоступны"
    : query ? "Игроки по этому запросу не найдены" : "На серверах сейчас нет игроков";
  get("roster-footer").hidden = !snapshot;
  if (snapshot) {
    get("visible-count").textContent = `Показано ${records.length} из ${snapshot.players.length}`;
  }
}

function renderDecisions() {
  const query = get("decision-search").value.trim();
  const records = snapshot?.decisions.filter((record) => record.steam_id.includes(query)) ?? [];
  const key = JSON.stringify(records);
  if (key !== lastDecisionsKey) {
    const items = records.map((record) => ({key: String(record.id), record}));
    syncActivityRows(get("decision-rows"), items, ({record}) => decisionRow(record));
    lastDecisionsKey = key;
  }
  const empty = get("decision-empty");
  const waiting = !snapshot && get("connection").dataset.state !== "error";
  empty.hidden = records.length > 0;
  empty.textContent = waiting ? "Ожидаем данные…" : !snapshot ? "Данные пока недоступны"
    : query ? "Решения по этому SteamID не найдены" : "Решений модерации пока нет";
}

function renderSubscribers() {
  const query = get("telegram-search").value.trim().toLocaleLowerCase("ru");
  const profiles = new Map(adminSubscribers?.map((record) => [record.number, record]));
  const subscribers = (snapshot?.telegram_subscribers ?? []).map((record) =>
    profiles.get(record.number) ?? record);
  const matches = subscribers.filter((record) => record.number.includes(query)
    || record.name?.toLocaleLowerCase("ru").includes(query));
  const total = get("telegram-total");
  total.hidden = !subscribers.length;
  total.textContent = query
    ? `Показано ${number.format(matches.length)} из ${number.format(subscribers.length)}`
    : `Активных подписок: ${number.format(subscribers.length)}`;
  const key = JSON.stringify(matches);
  if (key !== lastSubscribersKey) {
    get("telegram-list").replaceChildren(...matches.map((record) => {
      const item = element("li", "", "telegram-subscriber");
      const name = record.name || `Подписка №${record.number}`;
      const avatar = element("span", record.name ? Array.from(name)[0].toLocaleUpperCase("ru") : "↗",
        "telegram-avatar");
      avatar.setAttribute("aria-hidden", "true");
      const identity = element("div", "", "telegram-identity");
      identity.append(element("strong", name));
      if (record.since) {
        identity.append(element("span", `С ${calendarDate.format(new Date(record.since))}`));
      }
      item.append(avatar, identity);
      return item;
    }));
    lastSubscribersKey = key;
  }
  const empty = get("telegram-empty");
  const waiting = !snapshot && get("connection").dataset.state !== "error";
  empty.hidden = matches.length > 0;
  empty.textContent = waiting ? "Ожидаем данные…" : !snapshot ? "Данные пока недоступны"
    : query ? "Подписки по этому запросу не найдены" : "У бота пока нет подписчиков";
}

function renderChart() {
  if (!snapshot) return;
  const canvas = get("chart");
  const { width, height } = canvas.getBoundingClientRect();
  if (!width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const values = snapshot.request_buckets;
  get("chart-empty").hidden = Math.max(...values) > 0;
  const max = Math.max(10, ...values);
  const colors = getComputedStyle(canvas);
  ctx.strokeStyle = colors.getPropertyValue("--chart-grid");
  for (let step = 0; step < 4; step += 1) {
    const y = 1 + (height - 2) * step / 3;
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(width, y);
    ctx.stroke();
  }
  const slot = width / values.length;
  ctx.fillStyle = colors.getPropertyValue("--chart-bars");
  values.forEach((value, index) => {
    const bar = (height - 4) * value / max;
    if (bar) ctx.fillRect(index * slot + 1, height - bar - 1, Math.max(1, slot - 2), bar);
  });
}


function renderAutoban() {
  const enabled = snapshot?.autoban_enabled;
  const state = get("autoban-state");
  const button = get("autoban-toggle");
  state.textContent = enabled == null ? "…" : enabled ? "Включены" : "Выключены";
  state.dataset.enabled = enabled ?? "";
  button.hidden = !dashboardCanEdit();
  button.textContent = autobanSaving ? "Сохраняем…" : enabled == null ? "Изменить"
    : enabled ? "Выключить" : "Включить";
  button.disabled = autobanSaving || enabled == null || get("connection").dataset.state !== "ok";
}

function dashboardConnected() {
  return get("connection").dataset.state === "ok";
}

function dashboardCanEdit() {
  return Boolean(snapshot && (!snapshot.read_only || (snapshot.remote_editing && adminKey)));
}

function renderAdminAccess() {
  const button = get("remote-admin");
  button.hidden = !snapshot?.remote_editing || location.protocol !== "https:";
  button.textContent = adminKey ? "Выйти из управления" : "Войти в управление";
  get("read-only").hidden = !snapshot?.read_only || dashboardCanEdit();
}

function setDashboardAdmin(key = null, subscribers = null) {
  adminKey = key;
  adminSubscribers = subscribers;
  if (!key) {
    pollDirty = false;
    get("telegram-list").replaceChildren();
    lastSubscribersKey = null;
  }
  renderAdminAccess();
  renderCurrentPage();
}

function fetchAdminInfo(key) {
  return fetch("/api/dashboard/admin", {
    headers: {Authorization: `Bearer ${key}`},
    redirect: "error",
  });
}

get("remote-admin").addEventListener("click", () => {
  if (adminKey) {
    setDashboardAdmin();
  } else {
    get("admin-message").hidden = true;
    get("admin-dialog").showModal();
  }
});

get("admin-dialog").addEventListener("close", () => {
  get("admin-form").reset();
});

get("admin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const dialog = get("admin-dialog");
  const submit = get("admin-submit");
  const notice = get("admin-message");
  if (submit.disabled) return;
  const key = get("admin-key").value.trim();
  form.reset();
  submit.disabled = true;
  notice.hidden = true;
  try {
    const response = await fetchAdminInfo(key);
    if (!response.ok) {
      throw new Error(response.status === 401 ? "Неверный ключ управления" : "Управление недоступно");
    }
    const data = await response.json();
    if (dialog.open) {
      setDashboardAdmin(key, data.telegram_subscribers);
      dialog.close();
    }
  } catch (error) {
    notice.textContent = error.message;
    notice.hidden = false;
  } finally {
    submit.disabled = false;
  }
});

let adminRefreshPending = false;
async function refreshAdminSubscribers() {
  const key = adminKey;
  if (currentPage !== "telegram" || !key || adminRefreshPending) return;
  adminRefreshPending = true;
  try {
    const response = await fetchAdminInfo(key);
    if (response.ok) {
      const data = await response.json();
      if (adminKey === key) {
        adminSubscribers = data.telegram_subscribers;
        if (currentPage === "telegram") renderSubscribers();
      }
    } else if (adminKey === key && [401, 404].includes(response.status)) {
      setDashboardAdmin();
    }
  } catch {
    // The next refresh will try again.
  } finally {
    adminRefreshPending = false;
  }
}

async function saveDashboardSetting(path, body) {
  const key = adminKey;
  const headers = {"Content-Type": "application/json"};
  if (key) headers.Authorization = `Bearer ${key}`;
  const response = await fetch(path, {method: "PUT", headers, body: JSON.stringify(body), redirect: "error"});
  if (key && adminKey === key && [401, 405].includes(response.status)) setDashboardAdmin();
  return response;
}

function settingMessage(id, text = "", error = false) {
  const message = get(id);
  message.textContent = text;
  message.dataset.error = String(error);
  message.hidden = !text;
}

async function changeWhitelist(steamId, enabled) {
  if (!dashboardConnected() || !dashboardCanEdit() || whitelistSaving.has(steamId)) return;
  whitelistSaving.add(steamId);
  renderWhitelistActions();
  settingMessage("whitelist-message");
  try {
    const response = await saveDashboardSetting(`/api/dashboard/players/${encodeURIComponent(steamId)}/whitelist`, {enabled});
    if (!response.ok) throw new Error();
    settingMessage("whitelist-message", "Белый список обновлён.");
    try {
      const refreshed = await fetch("/api/dashboard");
      if (refreshed.ok) showSnapshot(await refreshed.json());
    } catch {
      // The live feed will refresh the list if this read fails.
    }
  } catch {
    settingMessage("whitelist-message", "Не удалось обновить белый список. Повторите попытку.", true);
  } finally {
    whitelistSaving.delete(steamId);
    renderWhitelistActions();
  }
}

function renderWhitelistActions() {
  for (const button of get("rows").querySelectorAll(".whitelist-action")) {
    button.disabled = !dashboardConnected() || whitelistSaving.has(button.dataset.steamId);
  }
}

function renderPollInterval() {
  const input = get("poll-seconds");
  const interval = snapshot?.poll_seconds;
  get("poll-save").hidden = !dashboardCanEdit();
  if (input.valueAsNumber === interval) pollDirty = false;
  if (!pollDirty && interval != null) input.value = interval;
  input.disabled = !dashboardCanEdit() || pollSaving || interval == null || !dashboardConnected();
  get("poll-value").value = interval == null ? "—" : `${number.format(input.valueAsNumber)} с`;
  const current = get("poll-current");
  current.hidden = interval == null || (interval >= Number(input.min) && interval <= Number(input.max));
  current.textContent = current.hidden ? "" : `Сейчас ${number.format(interval)} с`;
  get("poll-save").disabled = input.disabled || !input.validity.valid
    || input.valueAsNumber === interval;
}

get("poll-seconds").addEventListener("input", () => {
  pollDirty = get("poll-seconds").valueAsNumber !== snapshot?.poll_seconds;
  settingMessage("poll-message");
  renderPollInterval();
});

get("poll-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (get("poll-save").disabled) return;
  const seconds = get("poll-seconds").valueAsNumber;
  pollSaving = true;
  settingMessage("poll-message");
  renderPollInterval();
  try {
    const response = await saveDashboardSetting("/api/dashboard/poll-interval", {seconds});
    if (!response.ok) throw new Error();
    snapshot.poll_seconds = (await response.json()).seconds;
    pollDirty = false;
    settingMessage("poll-message", "Интервал сохранён.");
  } catch {
    settingMessage("poll-message", "Не удалось сохранить интервал.", true);
  } finally {
    pollSaving = false;
    renderPollInterval();
  }
});

get("autoban-toggle").addEventListener("click", async () => {
  if (!dashboardCanEdit() || get("autoban-toggle").disabled) return;
  const enabled = !snapshot.autoban_enabled;
  autobanSaving = true;
  settingMessage("autoban-message");
  renderAutoban();
  try {
    const response = await saveDashboardSetting("/api/dashboard/autoban", {enabled});
    if (!response.ok) throw new Error();
    snapshot.autoban_enabled = (await response.json()).enabled;
    settingMessage("autoban-message", "Настройка сохранена.");
  } catch {
    settingMessage("autoban-message", "Не удалось изменить состояние автобанов.", true);
  } finally {
    autobanSaving = false;
    renderAutoban();
  }
});

const projectDate = new Intl.DateTimeFormat("ru-RU", {dateStyle: "medium"});
const projectDateTime = new Intl.DateTimeFormat("ru-RU", {dateStyle: "medium", timeStyle: "short"});

function projectFact(field, value) {
  get(`project-${field}`).textContent = value ?? "";
  get(`project-${field}-row`).hidden = value == null;
}

function formatQuota(used, limit) {
  if (used == null) return limit == null ? null : `До ${number.format(limit)}`;
  return limit == null ? number.format(used) : `${number.format(used)} из ${number.format(limit)}`;
}

function renderProject(data) {
  const {court, tariff: subscription} = data.project_details ?? {};
  const {tariff, tariff_project_usage: usage} = subscription ?? {};
  const hasDetails = Boolean(court || tariff);
  get("project-facts").hidden = !hasDetails && data.moderation_server_id == null;
  projectFact("server", data.moderation_server_id == null ? null : `№${data.moderation_server_id}`);
  const tier = tariff?.tier;
  const plan = tier ? tier[0].toLocaleUpperCase("ru") + tier.slice(1) : null;
  projectFact("plan", subscription?.is_trial ? `${plan} · пробный` : plan);
  projectFact("expiry", subscription?.active_until ? projectDateTime.format(subscription.active_until) : null);
  projectFact("players", formatQuota(usage?.players_db, tariff?.players_limit));
  projectFact("quota", formatQuota(usage?.servers_db, tariff?.servers_limit));
  projectFact("servers", court ? number.format(court.servers) : null);
  projectFact("created", court ? projectDate.format(court.created_at) : null);
  const status = get("project-status");
  if (subscription) {
    const updated = projectDateTime.format(new Date(subscription.fetched_at));
    status.textContent = `Последняя проверка тарифа ${updated}`;
    if (usage) status.textContent += ` · Использование на ${projectDateTime.format(usage.updated_at)}`;
  } else {
    status.textContent = hasDetails ? "Тариф пока недоступен" : "Сведения о проекте пока недоступны";
  }
}

function renderOverview() {
  if (snapshot) {
    get("queue").textContent = number.format(snapshot.queue);
    get("ready").textContent = `Готовы к проверке: ${number.format(snapshot.ready)}`;
    get("requests").textContent = number.format(snapshot.requests_hour);
    renderProject(snapshot);
    renderChart();
  }
  renderPollInterval();
  renderAutoban();
}

function renderPlayerPage() {
  if (snapshot) {
    const players = snapshot.players;
    const afk = players.filter((player) => player.status === "afk").length;
    const trusted = players.filter((player) => player.trusted).length;
    get("online-total").textContent = number.format(players.length);
    get("online-detail").textContent = `Онлайн: ${players.length - afk}, AFK: ${afk}`;
    get("trusted").textContent = number.format(snapshot.trusted);
    get("trusted-detail").textContent = `${trusted} сейчас на серверах`;
    get("stored-players").textContent = snapshot.storage ? number.format(snapshot.storage.players) : "—";
    get("stored-kills").textContent = snapshot.storage ? number.format(snapshot.storage.kills) : "—";
    get("updated").textContent = `Обновлено в ${clock.format(new Date(snapshot.updated_at))}`;
  }
  renderRoster();
  renderWhitelistActions();
}

function renderDecisionPage() {
  const count = snapshot?.unreviewed_bans ?? 0;
  const counter = get("decision-count");
  counter.hidden = count === 0;
  counter.textContent = `Без вердикта: ${number.format(count)}`;
  renderDecisions();
}

function renderCurrentPage() {
  if (currentPage === "overview") renderOverview();
  if (currentPage === "players") renderPlayerPage();
  if (currentPage === "decisions") renderDecisionPage();
  if (currentPage === "telegram") renderSubscribers();
}

function showSnapshot(data) {
  if (snapshot && data.updated_at < snapshot.updated_at) return;
  snapshot = data;
  snapshotReceivedAt = performance.now();
  get("project-meta").textContent = data.project_details?.profile?.name ?? `Проект №${data.project}`;
  if (!data.remote_editing && adminKey) {
    setDashboardAdmin();
  } else {
    renderAdminAccess();
    renderCurrentPage();
  }
}

function setConnection(state, label, message = "") {
  get("connection").dataset.state = state;
  get("connection-label").textContent = label;
  get("connection").hidden = !label;
  get("error").hidden = !message;
  get("error").textContent = message;
  if (state === "error") renderCurrentPage();
}

function activatePage(page, {focus = false, scrollToTop = false} = {}) {
  if (page !== currentPage && get("decision-card").open) get("decision-card").close();
  currentPage = page;
  document.body.dataset.currentPage = page;
  for (const section of dashboardPages) section.hidden = section.dataset.page !== page;
  for (const link of navLinks) {
    if (link.dataset.nav === page) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const heading = get(`${page}-title`);
  document.title = `${heading.textContent} · RustApp`;
  renderCurrentPage();
  if (page === "telegram") refreshAdminSubscribers();
  if (focus) heading.focus({preventScroll: true});
  if (scrollToTop) window.scrollTo({top: 0, behavior: "instant"});
}

const legacyLinks = new Map([
  ["#workspace", "/players"], ["#summary", "/"], ["#decisions", "/decisions"],
  ["#rules", "/rules"], ["#subscriptions", "/telegram"],
]);

function pageFromLocation() {
  const legacy = location.pathname === "/" && legacyLinks.get(location.hash);
  if (legacy) history.replaceState(null, "", legacy);
  return pagePaths.get(location.pathname) ?? "overview";
}

for (const link of [...navLinks, document.querySelector("[data-home-link]")]) {
  link.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey
        || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (location.pathname !== link.pathname || location.hash) history.pushState(null, "", link.href);
    activatePage(pagePaths.get(link.pathname), {focus: true, scrollToTop: true});
  });
}
window.addEventListener("popstate", () => {
  const target = pageFromLocation();
  if (target !== currentPage) activatePage(target, {focus: true});
});

const events = new EventSource("/api/dashboard/events");
events.addEventListener("snapshot", (event) => {
  const data = JSON.parse(event.data);
  setConnection("ok", "");
  showSnapshot(data);
});
events.addEventListener("unavailable", (event) => {
  setConnection("error", "Нет свежих данных", JSON.parse(event.data));
});
events.onerror = () => {
  setConnection("error", "Переподключение", "Связь с панелью прервалась. Показаны последние полученные данные.");
};

get("search").addEventListener("input", renderRoster);
get("decision-search").addEventListener("input", renderDecisions);
get("telegram-search").addEventListener("input", renderSubscribers);
window.setInterval(() => { if (currentPage === "players") updateCheckTimers(); }, 1000);
window.setInterval(refreshAdminSubscribers, 15000);
window.addEventListener("resize", () => { if (currentPage === "overview") renderChart(); });
setConnection("wait", "Подключение");
activatePage(pageFromLocation());
