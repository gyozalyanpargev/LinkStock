"use strict";

const $ = (id) => document.getElementById(id);
const state = { data: null, dialog: null, shopId: null, chartKey: "" };

const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 });
const fmt = (value) => number.format(Math.round(value));
const toDate = (iso) => new Date(iso.length === 10 ? `${iso}T00:00:00` : iso);
const dayMonth = (iso) => toDate(iso).toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
const full = (iso) => toDate(iso).toLocaleDateString("ru-RU");
const moment = (iso) => toDate(iso).toLocaleString("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const days = (from, to) => Math.round((toDate(to) - toDate(from)) / 86400000) + 1;
const plural = (n, one, few, many) => {
  const tens = n % 100, ones = n % 10;
  if (tens > 10 && tens < 20) return many;
  return ones === 1 ? one : ones > 1 && ones < 5 ? few : many;
};
const daysText = (n) => `${fmt(n)} ${plural(n, "день", "дня", "дней")}`;

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === false || value == null) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.filter((c) => c != null));
  return node;
}

function svg(tag, attrs = {}, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function toast(message, isError = false) {
  $("toasts").replaceChildren(el("div", { class: `toast${isError ? " toast-error" : ""}` }, message));
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => $("toasts").replaceChildren(), isError ? 7000 : 3500);
}

async function api(method, path, body) {
  let response;
  try {
    response = await fetch(`/api${path}`, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body && JSON.stringify(body) });
  } catch {
    throw new Error("Программа не отвечает. Проверьте, запущен ли LinkStock.");
  }
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || "Не получилось. Повторите ещё раз.");
  return data;
}

async function act(work, done) {
  try {
    const result = await work();
    if (done) toast(done);
    return result ?? true;
  } catch (error) {
    toast(error.message, true);
    return null;
  } finally {
    await load();
  }
}

/* ---------------------------------------------------------------- данные */

let timer, turn = 0, lost = false;
async function load() {
  clearTimeout(timer);
  const mine = ++turn;
  try {
    const data = await api("GET", "/overview");
    if (mine !== turn) return;
    state.data = data;
    lost = false;
    render();
  } catch (error) {
    if (!lost) toast(error.message, true); // молчим, пока не заработает: одинаковые сообщения не нужны
    lost = true;
  }
  const busy = state.data?.shops.some((s) => Object.values(s.streams).some((x) => x.state === "loading"));
  if (mine === turn) timer = setTimeout(load, document.hidden ? 60000 : busy ? 1500 : 15000);
}

function render() {
  const { shops } = state.data;
  $("welcome").hidden = shops.length > 0;
  $("work").hidden = !shops.length;
  $("btn-add").hidden = !shops.length;
  if (!shops.length) return;
  $("shops").replaceChildren(...shops.map(shopCard));
  renderHistory();
  renderPush();
  $("events").replaceChildren(
    ...state.data.events.map((e) => el("li", { class: `l-${e.level}` }, el("time", {}, `${moment(e.at)}${e.shop && shops.length > 1 ? ` · ${e.shop}` : ""}`), e.message)),
  );
}

/* ---------------------------------------------------------------- магазины */

const RANK = ["blocked", "error", "loading", "waiting", "done"];

function shopCard(shop) {
  const states = Object.values(shop.streams).map((s) => s.state);
  const worst = RANK.find((r) => states.includes(r)) ?? "loading";
  const training = shop.kind === "training";
  const until = shop.token_until && `, действует до ${full(shop.token_until)}`;
  const ending = shop.token_days !== null && shop.token_days < 14;
  const button = (text, onclick) => el("button", { type: "button", class: "btn btn-small", onclick }, text);
  return el(
    "article", { class: `card shop t-${worst}` },
    el("div", { class: "head" },
      el("div", {}, el("h2", {}, shop.name),
        el("p", { class: "muted" }, training ? "Товары придуманы, WB не участвует" : `Wildberries · ключ …${shop.token_tail}${until}`, shop.goods ? ` · товаров ${fmt(shop.goods)}` : "")),
      el("div", { class: "actions" },
        button("Обновить сейчас", () => act(() => api("POST", `/shops/${shop.id}/refresh`), "Запускаю загрузку.")),
        training ? null : button("Сменить ключ", () => openShop(shop)),
        button("Удалить", () => removeShop(shop)))),
    ending ? el("p", { class: "note t-error" }, shop.token_days < 0 ? "Срок ключа закончился. Создайте новый и нажмите «Сменить ключ»." : `Ключ закончится через ${daysText(shop.token_days)}. Создайте новый заранее, чтобы в истории не было дыры.`) : null,
    el("div", { class: "streams" }, streamRow("Заказы", shop.streams.orders), streamRow("Остатки по дням", shop.streams.stock)),
  );
}

