"use strict";
const {chromium} = require("playwright");
const {execFileSync} = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const smoke = require("../../tests/mini_app_browser.js");
const screens = require("./screens.json");

// This function runs inside the existing offline Mini App harness, identically for both SHAs.
async function scenarios({shot, one, open, go, tab, press, poster, frame, navigate, retry, delivered, detach}) {
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const until = async check => {
    for (let i = 0; i < 100; i++) {
      if (check()) return;
      await wait(40);
    }
    throw Error("Нет состояния " + check);
  };
  await open("app?page=services");
  await shot("services");
  await tab("Команда");
  await shot("team");
  await open("editor?service=assembly&month=2027-01&team=1");
  await shot("calendar");
  one("#settings").click();
  await shot("settings");
  one("dialog[open]").close();
  await press(".extra-service", "Служение");
  await shot("programme");
  one(".programme-item input").click();
  await press("#modal button", "Сохранить в черновик");
  await press(".task-month", "Ответственный по ХКЦ");
  await shot("task");
  await press("#sheet button", "Автоматически");
  await shot("suggest");
  await press("#modal button", "Применить к черновику");
  await press("#buttons button", "Проверить и утвердить");
  await shot("review");

  await open("app?page=more&service=left&month=2027-01");
  await go("main .linkrow", "Афиша");
  await until(() => poster("art").childElementCount);
  await shot("poster");
  poster("rPlan").click();
  await until(() => poster("rTiles").childElementCount === 3);
  await shot("plan");
  poster("rNow").click();
  await shot("confirm");
  poster("rBack").click();
  retry();
  await poster("rRefresh").onclick();
  poster("rNow").click();
  const win = frame.contentWindow, original = win.setTimeout;
  win.setTimeout = (fn, ms, ...args) => original(fn, ms === 45000 ? 80 : ms, ...args);
  poster("rOK").click();
  await wait(250);
  await poster("rRefresh").onclick();
  await shot("timeout", poster("rSave"));

  delivered();
  await go(".mini-parent", "Ещё");
  await go("main .linkrow", "Афиша");
  await until(() => poster("tgName").querySelector(".receipt"));
  poster("now").click();
  poster("ok").click();
  await until(() => poster("notice").textContent.includes("не подтверждён"));
  detach();
  poster("now").click();
  poster("ok").click();
  await wait(30);
  const view = one("#mini-main > div:last-child"), parent = view.parentNode;
  view.remove();
  await wait(1600);
  parent.append(view);
  await navigate(() => frame.contentWindow.location.reload());
  await until(() => poster("tgName").querySelector(".receipt"));
  await shot("repeat", poster("status"));
}

function assets(sha) {
  if (!/^[0-9a-f]{40}$/.test(sha)) throw Error("Expected commit SHA");
  const files = new Map([
    ["/", ["text/html", '<style>*{margin:0;border:0}iframe{display:block}</style><iframe></iframe>']],
    ["/fixture.js", ["text/javascript", 'window.Telegram={WebApp:{ready(){},expand(){},initData:"auth_date="+Math.floor(Date.now()/1000)}};window.fetch=parent.mockFetch;window.confirm=()=>false;']]
  ]);
  for (const name of ["app.html","team.html","editor.html","nav.js","nav.css","team.js","team.css",
                      "editor.js","editor.css","poster.js","poster.css"]) {
    const body = execFileSync("git", ["show", sha + ":bot/report_assets/" + name], {encoding:"utf8"});
    const type = name.endsWith(".js") ? "javascript" : name.split(".").pop();
    files.set("/reports/" + name.replace(/\.html$/, ""), ["text/" + type,
      body.replace("https://telegram.org/js/telegram-web-app.js", "/fixture.js")]);
  }
  return files;
}

async function capture(browser, files, dir, width) {
  const page = await browser.newPage({viewport:{width,height:800}, locale:"ru-RU",
    timezoneId:"Europe/Moscow", serviceWorkers:"block", reducedMotion:"reduce"});
  let timer;
  try {
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      const file = url.origin === "http://fixture.invalid" && files.get(url.pathname);
      if (!file) return route.abort();
      return route.fulfill({contentType:file[0] + "; charset=utf-8", body:file[1]});
    });
    const pending = new Set(Object.keys(screens));
    await page.exposeFunction("capture", async name => {
      if (!pending.delete(name)) throw Error("Unexpected screenshot");
      await page.screenshot({path:path.join(dir, width + "-" + name + ".png"),
        animations:"disabled", caret:"hide", timeout:8000});
    });
    await page.goto("http://fixture.invalid/");
    await Promise.race([
      page.evaluate("(" + smoke.toString() + ")(" + scenarios.toString() + ")"),
      new Promise((_, reject) => {timer = setTimeout(() => reject(Error("Capture timeout")), 45000);})
    ]);
    if (pending.size) throw Error("Missing screenshots " + [...pending]);
  } finally {
    clearTimeout(timer);
    await page.close();
  }
}

async function run() {
  const [base, head, output] = process.argv.slice(2);
  const browser = await chromium.launch({executablePath:process.env.CHROME || undefined});
  try {
    for (const [side, sha] of [["base", base], ["head", head]]) {
      const dir = path.join(output, side);
      fs.mkdirSync(dir);
      const files = assets(sha);
      for (const width of [320,390,1280]) {
        console.log(side, sha, width, browser.version());
        try { await capture(browser, files, dir, width); }
        catch (error) { console.error(error); process.exitCode = 1; }
      }
    }
  } finally { await browser.close(); }
}
run().catch(error => {console.error(error); process.exitCode = 1;});
