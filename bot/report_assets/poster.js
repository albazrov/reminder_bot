"use strict";
window.mountPoster = async (main,initData,admin)=>{
  const host=document.createElement("div"), root=host.attachShadow({mode:"open"});
  main.append(host);
  root.append(document.getElementById("posterTemplate").content.cloneNode(true));
  const $=id=>root.getElementById(id);
  const text=(id,value)=>{$(id).textContent=value;};
  let current,savedConfig,wide=false,recheck=false,sequence=0,timer;
  const indexed=["freq","day","owner","mode","sendAs","formats"];
  const api=async(action,body,offset,size,key)=>{
    const upload=action==="upload";
    const response=await fetch("posters?action="+action+(upload?"&revision="+current.revision+"&offset="+offset+"&size="+size:""),{
      method:"POST", headers:{...(key?{"X-Poster-Upload":key}:{}),"X-Telegram-Init-Data":initData,"Content-Type":upload?"application/octet-stream":"application/json"},
      body:upload?body:JSON.stringify(body)
    });
    const data=await response.json().catch(()=>({}));
    if(!response.ok){
      const error=Error(data.error||"Афиша недоступна. Проверьте подключение и права.");
      error.field=data.field;
      throw error;
    }
    return data;
  };
  function config(){
    const c={};
    for(const [k,v] of Object.entries(current.config)){
      c[k]=indexed.includes(k)?$(k).selectedIndex:typeof v==="boolean"?$(k).checked:
        typeof v==="number"?Number($(k).value):$(k).value.trim();
    }
    return c;
  }
  function art(){
    $("wide").classList.toggle("active",wide);
    $("square").classList.toggle("active",!wide);
    $("art").classList.toggle("wide",wide);
    $("art").replaceChildren();
    if(!current?.images)return;
    const img=document.createElement("img");
    img.alt=current.period;
    img.src="data:image/png;base64,"+current.images[wide?"slide":"tg"];
    $("art").append(img);
    $("slidePreview").src="data:image/png;base64,"+current.images.slide;
  }
  function recipientCheck(label,error=false){
    const enabled=$("tg").checked;
    $("recipientCheck").hidden=!enabled||!label;
    $("recipientCheck").classList.toggle("note",error);
    $("cid").setAttribute("aria-invalid",String(enabled&&error));
    text("recipientCheck",label);
    $("tgTarget").hidden=$("reviewTg").hidden=!enabled;
    const name=error?"Получатель не подтверждён":label;
    text("tgName",name);text("reviewChannel",name);
    text("tgMode",error?$("cid").value.trim():$("sendAs").value);
  }
  function failed(error){
    if(error.field==="cid")recipientCheck(error.message,true);
    else recipientCheck("Проверка не завершена");
    text("notice",error.message);
    const c=config();
    const changed=["tg","cid","sendAs"].some(k=>c[k]!==savedConfig[k]);
    $("approve").disabled=!c.paused||(error.field==="cid"&&changed);
    if($("paused").checked)text("approve","Сохранить паузу");
  }
  function show(data){
    current=data;
    const c=data.config;
    art();
    $("approve").disabled=!!data.warning&&!c.paused;
    text("approve",data.failed?"Повторить загрузку на Диск":c.paused?"Сохранить паузу":"Проверить и одобрить");
    text("status",c.paused?"Пауза":data.approved?"Одобрено":"На проверке");
    text("notice",data.warning||(c.paused?"Выпуск приостановлен. Снимите паузу на вкладке «График».":"Проверьте даты, получателей и оба формата."));
    $("log").replaceChildren();
    for(const entry of data.log){const li=document.createElement("li");li.textContent=entry;$("log").append(li);}
    recipientCheck(data.recipientError||data.channel||"",!!data.recipientError);
    if(data.recipientError){
      text("notice",data.recipientError);
      $("approve").disabled=!c.paused&&!data.failed;
    }
    if(data.warning)return;
    const complete=data.approved && !data.recipientError && !data.failed && !c.paused;
    if(complete){
      $("approve").disabled=true;
      text("notice","Выпуск одобрен. Изменения потребуют повторной проверки.");
    }
    text("period",data.period);text("year",data.start.slice(0,4));
    text("when",data.prepare);text("publish",data.publish);
    text("recipient",c.owner?"Администраторам «Собрания»":"Вам в личные сообщения");
    text("interval",c.freq===2?"Только вручную":(c.freq?"Раз в две недели по ":"Еженедельно по ")+
      ["понедельникам","вторникам","средам","четвергам","пятницам","субботам","воскресеньям"][c.day]);
    text("policy",c.mode?"Автоматически после проверок":"Без одобрения новый выпуск не выйдет.");
    text("parentPath",data.paths[0].split("/").slice(0,-2).join("/")+"/");
    text("paths",data.paths.join("\n"));text("reviewFiles",data.paths.join("\n"));
    $("diskTarget").hidden=$("reviewDisk").hidden=!c.disk;
    text("reviewMode",$("sendAs").value);
    text("diskName",c.folder);text("reviewFolder",c.folder);
    text("diskMode",$("formats").value);text("reviewFormat",$("formats").value);
    text("reviewText",c.caption.replace("{период}",data.period));
    text("reviewTime",data.publish);text("reviewPeriod",data.period);
  }
  function change(){
    recheck=false;
    text("approve",$("paused").checked?"Сохранить паузу":"Проверить и одобрить");
    const seq=++sequence;
    clearTimeout(timer);
    $("approve").disabled=true;
    text("notice","Проверяем выпуск…");
    recipientCheck("Проверяем получателя…");
    $("diskTarget").hidden=!$("disk").checked;
    timer=setTimeout(async()=>{
      try{
        const data=await api("preview",{config:config(),revision:current.revision});
        if(seq===sequence)show(data);
      }catch(e){if(seq===sequence)failed(e);}
    },600);
  }
  async function save(action="save"){
    $("confirm").close();$("approve").disabled=true;
    try{
      await api(action,{revision:current.revision,config:config(),fingerprint:current.fingerprint,anchor:current.anchor});
      location.reload();
    }catch(e){
      failed(e);
      if(!$("paused").checked){
        recheck=true;
        text("approve","Проверить ещё раз");
        $("approve").disabled=false;
      }
    }
  }
  const tabs=[...$("tabs").children];
  tabs.forEach((b,i)=>b.onclick=()=>{
    tabs.forEach(t=>t.classList.toggle("active",b===t));
    root.querySelectorAll(".panel").forEach((panel,j)=>panel.hidden=i!==j);
  });
  $("approve").disabled=true;
  $("chooseUpload").disabled=true;
  try{
    const data=await api("read");
    savedConfig=data.config;
    for(const [k,v] of Object.entries(data.config)){
      if(indexed.includes(k))$(k).selectedIndex=v;
      else if(typeof v==="boolean")$(k).checked=v;
      else $(k).value=v;
      $(k).oninput=change;
    }
    const channel=$("channel");
    channel.replaceChildren(new Option("Указать ID вручную",""));
    if(data.channel)channel.add(new Option(data.channel,data.config.cid),0);
    channel.value=data.channel?data.config.cid:"";
    $("custom").hidden=!!channel.value;
    channel.onchange=()=>{$("custom").hidden=!!channel.value;$("cid").value=channel.value;change();};
    $("defaultFolder").onclick=()=>{$("folder").value="Служение";change();};
    $("square").onclick=()=>{wide=false;art();};
    $("wide").onclick=()=>{wide=true;art();};
    $("chooseUpload").disabled=!admin;
    $("chooseUpload").onclick=()=>$("upload").click();
    $("upload").onchange=async()=>{
      const file=$("upload").files[0];
      if(!file)return;
      text("selectedFile",file.name);
      if(file.size>64*1024**2)return text("report","Размер пакета превышает 64 МБ");
      if(!confirm("Заменить оба шаблона и приостановить выпуск?"))return;
      $("chooseUpload").disabled=true;
      try{
        const step=120*1024;
        let key;
        for(let offset=0;offset<file.size;offset+=step){
          text("report","Загрузка · "+Math.floor(100*offset/file.size)+"%");
          const part=await api("upload",file.slice(offset,offset+step),offset,file.size,key);
          key=part.key;
        }
        location.reload();
      }catch(e){text("report",e.message);}
      finally{$("chooseUpload").disabled=false;$("upload").value="";}
    };
    $("reset").onclick=()=>location.reload();
    $("approve").onclick=()=>recheck?change():$("paused").checked?save():current.failed?save("retry"):$("confirm").showModal();
    $("cancel").onclick=()=>$("confirm").close();
    $("ok").onclick=()=>save();
    show(data);
  }catch(e){host.replaceChildren();root.replaceChildren(document.createTextNode(e.message));}
};
