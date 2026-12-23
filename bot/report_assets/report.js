"use strict";

const app = window.Telegram?.WebApp;
const initData = app?.initData || "";
const authDate = Number(new URLSearchParams(initData).get("auth_date"));
const expiresAt = (authDate + 900) * 1000;
const byId = id => document.getElementById(id);
const labels = {
  queued: "В очереди", send_retry: "Повтор отправки", send_failed: "Ошибка отправки",
  sent: "Без удаления", untracked: "Ошибка учёта", delete_pending: "Ожидает удаления",
  delete_retry: "Повтор удаления", delete_failed: "Ошибка удаления", deleted: "Удалено",
  missing: "Уже отсутствует", edited: "Текст обновлён",
};
const expiredText = "Срок хранения текста истёк.";
const interrupted = "Отправка прервана, результат неизвестен";
let locked = false;
let expiryTimer;
let page = 0;
let request;
let dateFormat;
let dayFormat;
let timeFormat;

function element(tag, text = "", className = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className;
  return node;
}

// The server checks every request. Also clear previously displayed data locally.
function lock() {
  locked = true;
  clearTimeout(expiryTimer);
  request?.abort();
  document.querySelector("main").replaceChildren(
    element("h1", "Журнал напоминаний"),
    element("p", "Доступ закрыт. Откройте журнал из личного чата с ботом под учётной записью суперадминистратора."),
  );
}

function checkExpiry() {
  if (locked) return false;
  const now = Date.now();
  if (!initData || !Number.isFinite(expiresAt) || now >= expiresAt) {
    lock();
    return false;
  }
  let next = expiresAt;
  for (const body of document.querySelectorAll(".body[data-until]")) {
    const until = Date.parse(body.dataset.until);
    if (until > now) {
      next = Math.min(next, until);
    } else {
      body.textContent = expiredText;
      delete body.dataset.until;
    }
  }
  clearTimeout(expiryTimer);
  expiryTimer = setTimeout(checkExpiry, next - now);
  return true;
}

async function post(path, signal) {
  const response = await fetch(path, {
    method: "POST", headers: { "X-Telegram-Init-Data": initData },
    cache: "no-store", credentials: "omit", redirect: "error", signal,
  });
  if (response.status === 403) lock();
  if (!response.ok) throw new Error();
  return response.json();
}

function dateTime(value) {
  return dateFormat.format(new Date(value)).replace(",", "");
}

function plan(card) {
  const format = value => dateFormat.format(new Date(value)).replace(/,?\s+/, " в ");
  let start = "Из прежнего журнала";
  if (card.planned_at) {
    start = "Отправить " + format(card.planned_at);
  } else if (card.queued_at) {
    start = (card.source === "manual" ? "Вручную " : "В очереди с ") + format(card.queued_at);
  }
  const end = [];
  if (card.planned_delete_at) end.push("Удалить " + format(card.planned_delete_at));
  if (card.ttl_hours) end.push("срок " + card.ttl_hours + " ч");
  if (!end.length && card.source !== "legacy") end.push("Без удаления");
  return [start, end.join(" · ")].filter(Boolean).join("\n");
}

function failure(reason) {
  if (/^(http_40[13]|TelegramForbiddenError)$/.test(reason)) return "нет доступа, проверьте права бота";
  if (/^(rate_limit|http_429|TelegramRetryAfter)$/.test(reason)) return "лимит запросов";
  if (/network|connection|timeout|http_408|clienterror/i.test(reason)) return "ошибка сети";
  if (/^http_5/.test(reason)) return "сервис временно недоступен";
  if (/^http_4|^rejected$|TelegramBadRequest/.test(reason)) return "запрос отклонён, проверьте чат и права бота";
  if (reason === "max_api_error") return "ошибка сервиса MAX";
  return "нет подтверждения";
}