function streamRow(title, s) {
  const span = s.known_to ? `с ${full(s.known_from)} по ${full(s.known_to)}, ${daysText(days(s.known_from, s.known_to))}` : "ещё нет данных";
  const now = {
    done: () => `следующая загрузка ${moment(s.next_at)}`,
    loading: () => "загружается…",
    waiting: () => `WB просит подождать до ${moment(s.next_at)}`,
    error: () => `${s.error} Повторим ${moment(s.next_at)}.`,
    blocked: () => s.error,
  }[s.state]();
  return el("div", { class: `stream t-${s.state}` }, el("span", { class: "dot" }), el("span", {}, el("b", {}, title), ` ${span}`), el("p", { class: "muted" }, now));
}

function removeShop(shop) {
  const own = shop.kind === "wb" ? "Вся накопленная история этого магазина будет удалена. Заказы старше 90 дней WB заново не отдаст." : "Учебные данные будут удалены.";
  if (window.confirm(`Удалить «${shop.name}»? ${own}`)) act(() => api("DELETE", `/shops/${shop.id}`), "Магазин удалён.");
}

/* ---------------------------------------------------------------- история */

function renderHistory() {
  const { shops, season_days: season } = state.data;
  const streams = shops.map((s) => s.streams.orders).filter((s) => s.known_to);
  const from = streams.map((s) => s.known_from).sort().at(-1);
  const to = streams.map((s) => s.known_to).sort()[0];
  const have = from && to && from <= to ? days(from, to) : 0;
  $("saved").textContent = have ? `${daysText(have)}, с ${full(from)}` : "";
  $("season-fill").style.width = `${Math.min(have / season, 1) * 100}%`;
  $("season").setAttribute("aria-valuenow", Math.min(have, season));
  $("season-text").textContent = have >= season ? "Полный сезон есть" : `до полного сезона ${daysText(season - have)}`;
  renderChart();
}

function niceMax(value) {
  const power = 10 ** Math.floor(Math.log10(Math.max(value, 1)));
  return [1, 1.5, 2, 3, 4, 5, 6, 8, 10].map((k) => k * power).find((v) => v >= value);
}

