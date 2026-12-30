"use strict";

// Offline navigation test for the design prototype, using the same Chrome setup as the editor.
const assert = require("node:assert/strict");
const {spawnSync} = require("node:child_process");
const {mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} = require("node:fs");
const {resolve, join} = require("node:path");
const {pathToFileURL} = require("node:url");

function checkNavigation() {
  const d = $("sheet");
  const find = selector => d.querySelector(selector);
  const title = () => d.open ? $("modalHeading").textContent : "";
  let failure = "", count = 0;
  window.addEventListener("error", event => { failure = event.message; });
  function check(ok, expected) {
    if (!ok || failure) throw Error(title() + " / " + expected + " " + failure);
  }
  function click(element) {
    check(element && !element.disabled, element?.dataset.go || "missing control");
    element.click();
    check(!failure, "click");
  }
  const go = action => click(find('[data-go="' + action + '"]:not([data-return])'));
  const model = () => JSON.stringify([plans, people, taskRules, draftMode, delivery, custom, notifications, pollConfig]);
  navigate(3);
  const switchButton = () => document.querySelector('[data-go="switchService"]');
  const beforeSwitch = model();
  click(switchButton());
  check(serviceIcon === "order" && roles.length === 2 && !draftMode, "order service");
  for (const page of [0, 1, 2, 4, 5, 6, 7, 8, 9, 3]) {
    navigate(page);
    check((page === 3 || !$("stage").textContent.includes("Кухня")) && !$("stage").textContent.includes("undefined"), "order page " + page);
  }
  for (const source of [1, 2, 0]) {
    sourceId = source;
    if (source === 0) {
      plan().poll = {state:"open", members:activeMembers(), responses:{}};
      demoAnswers(plan().poll, 3);
      pollPreview();
    } else preview();
    check(title() === ["Предварительный график", "Проверка расчёта", "Проверка файла"][source], "order preview");
    check(generate().every(row => row.length === 4 && row[0] != null), "order seats");
    closeSheet();
  }
  delete plan().poll;
  custom.common = "Орг. команда";
  click(switchButton());
  check(serviceIcon === "kitchen" && model() === beforeSwitch, "restore kitchen");
  click(switchButton());
  check(custom.common === "Орг. команда", "restore order");
  function pickRole(id) {
    handleAction(document.querySelector('[data-go="roleMenu"]'));
    go("pickRole:" + id);
  }
  pickRole(0);
  check(serviceIcon === "kitchen" && !switchButton(), "admin only sees kitchen");
  pickRole(1);
  check(switchButton(), "superadmin sees both services");
  for (const method of ["cross", "back", "cancel"]) {
    function back(expected) {
      const cross = find(".sheetTitle button"), button = find(".sheetActions [data-return]");
      check(d.open && cross && (!button || cross.dataset.go === button.dataset.go), "return action");
      const before = model();
      if (method === "cancel") d.dispatchEvent(new Event("cancel", {cancelable: true}));
      else click(method === "back" && button ? button : cross);
      check(title() === expected && model() === before, method + " → " + expected);
      count++;
    }
    function roundTrip(action) {
      const parent = title();
      go(action);
      back(parent);
    }
    demoReset();
    defaults();
    navigate(0);
    actionsMenu();
    const menu = title();
    for (const key of ["history", "workload", "picture", "archiveAsk"]) roundTrip(key);
    go("workload");
    roundTrip("editDay:0:0:0");
    back(menu);
    go("view");
    $("updatePolicy").value = "1";
    roundTrip("viewSample");
    back(menu);
    go("view");
    check($("updatePolicy").value === "1", "update policy");
    back(menu);
    go("pollSettings");
    $("pollStart").value = "18:00";
    $("autoStart").checked = true;
    back(menu);
    go("pollSettings");
    check($("pollStart").value === "18:00" && $("autoStart").checked, "poll draft");
    back(menu);
    go("editDays");
    const dates = title();
    go("editDays:0:draft");
    go("toggleDate:0");
    const chosen = dateEdit.days.join();
    roundTrip("checkDays");
    back(dates);
    go("editDays:0:draft");
    check(dateEdit.days.join() === chosen, "dates");
    back(dates);
    back(menu);
    go("swaps");
    go("swaps:0");
    const swaps = title();
    go("swapSeat:0:0");
    roundTrip(find('[data-go^="swapReview:"]').dataset.go);
    roundTrip("approvedExchange:0:0");
    roundTrip("swapAdd:0:0");
    back(swaps);
    back(menu);
    go("texts:actions");
    const texts = title();
    go("template:pub");
    $("templateValue").value = "Черновой заголовок";
    roundTrip("revert");
    back(texts);
    go("template:pub");
    check($("templateValue").value === "Черновой заголовок", "template draft");
    back(texts);
    back(menu);
    go("publication");
    const publicationTitle = title();
    $("extraText").value = "Разовый текст";
    go("notePosition:1");
    go("pubTexts");
    const list = title();
    go("template:common");
    $("templateValue").value = "Общий текст";
    back(list);
    back(publicationTitle);
    go("pubPreview");
    go("channel:1");
    back(publicationTitle);
    check($("extraText").value === "Разовый текст" && composer.after, "publication");
    back("Закрыть подготовку?");
    back(publicationTitle);
    back("Закрыть подготовку?");
    go("pubExit");
    check(title() === menu, "publication origin");
    back("");
    showMember(0);
    $("memberName").value = "Тестовое имя";
    updateMember(0);
    roundTrip("memberCheck:0");
    const profile = title();
    go("bindMember:0");
    const chat = title();
    go("bindPick");
    roundTrip("bindReview:0");
    back(chat);
    back(profile);
    check($("memberName").value === "Тестовое имя", "binding draft");
    $("excludeMember").checked = true;
    updateMember(0);
    roundTrip("memberCheck:0");
    back("");
    showMember(0);
    check($("memberName").value === "Тестовое имя" && $("excludeMember").checked, "profile draft");
    back("");
    startAdd();
    $("newFull").value = "Тест";
    roundTrip("addCheck");
    back("");
    startAdd();
    check($("newFull").value === "Тест", "new member");
    back("");
    taskSettings(0);
    for (const key of ["size", "day", "link", "level", "texts", "help"]) roundTrip("taskEdit:0:" + key);
    const task = title();
    go("taskEdit:0:day");
    $("taskDay").value = "1";
    back(task);
    go("taskEdit:0:day");
    check($("taskDay").value === "1", "task draft");
    back(task);
    roundTrip("periodMode:0");
    back("");
    personalList();
    const tasks = title();
    go("personalTask:0");
    const personal = title();
    go("noticeText:-1:personal:0");
    $("noticeMode").value = "1";
    $("noticeValue").value = "Текст напоминания";
    back(personal);
    go("noticeText:-1:personal:0");
    check($("noticeMode").value === "1" && $("noticeValue").value === "Текст напоминания", "notice draft");
    back(personal);
    back(tasks);
    back("");
    noticeEditor(-1, "item", -1);
    $("notifyTime").value = "09:15";
    $("notifyEnabled").checked = false;
    back("");
    noticeEditor(-1, "item", -1);
    check($("notifyTime").value === "09:15" && !$("notifyEnabled").checked, "reminder settings");
    back("");
    editSlot(0, 0);
    roundTrip("remove:0:0");
    roundTrip("add:0:0");
    const slot = title();
    go("exchange:0:0");
    roundTrip(find('[data-go^="exchangeCheck:"]').dataset.go);
    $("onlySameTask").checked = true;
    back(slot);
    go("exchange:0:0");
    check($("onlySameTask").checked, "exchange filter");
    back(slot);
    back("");
    review();
    roundTrip("approve");
    back("");
    review();
    go("approve");
    go("approveFinal");
    const approved = title();
    go("publication");
    roundTrip("pubPreview");
    check($("extraText").value === "Разовый текст", "saved draft");
    back("Закрыть подготовку?");
    go("pubExit");
    check(title() === approved, "approved origin");
    back("");
    monthId = 2;
    draftMode = false;
    previewPoll(true);
    startPoll();
    const pollTitle = title();
    roundTrip("finish");
    go("periodList");
    const period = title();
    go("periodDates:0");
    go("periodNone:0");
    roundTrip("periodSave:0");
    go("periodAll:0");
    back(period);
    go("periodDates:0");
    check(periodDates.days.length === month().days.length, "poll dates");
    back(period);
    back(pollTitle);
    go("pollDraft");
    roundTrip("apply");
    back(pollTitle);
    back("");
    stopPoll("Демо");
    managePoll();
    roundTrip("restart");
    back("");
    showMonth();
    back("");
  }
  return count;
}