function history(row, start) {
  const list = element("ol");
  const day = start && dayFormat.format(new Date(start));
  function add(at, text) {
    const item = element("li");
    const date = new Date(at);
    const stamp = dayFormat.format(date);
    const prefix = day === stamp ? "" : stamp + " ";
    const time = element("time", prefix + timeFormat.format(date));
    time.dateTime = at;
    item.append(time, element("span", text));
    list.append(item);
  }

  let sendAttempts = 0;
  let deleteAttempts = 0;
  for (const { status, reason, at } of row.events.slice().reverse()) {
    if (reason === "imported") {
      add(at, "Запись перенесена из прежнего журнала");
    } else if (reason === "queue_cancelled") {
      add(at, "Отправка отменена");
    } else if (reason === "interrupted") {
      add(at, interrupted);
    } else if (status === "send_retry" || status === "send_failed") {
      const action = sendAttempts ? "Повтор " + sendAttempts : "Отправка";
      add(at, action + " · " + failure(reason));
      sendAttempts++;
    } else if (status === "delete_retry" || status === "delete_failed") {
      const action = deleteAttempts ? "Повтор " + deleteAttempts : "Удаление";
      add(at, action + " · " + failure(reason));
      deleteAttempts++;
    } else if (status === "sent") {
      add(at, sendAttempts ? "Повтор " + sendAttempts + " · отправлено" : "Отправлено");
    } else if (status === "deleted" && deleteAttempts) {
      add(at, "Повтор " + deleteAttempts + " · удалено");
    } else if (status === "untracked") {
      add(at, "Не удалось отследить сообщение. Проверьте его в чате.");
    } else if (status !== "delete_pending") {
      add(at, labels[status] || "Статус изменён");
    }
  }
  if (row.next_attempt_at && (row.status === "delete_retry" || row.status === "send_retry")) {
    add(row.next_attempt_at, "Следующая попытка");
  }
  return list;
}

function channelPanel(channel, parts, start) {
  const details = element("details", "", "delivery");
  const summary = element("summary", channel === "max" ? "MAX" : "Telegram");
  const priority = ["send_failed", "delete_failed", "untracked", "send_retry", "delete_retry",
    "queued", "delete_pending", "sent", "missing", "deleted"];
  const status = priority.find(value => parts.some(part => part.status === value));
  const count = parts.filter(part => part.status === status).length;
  const suffix = count === parts.length ? "" : " · " + count + " из " + parts.length;
  summary.append(element("span", labels[status] + suffix, "tag " + status));
  details.append(summary);
  parts.sort((a, b) => a.id - b.id).forEach((part, index) => {
    if (parts.length > 1) {
      details.append(element("strong", "Часть " + (index + 1) + " из " + parts.length +
        " · " + labels[part.status], "part"));
    }
    details.append(history(part, start));
  });
  return details;
}

function messageTitle(status) {
  if (status === "queued" || status === "send_retry") return "Предпросмотр";
  if (status === "deleted" || status === "missing") return "Сохранённая копия";
  return "Сообщение";
}

function messagePanel(row) {
  const details = element("details", "", "message");
  const summary = element("summary", messageTitle(row.status));
  const body = element("div", "", "body");
  body.setAttribute("role", "status");
  details.append(summary, body);
  let current;
  details.addEventListener("toggle", async () => {
    current?.abort();
    body.replaceChildren();
    delete body.dataset.until;
    if (!details.open || !details.isConnected || !checkExpiry()) return;
    body.textContent = "Загрузка текста…";
    current = new AbortController();
    const { signal } = current;
    try {
      const data = await post("/reports/api/" + row.id + "/body", signal);
      if (signal.aborted || !details.open || !details.isConnected || !checkExpiry()) return;
      summary.textContent = messageTitle(data.status);
      const preview = data.status === "queued" || data.status === "send_retry";
      if (data.expired) {
        body.textContent = expiredText;
      } else if (data.body == null) {
        body.textContent = preview ? "Текст ещё не подготовлен." : "Текст не сохранился.";
      } else {
        if (data.body_until || !preview) body.dataset.until = data.body_until;
        body.replaceChildren(element("div", data.body));
        if (preview) body.prepend(element("small", "До отправки текст может измениться"));
        checkExpiry();
      }
    } catch {
      if (!signal.aborted && details.isConnected) {
        body.textContent = "Не удалось загрузить текст. Сверните и снова раскройте сообщение.";
      }
    }
  });
  return details;
}