function renderChart() {
  const list = state.data.days, box = $("chart");
  const width = Math.max(box.clientWidth, 280);
  const key = `${width} ${JSON.stringify(list)}`;
  if (key === state.chartKey) return; // данные не изменились: не стираем график под мышью
  state.chartKey = key;
  if (!list.length) return box.replaceChildren(el("p", { class: "muted" }, "График появится, когда придут первые данные."));
  const left = 46, right = 6, top = 24, h1 = 150, gap = 36, h2 = 100, bottom = 20;
  const step = (width - left - right) / list.length, bar = Math.max(step - (step > 5 ? 1.5 : 0.5), 1);
  const base1 = top + h1, base2 = base1 + gap + h2, height = base2 + bottom;
  const max1 = niceMax(Math.max(...list.map((d) => d.orders), 4)), max2 = niceMax(Math.max(...list.map((d) => d.stock ?? 0), 4));
  const x = (i) => left + i * step, y1 = (v) => base1 - (v / max1) * h1, y2 = (v) => base2 - (v / max2) * h2;
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "img", "aria-label": `Заказы и остаток по дням, ${list.length} дней` });
  root.append(svg("text", { class: "title", x: 0, y: 13 }, "Заказы без отмен, штук в день"), svg("text", { class: "title", x: 0, y: base1 + 24 }, "Остаток на всех складах, штук"));
  for (const [max, y] of [[max1, y1], [max2, y2]]) {
    for (const part of [0, 0.5, 1]) {
      root.append(svg("line", { class: part ? "grid-line" : "axis-line", x1: left, x2: width - right, y1: y(max * part), y2: y(max * part) }), svg("text", { x: left - 6, y: y(max * part) + 4, "text-anchor": "end" }, fmt(max * part)));
    }
  }
  let run = [];
  const flush = () => {
    if (!run.length) return;
    const line = run.map(([i, v], k) => `${k ? "L" : "M"}${(x(i) + bar / 2).toFixed(1)} ${y2(v).toFixed(1)}`).join("");
    root.append(svg("path", { class: "stock-area", d: `${line}L${x(run.at(-1)[0]) + bar / 2} ${base2}L${x(run[0][0]) + bar / 2} ${base2}Z` }), svg("path", { class: "stock-line", d: line }));
    run = [];
  };
  let lastX = -99;
  list.forEach((d, i) => {
    root.append(svg("rect", { class: "fact", x: x(i), y: y1(d.orders), width: bar, height: base1 - y1(d.orders) }));
    if (d.stock === null) flush();
    else run.push([i, d.stock]);
    if (toDate(d.day).getDate() === 1 && x(i) - lastX > 40 && x(i) < width - 34) {
      root.append(svg("text", { x: x(i), y: height - 5 }, toDate(d.day).toLocaleDateString("ru-RU", { month: "short" }).replace(".", "")));
      lastX = x(i);
    }
  });
  flush();
  const band = svg("rect", { class: "hover-band", y: top, width: Math.max(step, 2), height: base2 - top });
  root.append(band);
  root.addEventListener("pointermove", (event) => {
    const rect = root.getBoundingClientRect();
    const i = Math.floor(((event.clientX - rect.left) * (width / rect.width) - left) / step);
    const d = list[i];
    band.classList.toggle("on", Boolean(d));
    $("tip").hidden = !d;
    if (!d) return;
    band.setAttribute("x", x(i));
    const lines = [`Заказов: ${fmt(d.orders)}`, d.cancelled ? `Отменили: ${fmt(d.cancelled)}` : null, d.stock === null ? "Остаток неизвестен" : `Остаток: ${fmt(d.stock)}`].filter(Boolean);
    $("tip").replaceChildren(el("b", {}, dayMonth(d.day)), ...lines.flatMap((t) => [el("br"), t]));
    const flip = event.clientX > window.innerWidth - 180;
    $("tip").style.left = `${event.clientX + (flip ? -$("tip").offsetWidth - 12 : 12)}px`;
    $("tip").style.top = `${event.clientY + 12}px`;
  });
  root.addEventListener("pointerleave", () => { $("tip").hidden = true; band.classList.remove("on"); });
  box.replaceChildren(root);
}

/* ---------------------------------------------------------------- NextStock */

function renderPush() {
  const { push, shops } = state.data;
  const ready = shops.every((s) => Object.values(s.streams).every((x) => x.known_to));
  $("push-text").textContent = push.error && push.auto ? push.error : push.last ? `Последний раз передано ${moment(push.last)}.` : "Прогноз и закупка считаются в NextStock. Передайте туда заказы и остатки.";
  $("btn-push").disabled = !ready;
  $("auto").checked = push.auto;
  $("auto-row").hidden = !push.last;
}