const chrome = process.env.CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const temp = resolve(__dirname, "../.tmp/tests");
mkdirSync(temp, {recursive: true});
const dir = mkdtempSync(join(temp, "prototype-"));
try {
  const file = join(dir, "test.html");
  const source = readFileSync(process.argv[2] || resolve(__dirname, "../docs/REMINDER_MINI_APP.html"), "utf8");
  const test = '<script>try { parent.document.body.dataset.count = (' + checkNavigation.toString() +
    ')(); } catch(e) {parent.document.body.dataset.failure = e.message + " " + e.stack;}</script>';
  const html = source.replace("</body>", () => test + "</body>").replaceAll("&", "&amp;").replaceAll('"', "&quot;");
  for (const width of [319, 390, 1280]) {
    writeFileSync(file, '<body><iframe width="' + width + '" height="864" srcdoc="' + html + '"></iframe></body>');
    const result = spawnSync(chrome, ["--headless", "--no-first-run", "--disable-background-networking",
      "--disable-gpu", "--user-data-dir=" + join(dir, "profile"), "--dump-dom", pathToFileURL(file).href],
    {encoding: "utf8", timeout: 30000, maxBuffer: 4000000});
    assert.equal(result.status, 0, String(result.error || result.stderr));
    const count = Number(result.stdout.match(/<body data-count="(\d+)"/)?.[1]);
    assert.ok(count > 0, result.stdout.slice(0, 480));
    console.log(width, count, "return checks passed");
  }
} finally {
  rmSync(dir, {recursive: true, force: true, maxRetries: 3});
}