function card(row) {
  const article = element("article");
  const date = /^(\d{4})-(\d{2})-(\d{2})$/.exec(row.event_date);
  const title = row.service + " · Напоминание" + (date ? " на " + date[3] + "." + date[2] : "");
  article.append(element("strong", title), element("div", plan(row), "meta"), messagePanel(row));
  for (const channel of ["telegram", "max"]) {
    const parts = row.deliveries.filter(item => item.channel === channel);
    if (parts.length) article.append(channelPanel(channel, parts, row.planned_at || row.queued_at));
  }
  return article;
}

function render(data) {
  const options = { timeZone: data.timezone, day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" };
  dateFormat = new Intl.DateTimeFormat("ru-RU", options);
  dayFormat = new Intl.DateTimeFormat("ru-RU", { timeZone: data.timezone, day: "2-digit", month: "2-digit" });
  timeFormat = new Intl.DateTimeFormat("ru-RU", {
    timeZone: data.timezone, hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  byId("updated").textContent = dateTime(Date.now()) + " · " + data.timezone;
  const service = byId("service");
  const selected = service.value;
  service.replaceChildren(new Option("Все служения", ""),
    ...data.services.map(item => new Option(item.name, item.id)));
  service.value = selected;
  byId("queued").textContent = data.counts.queue;
  byId("accepted").textContent = data.accepted;
  byId("deleted").textContent = data.counts.deleted;
  byId("errors").textContent = data.counts.error + (data.counts.retry || 0);
  byId("count").textContent = "Напоминания · " + data.total + " из " + data.all_cards;
  byId("rows").replaceChildren(...data.cards.map(card));
  if (!data.cards.length) {
    byId("rows").append(element("article", "Нет напоминаний с такими параметрами. Измените период или фильтры."));
  }
  const pages = Math.ceil(data.total / data.page_size);
  byId("pages").hidden = pages <= 1;
  byId("page").textContent = "Страница " + (page + 1) + " из " + pages;
  byId("previous").disabled = page === 0;
  byId("next").disabled = page + 1 >= pages;
  byId("status").textContent = "";
  byId("filters").hidden = false;
  byId("report").hidden = false;
}

async function load(target) {
  if (!checkExpiry()) return;
  request?.abort();
  request = new AbortController();
  const { signal } = request;
  byId("report").hidden = true;
  byId("rows").replaceChildren();
  byId("refresh").hidden = false;
  byId("refresh").disabled = true;
  byId("status").textContent = "Загрузка журнала…";
  const query = new URLSearchParams({ page: target });
  for (const id of ["days", "service", "channel", "state"]) {
    if (byId(id).value) query.set(id, byId(id).value);
  }
  try {
    const data = await post("/reports/api?" + query, signal);
    if (signal.aborted || !checkExpiry()) return;
    if (target && !data.cards.length) return load(0);
    page = target;
    render(data);
  } catch {
    if (!signal.aborted && !locked) {
      byId("status").textContent = "Журнал временно недоступен. Нажмите «Обновить», чтобы попробовать снова.";
    }
  } finally {
    if (!signal.aborted && !locked) byId("refresh").disabled = false;
  }
}

function applyTheme() {
  document.documentElement.dataset.theme = app?.colorScheme || "light";
}

applyTheme();
app?.onEvent("themeChanged", applyTheme);
app?.ready();
document.addEventListener("visibilitychange", checkExpiry);
window.addEventListener("pageshow", checkExpiry);
byId("filters").addEventListener("change", () => load(0));
byId("refresh").addEventListener("click", () => load(page));
byId("previous").addEventListener("click", () => load(page - 1));
byId("next").addEventListener("click", () => load(page + 1));
load(0);
