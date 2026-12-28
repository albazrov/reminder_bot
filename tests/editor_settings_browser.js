"use strict";

// Optional visual layout smoke test. Run with CHROME=/path/to/chrome node tests/editor_settings_browser.js.
const {spawnSync} = require("node:child_process");
const {mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} = require("node:fs");
const {resolve, join} = require("node:path");
const {pathToFileURL} = require("node:url");
const assert = require("node:assert/strict");
const chrome = process.env.CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const temp = resolve(__dirname, "../.tmp/tests");
mkdirSync(temp, {recursive: true});
const dir = mkdtempSync(join(temp, "settings-ui-"));
const asset = name => readFileSync(join(__dirname, "../bot/report_assets/editor." + name), "utf8");
const check = `
plan = {version: "a", service: {name: "Кухня"}};
const sample = {version: "a", has_chat: true, running: true, poll: {
  start_time: "09:00", deadline_time: "20:00", duration_days: 3, remind_days: 1,
  format: "tasks", day_from: 0, day_to: 0, month_min: 0, month_max: null, allocation_priority: 1,
  people: Array.from({length: 20}, (_, i) => ({key: String(i), name: "Ольга " + i, day: null})),
}};
pollPreferences(sample);
const sections = [...modal.querySelectorAll("details")];
const save = modal.querySelector("button.primary");
const closed = sections.map(section => section.offsetHeight);
for (const section of sections) section.querySelector("summary").click();
const expanded = sections.every((section,i) => section.open && section.offsetHeight > closed[i]);
const sticky = save.getBoundingClientRect().bottom <= innerHeight;
const personal = sections[3].querySelector("select");
personal.value = "-3";
personal.dispatchEvent(new Event("change", {bubbles:true}));
sections[3].querySelector("summary").click();
sections[3].querySelector("summary").click();
modal.scrollTop = modal.scrollHeight;
const fits = modal.scrollWidth <= modal.clientWidth && save.getBoundingClientRect().bottom <= innerHeight;
const pollOK = sections.length === 4 && expanded && personal.value === "-3" && !save.disabled && fits && sticky;
const sampleSlot = {day:"2027-01-03",task:"Скатерти",name:"Ольга",key:"s1",candidates:[
  {name:"Анна",key:"p1",load:3,dates:["2027-01-10"]}]};
const same = {day:sampleSlot.day,task:sampleSlot.task,new_name:"Анна",old_name:"Ольга"};
const other = {day:"2027-01-10",task:"Скатерти",new_name:"Ольга",old_name:"Анна"};
const linked = {day:sampleSlot.day,task:"Смена",new_name:"Анна",old_name:"Ольга"};
run = (payload, accept) => {
  if(payload.action !== "replacement_preview") throw Error("Unexpected action");
  accept({version:"a", options: [
    {swap_date:null,token:"a",changes:[same],warnings:[]},
    {swap_date:other.day,token:"b",changes:[same,other],warnings:[]},
    {swap_date:other.day,token:"c",changes:[same,other,linked],warnings:[],duty_changed:true}
  ]});
};
replacementDates({version:"a",slots:[sampleSlot]});
modal.querySelector(".replacement-row").click();
modal.querySelector(".replacement-row").click();
for(const index of [0,1]){
  const field = modal.querySelectorAll("select")[index];
  field.value = index === 0 ? other.day : "1";
  field.dispatchEvent(new Event("change"));
}
const swapOK = modal.querySelectorAll(".replacement-change").length === 3 &&
  modal.querySelector(".primary").textContent === "Подтвердить обмен" &&
  modal.scrollWidth <= modal.clientWidth;
if (pollOK && swapOK) {
  document.body.setAttribute("data-smoke", "passed");
}
`;
try {
  const page = join(dir, "editor.html");
  const html = asset("html").replace(/<script.*<\/script>/g, "")
    .replace(/<link.*>/, () => "<style>" + asset("css") + "</style>")
    .replace("</body>", () => "<script>window.Telegram={WebApp:{ready(){},expand(){},initData:'auth_date='+Math.floor(Date.now()/1000)}};" +
      asset("js").replace(/refresh\(\);\s*$/, "") + check + "</script></body>");
  writeFileSync(page, html);
  for (const width of [320, 390, 1280]) {
    const result = spawnSync(chrome, ["--headless", "--disable-gpu", "--disable-background-networking",
      "--no-default-browser-check", "--no-first-run", "--user-data-dir=" + join(dir, "profile"),
      "--window-size=" + width + ",760", "--dump-dom", pathToFileURL(page).href + "?service=kitchen&month=2027-01"],
    {encoding: "utf8", timeout: 20000});
    assert.equal(result.status, 0, String(result.error || result.stderr));
    assert.ok(result.stdout.includes('<body data-smoke="passed">'), "Layout failed at " + width +
      " · " + (result.stdout.match(/<dialog id="modal"[^>]*>(.*?)<\/dialog>/s)?.[1]?.slice(-650) || "empty dialog"));
    console.log("Poll settings and approved exchanges OK at", width);
  }
} finally {
  rmSync(dir, {recursive: true, force: true, maxRetries: 3});
}
