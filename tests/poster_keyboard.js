"use strict";
// Run with Playwright available on NODE_PATH. All network requests are intercepted.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {join}=require("node:path");
const assets=join(__dirname,"../bot/report_assets");
const pixel="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
const rich=[{text:"План · {период}",marks:"",url:""}];
const config={rich,weeks:1,routes:[],folders:["/TEST/Служение","/TEST/Копия"],freq:0,count:5,day:4,time:"18:00",lead:24,
  owner:0,mode:0,paused:true,tg:false,cid:"",sendAs:0,disk:true,formats:1,file:"Афиша_{формат}.png"};
const settings={images:{slide:pixel,tg:pixel},moscow:"2027-01-01T19:00",savedDatesByLead:{24:"2027-01-01"},
  date:"2027-01-01",canSkip:false,standard:"/TEST",choices:[],labels:[],errors:[],fingerprint:"a",
  config,log:[],revision:1,period:"10 января — 7 февраля",start:"2027-01-10",publish:"08.01.2027 · 18:00 мск",
  prepare:"07.01.2027 · 18:00 мск",paths:config.folders.flatMap(dir=>["16x9","1x1"].map(fmt=>dir+"/Афиша_"+fmt+".png"))};

async function run(browser,width){
 const page=await browser.newPage({viewport:{width:width+40,height:950}});
 page.setDefaultTimeout(4000);
 let conflict=false,requests=0,retryPayload,opened=false;
 let failure=false,pending=width===320;
 await page.route("**/*",route=>{
   const url=new URL(route.request().url()),path=url.pathname;
   if(path==="/")return route.fulfill({contentType:"text/html",body:
     '<button>Start</button><br><iframe width="'+width+'" height="800" src="/app"></iframe><br><button>End</button>'});
   if(path==="/app")return route.fulfill({contentType:"text/html; charset=utf-8",body:
     readFileSync(join(assets,"app.html"),"utf8").replace(/<script defer src="(?!poster.js).*?<\/script>/g,"")});
   if(path==="/posters"){
     const action=url.searchParams.get("action");
     if(conflict&&action==="draft")return route.fulfill({status:409,json:{field:"conflict",error:"Изменена версия"}});
     if(conflict&&action==="settings")requests++;
     if(action==="settings"&&(pending||conflict)){
       pending=false;
       return route.fulfill({status:409,json:{field:"dispatch",error:"Проверяем доставку."}});
     }
     if(action==="approve")retryPayload=route.request().postDataJSON();
     if(action==="draft"&&route.request().postDataJSON().retryStart){
       opened=true;
       return route.fulfill({json:{...settings,config:{...config,paused:false},retryView:true,
         rejected:true,retryStart:"2027-01-03",start:"2027-01-03",period:"3 января",fingerprint:"old"}});
     }
     if(!action.startsWith("reading"))return route.fulfill({json:{...settings,
       retryStart:retryPayload?null:"2027-01-03",config:retryPayload?config:{...config,paused:false,
         rich:opened?[{...rich[0],text:"Новая подпись"}]:rich}}});
     if(failure)return route.abort();
     return route.fulfill({json:{config:{root:"/TEST/ПЛАН ЧТЕНИЯ/2027/png",time:"18:00",day:6,tg:"",max:"",rich},
       folder:"02 нед 04.01-10.01",period:"4–10 января",due:"03.01.2027",images:[pixel,pixel,pixel]}});
   }
   if(["/poster.js","/poster.css","/nav.css"].includes(path))return route.fulfill({path:join(assets,path)});
   return route.abort();
 });
 await page.goto("http://fixture.invalid/");
 const frame=page.frames()[1],loc=selector=>frame.locator(selector);
 const mounting=frame.evaluate(()=>window.mountPoster(document.querySelector("main"),"test",true));
 if(width===320){
   await loc("#notice").filter({hasText:"Проверяем доставку"}).waitFor();
   assert.ok(await loc(".grid").evaluate(node=>node.inert));
 }
 await mounting;
 await loc("#retryWindow").click();
 await loc("#retryWindow").filter({hasText:"Вернуться"}).waitFor();
 assert.ok(await loc("#now").isDisabled());
 await loc("#retryWindow").click();
 await loc("#retryWindow").filter({hasText:"Неудачные"}).waitFor();
 assert.equal(await loc("#cap").textContent(),"Новая подпись");
 await loc("#retryWindow").click();
 await loc("#approve").filter({hasText:"Повторить"}).click();
 assert.equal(await loc("#reviewPeriod").innerText(),"3 января");
 await loc("#ok").click();
 await loc("#retryWindow").waitFor({state:"hidden"});
 assert.equal(retryPayload.retryStart,"2027-01-03");
 assert.equal(retryPayload.fingerprint,"old");
 const press=key=>page.keyboard.press(key);
 async function focused(selector){
   assert.equal(await page.evaluate(()=>document.activeElement.tagName),"IFRAME",width+" focus escaped");
   assert.ok(await loc(selector).evaluate(el=>el.getRootNode().activeElement===el),width+" expected "+selector);
 }
 await loc("#releaseHistory summary").click();
 assert.ok(await loc("#releaseHistory").evaluate(node=>node.open));
 await loc("#releaseHistory summary").click();
 assert.ok(!await loc("#releaseHistory").evaluate(node=>node.open));
 for(const index of [1,3,2,0,2,2]){
   await frame.evaluate(()=>window.scrollTo(0,document.documentElement.scrollHeight));
   await loc("#tabs button").nth(index).click();
   const [top,bottom]=await frame.evaluate(()=>{
     const root=document.querySelector("main>div").shadowRoot;
     return [root.querySelector(".panel:not([hidden])").getBoundingClientRect().top,
             root.querySelector("#tabs").getBoundingClientRect().bottom];
   });
   assert.ok(top>=bottom-1&&top<bottom+45,width+" tab "+index+" "+top+" "+bottom);
 }
 for(const [toggle,content] of [["#folderHelp","#folderHint"],["#filePaths summary","#paths"]]){
   assert.ok(!await loc(content).isVisible());
   await loc(toggle).click();
   assert.ok(await loc(content).isVisible());
   if(content==="#paths"){
     assert.equal(await loc(content).textContent(),settings.paths.join("\n\n"));
     assert.ok(await loc(content).evaluate(n=>n.scrollWidth<=n.clientWidth+1));
   }
   await loc(toggle).click();
   assert.ok(!await loc(content).isVisible());
 }
 const boxes=loc(".variables");
 assert.equal(await boxes.count(),3);
 for(const [i,selector] of ["#folders textarea","#folders textarea","#file"].entries()){
   const input=loc(selector).nth(i===1?1:0),box=boxes.nth(i);
   assert.ok(!await box.evaluate(node=>node.open));
   const initial=await input.inputValue();
   await input.focus();
   await input.evaluate(node=>node.setSelectionRange(1,3));
   await box.locator("summary").click();
   assert.equal(await box.locator("button").count(),7);
   await box.locator('[data-insert="год"]').click();
   assert.equal(await input.inputValue(),initial.slice(0,1)+"{год}"+initial.slice(3));
   await input.fill(initial);
   await box.locator("summary").click();
 }
 if(width===390){
   conflict=true;
   await loc("#file").fill("draft_{формат}.png");
   await loc("#save").filter({hasText:"Проверить мой вариант"}).waitFor();
   page.once("dialog",dialog=>dialog.accept());
   await loc("#save").click();
   await loc("#notice").filter({hasText:"Проверяем доставку"}).waitFor();
   await loc("#file").fill("new_{формат}.png");
   await loc("#notice").filter({hasText:"Изменена версия"}).waitFor();
   await page.waitForTimeout(1650);
   assert.equal(requests,1);
   assert.match(await loc("#notice").textContent(),/Изменена версия/);
   conflict=false;
 }
 for(const opener of ["#editCaption","#readingCaption"]){
   if(opener==="#readingCaption"){
     await loc("#rPlan").click();
     await loc("#rTiles img").first().waitFor();
     failure=true;await loc("#checkReading").click();
     await loc("#rMessage").getByText("Проверяем файлы…").waitFor({state:"hidden"});
     assert.equal(await loc("#rTiles img").count(),0);
     assert.equal(await loc("#rStatus").textContent(),"Нет проверки");
     failure=false;await loc("#checkReading").click();
     await loc("#rTiles img").nth(2).waitFor();
     await loc("#rTime").fill("19:00");
     assert.equal(await loc("#rTiles img").count(),0);
     await loc("#rFold summary").click();
   }
   await loc(opener).click();
   const bold='[data-c="bold"]',link='[data-c="link"]';
   await loc(bold).focus();await press("Shift+Tab");await focused("#apply");
   await press("Tab");await focused(bold);
   await loc("#rCaption").focus();await press("End");await page.keyboard.type("abc");
   await press("Shift+ArrowLeft");await press("Shift+ArrowLeft");await press("Shift+ArrowLeft");
   await loc(link).focus();await press("Enter");
   assert.equal(await loc("#rText").inputValue(),"abc");
   await press("Shift+Tab");await focused("#rLink .primary");
   await press("Tab");await focused("#rText");
   await press("Escape");await focused(link);
   assert.ok(await loc("#edit").isVisible());
   await press("Enter");await loc("#rUrl").fill("https://example.org/");
   await loc("#rLink .primary").click();
   assert.equal(await loc("#rCaption a").textContent(),"abc");
   await press("Escape");await focused(opener);
   await press("Enter");assert.equal(await loc("#rCaption").textContent(),rich[0].text);
   await press("Escape");await focused(opener);
 }
 await page.close();
 console.log(width,"OK");
}
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME||"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"});
 try{for(const width of [320,390,1280])await run(browser,width)}finally{await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1});