async function openPush() {
  showDialog("push", "Передать в NextStock");
  $("push-go").hidden = true;
  $("push-report").replaceChildren(el("p", { class: "muted" }, "Собираю данные и проверяю…"));
  try {
    const { first, last, report } = await api("POST", "/push/check", { replace: false });
    if (state.dialog !== "push") return;
    const warn = report.warnings.filter((w) => !w.startsWith("Нет себестоимости"));
    $("push-report").replaceChildren(
      el("p", {}, `Товаров: ${fmt(report.products)}, дней: ${fmt(days(first, last))}, с ${full(first)} по ${full(last)}.`),
      el("p", { class: `note ${report.fresh ? "t-error" : "t-done"}` }, report.fresh ? "Примерные или учебные данные в NextStock будут заменены этими." : "Новые дни добавятся, прежние обновятся. Правки прогноза и заказы поставщикам останутся."),
      ...warn.map((w) => el("p", { class: "note t-loading" }, w)),
      el("p", { class: "muted" }, "Себестоимости, поставщиков и сроков поставки WB не знает. Впишите их один раз через Excel в NextStock, лист «Товары»."),
    );
    $("push-go").hidden = false;
  } catch (error) {
    $("push-report").replaceChildren(el("p", { class: "note t-blocked" }, error.message));
  }
}

$("push-go").addEventListener("click", async (event) => {
  event.target.disabled = true;
  event.target.textContent = "Передаю…";
  if (await act(() => api("POST", "/push", { replace: false }), "Передано. Откройте NextStock и обновите страницу.")) $("dialog").close();
  event.target.disabled = false;
  event.target.textContent = "Передать";
});

/* ---------------------------------------------------------------- окно */

function showDialog(kind, title) {
  state.dialog = kind;
  $("dialog-title").textContent = title;
  $("shop-form").hidden = kind !== "shop";
  $("push-box").hidden = kind !== "push";
  $("dialog").showModal();
}

function openShop(shop = null) {
  state.shopId = shop?.id ?? null;
  $("shop-form").reset();
  $("token-report").replaceChildren();
  $("name-row").hidden = Boolean(shop);
  $("shop-name").required = !shop;
  $("shop-save").textContent = shop ? "Сменить ключ" : "Подключить";
  showDialog("shop", shop ? `Новый ключ для «${shop.name}»` : "Подключить магазин Wildberries");
  $(shop ? "shop-token" : "shop-name").focus();
}

$("dialog").addEventListener("close", () => { state.dialog = null; $("shop-token").value = ""; });
$("dialog-close").addEventListener("click", () => $("dialog").close());

let look = 0;
$("shop-token").addEventListener("input", async () => {
  const mine = ++look, token = $("shop-token").value.trim();
  $("token-report").replaceChildren();
  if (token.length < 20) return;
  let nodes;
  try {
    const r = await api("POST", "/token", { token });
    nodes = [
      ...r.problems.map((t) => el("p", { class: "note t-blocked" }, t)),
      ...r.warnings.map((t) => el("p", { class: "note t-error" }, t)),
      r.problems.length ? null : el("p", { class: "note t-done" }, `Ключ подходит: ${r.kind}, действует до ${full(r.until)}.`),
    ];
  } catch (error) {
    nodes = [el("p", { class: "note t-blocked" }, error.message)];
  }
  if (mine === look) $("token-report").replaceChildren(...nodes.filter(Boolean));
});

$("shop-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("shop-save").disabled = true;
  const token = $("shop-token").value.trim();
  const id = state.shopId;
  const ok = await act(
    () => (id ? api("PUT", `/shops/${id}/token`, { token }) : api("POST", "/shops", { name: $("shop-name").value.trim(), token })),
    id ? "Ключ обновлён." : "Магазин подключён, загрузка началась.",
  );
  $("shop-save").disabled = false;
  if (ok) $("dialog").close();
});

$("btn-add").addEventListener("click", () => openShop());
$("w-add").addEventListener("click", () => openShop());
$("w-training").addEventListener("click", () => act(() => api("POST", "/shops/training"), "Учебный магазин подключён, загрузка началась."));
$("btn-push").addEventListener("click", openPush);
$("auto").addEventListener("change", (event) => act(() => api("PUT", "/push/auto", { on: event.target.checked })));
$("btn-theme").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem("linkstock-theme", next);
  } catch {
    // хранилище недоступно: тема останется до закрытия страницы
  }
});
document.addEventListener("visibilitychange", () => document.hidden || load());
let resizeTimer;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => state.data?.shops.length && renderChart(), 120);
});

load();
