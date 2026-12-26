"use strict";

const el = id => document.getElementById(id);
let assets = {prey: [], scenes: []};
let activeJob = null;
let frameBusy = false;
let frameUrl = null;
let poll = null;
let frameSerial = 0;
let generationSerial = 0;
let resultJob = null;
let lastFinalJob = null;
let pubBusy = false;
let pubInitialized = false;
let pubTextStamp = null;
let pubCoverStamp = null;
let pubPreviewUrl = null;
let activeTab = "video";
let coverManual = false;
let coverSelected = [];
let coverVideoKey = "";
let pubDirty = new Set();
let coverTextDirty = new Set();
const PUB_FIELDS = ["title","description","tags"];
const PUB_DRAFT_KEY = "cat_tv_publication_draft_v1";

const controls = ["compute-backend","scene","contrast","activity","size","speed","density","seed","duration","unit","resolution","fps","sound","volume","prey-mode","species-interval","intro","outro","random-seed","reset"];
const preyInputs = () => [...document.querySelectorAll("#prey-list input[type=checkbox]")];
const chosenPrey = () => preyInputs().filter(input=>input.checked);
const chosenLabels = () => chosenPrey().map(input=>input.dataset.label);
const countInputs = () => [...document.querySelectorAll("#count-picker input[type=radio]")];
const countValue = () => Number(countInputs().find(input=>input.checked)?.value || 2);
function number(id) { return Number(el(id).value); }
function readSettings() {
  const [width,height] = el("resolution").value.split("x").map(Number);
  const duration = number("duration") * number("unit");
  const size = number("size") / 100, speed = number("speed"), density = number("density"), seed = number("seed");
  const preyIds = chosenPrey().map(input=>input.value);
  const preyMode=el("prey-mode").value;
  const interval=number("species-interval")*60;
  const intro=number("intro"), outro=number("outro");
  if (!preyIds.length || !el("scene").value) throw new Error("Выберите хотя бы один вид добычи и окружение.");
  if (!(duration >= 0.1 && duration <= 14400)) throw new Error("Допустимая длительность: от 0,1 секунды до 4 часов.");
  if (!Number.isSafeInteger(seed) || seed < 0) throw new Error("Seed должен быть целым положительным числом или нулём.");
  if (![size,speed,density].every(Number.isFinite)) throw new Error("Некорректные параметры движения.");
  if(!["mixed","sequential"].includes(preyMode)) throw new Error("Выберите режим видов.");
  if(preyMode==="sequential" && (!el("species-interval").value || !Number.isInteger(interval) || interval<60 || interval>900)) throw new Error("Интервал смены должен быть от 1 до 15 минут.");
  if(!el("intro").value || !el("outro").value || ![intro,outro].every(n=>Number.isFinite(n) && n>=0 && n<=30)) throw new Error("Каждая пауза — от 0 до 30 секунд.");
  return {width,height,fps:number("fps"),duration_seconds:duration,seed,
          prey_ids:preyIds,prey_id:preyIds[0],prey_count:countValue(),scene_id:el("scene").value,
          size_fraction:size,speed,density,activity:el("activity").value,contrast:el("contrast").value,
          sound_enabled:el("sound").checked,sound_volume:number("volume")/100,
          prey_mode:preyMode,species_interval_seconds:Number.isInteger(interval) && interval>=60 && interval<=900?interval:180,
          intro_seconds:intro,outro_seconds:outro,compute_backend:el("compute-backend").value};
}
function setStatus(text) { el("state").textContent = text; }
function showError(text) { el("error").textContent = text; el("error").hidden = !text; }
function selectedLabel(id) { return el(id).selectedOptions[0]?.textContent || ""; }
function targetCount(n) { return "до "+n+" "+(n===1?"цели":"целей"); }
function valueLabel(v) { return Number(v).toLocaleString("ru-RU", {maximumFractionDigits:2})+"×"; }
function updateLabels() {
  el("size-val").textContent = el("size").value+"%";
  el("speed-val").textContent = valueLabel(number("speed"));
  el("density-val").textContent = valueLabel(number("density"));
  el("prey-selected").textContent = chosenPrey().length+" выбрано";
  el("volume-val").textContent = el("volume").value+"%";
  el("sound-volume-row").hidden = !el("sound").checked;
  const sequential=el("prey-mode").value==="sequential";
  el("interval-row").hidden=!sequential;
  el("preview").textContent=sequential?"Превью · 20 с первого вида":"Превью · 20 секунд";
  el("preview").title=sequential?"За 20 секунд вид не сменится: интервал начинается от 1 минуты.":"Короткий тест с теми же настройками.";
  el("species-interval").disabled=!sequential || !!activeJob || frameBusy;
  el("format-note").textContent = "MP4 · H.264 · 16:9 · "+(el("sound").checked?"AAC":"Без звука");
  el("compute-help").textContent=({"auto":"Авто использует доступное ускорение. Кадры и кодирование могут выполняться разными устройствами.","gpu":"Требуется GPU для сборки кадров и NVIDIA NVENC для экспорта. Ошибка, если они недоступны.","cpu":"Сборка кадров и кодирование выполняются процессором."})[el("compute-backend").value];
  if (!resultJob && !frameBusy) {
    const [w,h] = el("resolution").value.split("x");
    el("resolution-caption").textContent = w+" × "+h+" · "+el("fps").value+" FPS";
  }
}
function updateControls() {
  const unavailable = !chosenPrey().length || !el("scene").value;
  const busy = !!activeJob || frameBusy || pubBusy;
  controls.forEach(id => el(id).disabled = busy);
  el("species-interval").disabled=busy || el("prey-mode").value!=="sequential";
  [...preyInputs(),...countInputs()].forEach(input=>input.disabled=busy);
  ["preview","render","frame"].forEach(id => el(id).disabled = busy || unavailable);
  el("cancel").hidden = !activeJob;
  updatePublicationUI();
  if(activeTab==="publication"&&!pubInitialized&&!busy&&chosenPrey().length&&el("scene").value)
    setTimeout(()=>{if(activeTab==="publication"&&!pubInitialized&&!pubBusy&&!activeJob&&!frameBusy)refreshPublication();},0);
}
async function request(path, data = undefined) {
  const options = data === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)};
  const response = await fetch(path, options);
  if (!response.ok) {
    let error;
    try { error = (await response.json()).error; } catch (_) {}
    throw new Error(error || `Ошибка запроса (${response.status})`);
  }
  return response;
}
function putOptions(id, data, empty) {
  const select = el(id);
  select.replaceChildren();
  if (!data.length) {
    const option = new Option(empty,"");
    select.append(option);
    return;
  }
  for (const item of data) select.append(new Option(item.label || item.id, item.id));
}
function putPrey(data) {
  const list=el("prey-list");
  list.replaceChildren();
  if(!data.length) {
    const empty=document.createElement("span");
    empty.className="muted"; empty.textContent="Нет доступной добычи"; list.append(empty); return;
  }
  data.forEach((item,index)=>{
    const label=document.createElement("label");
    label.className="prey-choice";
    const input=document.createElement("input");
    input.type="checkbox"; input.value=item.id; input.checked=false;
    input.dataset.label=item.label || item.id;
    const name=document.createElement("span"); name.textContent=input.dataset.label; name.title=input.dataset.label;
    label.append(input,name); list.append(label);
    input.addEventListener("change",()=>{changed();updateControls();});
  });
  randomPrey();
}
function randomPrey() {
  const inputs=preyInputs();
  const order=[...inputs];
  for(let i=order.length-1;i>0;i--){
    const n=new Uint32Array(1); crypto.getRandomValues(n);
    const j=n[0]%(i+1);
    [order[i],order[j]]=[order[j],order[i]];
  }
  const selected=new Set(order.slice(0,Math.min(2,order.length)));
  inputs.forEach(input=>input.checked=selected.has(input));
}
function forgetFrame() {
  if (frameUrl) URL.revokeObjectURL(frameUrl);
  frameUrl = null;
  el("frame-image").removeAttribute("src");
  el("download-frame").removeAttribute("href");
  el("download-frame").hidden = true;
}
function showFrame(blob, s, timestamp) {
  const video = el("video");
  video.pause();
  video.removeAttribute("src");
  video.load();
  video.hidden = true;
  forgetFrame();
  frameUrl = URL.createObjectURL(blob);
  el("frame-image").src = frameUrl;
  el("frame-image").hidden = false;
  el("empty").hidden = true;
  el("download-frame").href = frameUrl;
  el("download-frame").hidden = false;
  el("caption").textContent = selectedLabel("scene")+" · "+chosenLabels().join(", ")+" · "+targetCount(s.prey_count)+" · "+(s.prey_mode==="sequential"?"По очереди":"Микс")+" · "+timestamp.toLocaleString("ru-RU")+" с";
  el("resolution-caption").textContent = `${s.width} × ${s.height} · ${s.fps} FPS`;
  setStatus("Кадр готов");
}
async function generateFrame() {
  if (activeJob || frameBusy || pubBusy) return;
  let s;
  try { s = readSettings(); } catch (e) { showError(e.message); return; }
  const t0 = number("frame-time");
  if (!Number.isFinite(t0) || t0 < 0) { showError("Некорректное время кадра."); return; }
  const t = Math.min(t0, Math.max(0, s.duration_seconds - 1/s.fps));
  el("frame-time").value = Number(t.toFixed(3));
  frameBusy = true; updateControls(); showError(""); setStatus("Создаём кадр");
  const serial = ++frameSerial;
  try {
    const blob = await (await request("/api/frame",{settings:s,seconds:t})).blob();
    if (serial === frameSerial) showFrame(blob,s,t);
  } catch (e) {
    showError(e.message); setStatus("Ошибка");
  } finally {
    if (serial === frameSerial) { frameBusy = false; updateControls(); }
  }
}
function formatTime(s) {
  if (!Number.isFinite(s)) return "";
  s = Math.max(0,Math.round(s));
  return s < 60 ? s+" с" : Math.floor(s/60)+" мин "+(s%60)+" с";
}
function formatBytes(bytes) {
  if (!Number.isFinite(bytes)) return "";
  return bytes >= 1e9 ? (bytes/1e9).toFixed(2)+" ГБ" : (bytes/1e6).toFixed(1)+" МБ";
}
function showCompute(job,prefix) {
  const renderer=job.render_backend, encoder=job.encoder_backend;
  const renderName=renderer==="gpu"?"GPU":renderer==="cpu"?"CPU":renderer;
  const encoderName=encoder==="h264_nvenc"?"NVIDIA NVENC":encoder==="libx264"?"CPU (libx264)":encoder;
  const fps=Number(job.render_fps);
  const parts=[renderer?"Кадры: "+renderName:"",encoder?"Кодирование: "+encoderName:"",
    Number.isFinite(fps)&&fps>0?"Скорость: "+fps.toLocaleString("ru-RU",{maximumFractionDigits:1})+" кадр/с":""
  ].filter(Boolean);
  const summary=el(prefix+"-compute"),notes=el(prefix+"-compute-notes");
  summary.textContent=parts.join(" · "); summary.hidden=!parts.length;
  const tips=Array.isArray(job.backend_notes)?job.backend_notes.filter(x=>typeof x==="string" && x.trim() && x!=="CPU composition and libx264 selected explicitly.").map(x=>x.replace(/^NVENC unavailable: /,"NVENC недоступен: ").replace(/^GPU composition unavailable: /,"Сборка на GPU недоступна: ").replace(/^GPU composition verified: /,"Видеокарта: ")):[];
  notes.textContent=tips.join(" · "); notes.hidden=!tips.length;
}
function showJob(job) {
  el("job").hidden = false;
  el("job-title").textContent = job.kind === "preview" ? "Тестовый ролик" : "Полный ролик";
  el("job-percent").textContent = Math.floor(job.percent || 0)+"%";
  el("job-progress").value = Math.min(100,job.percent || 0);
  el("job-message").textContent = job.message || "";
  showCompute(job,"job");
  const elapsed = formatTime(job.elapsed_seconds), eta = formatTime(job.eta_seconds);
  el("job-eta").textContent = (elapsed ? "Прошло "+elapsed : "") + (eta ? " · Осталось ≈ "+eta : "");
  if(job.status === "running") {
    setStatus("Генерация");
    el("cancel").disabled = false;
  } else if(job.status === "complete") {
    setStatus("Видео готово");
    showResult(job);
  } else if(job.status === "cancelled") {
    setStatus("Отменено");
  } else if(job.status === "error") {
    setStatus("Ошибка"); showError(job.error || "Возникла ошибка при рендере.");
  }
}
function showResult(job) {
  if (!job.video || resultJob?.id === job.id) return;
  resultJob = job;
  el("deliverables").hidden = false;
  el("empty").hidden = true;
  el("frame-image").hidden = true;
  forgetFrame();
  const video = el("video");
  video.hidden = false;
  video.src = job.video;
  video.load();
  el("caption").textContent = job.kind === "preview" ? (job.prey_mode==="sequential"?"Тестовый ролик · первый вид":"Тестовый ролик · 20 секунд") : "Полный ролик";
  el("resolution-caption").textContent = job.resolution+" · "+job.fps+" FPS";
  el("result-title").textContent = job.kind === "preview" ? "Превью готово" : "Видео готово";
  const intro=Number(job.effective_intro_seconds ?? job.intro_seconds ?? 0);
  const outro=Number(job.effective_outro_seconds ?? job.outro_seconds ?? 0);
  const pauses=(intro||outro)?"Паузы "+intro.toLocaleString("ru-RU",{maximumFractionDigits:1})+"/"+outro.toLocaleString("ru-RU",{maximumFractionDigits:1})+" с":"";
  const mode=job.prey_mode==="sequential"?"По очереди · "+Number(job.species_interval_seconds/60).toLocaleString("ru-RU")+" мин.":"Микс";
  el("result-meta").textContent = [formatTime(job.duration_seconds), job.resolution,
    job.prey_count ? targetCount(job.prey_count) : "",mode,pauses,
    job.sound_enabled?"Со звуком":"Без звука",formatBytes(job.bytes)].filter(Boolean).join(" · ");
  showCompute(job,"result");
  el("download-video").href = job.video;
  el("download-video").download = job.kind === "preview" ? "cat-tv-preview.mp4" : "cat-tv-video.mp4";
  el("download-manifest").href = job.manifest;
  el("thumb-wrap").hidden = !job.thumbnail;
  el("download-thumb").hidden = !job.thumbnail;
  if(job.thumbnail) { el("thumbnail").src=job.thumbnail; el("download-thumb").href=job.thumbnail; }
  if(job.kind==="final") lastFinalJob=job;
  showPublicationPack(job);
}
function watchJob(job) {
  showJob(job);
  if (job.status !== "running") {
    activeJob = null; updateControls(); return;
  }
  activeJob = job.id;
  updateControls();
  const token = generationSerial;
  clearTimeout(poll);
  poll = setTimeout(async () => {
    try {
      const next = await (await request("/api/job/"+job.id)).json();
      if (token === generationSerial) watchJob(next);
    } catch (e) {
      if (token !== generationSerial) return;
      showError("Не удалось получить прогресс: "+e.message);
      // Retain the active ID; retry instead of enabling a duplicate render.
      poll = setTimeout(() => watchJob(job), 1500);
    }
  }, 700);
}

async function generate(kind) {
  if(activeJob || frameBusy || pubBusy) return;
  let s,publication;
  try { s=readSettings(); if(kind==="final") publication=publicationOptions(true); } catch (e) { showError(e.message); return; }
  showError("");
  ++generationSerial;
  activeJob = "starting";
  updateControls(); setStatus("Подготовка");
  try {
    const job=await (await request("/api/render",{settings:s,kind,publication})).json();
    watchJob(job);
  } catch(e) {
    activeJob=null; updateControls(); setStatus("Ошибка"); showError(e.message);
  }
}
async function cancelJob() {
  if (!activeJob || activeJob === "starting") return;
  try {
    el("cancel").disabled = true;
    const job=await (await request("/api/cancel/"+activeJob,{})).json();
    showJob(job);
    el("cancel").disabled = true;
  } catch(e) { el("cancel").disabled=false; showError(e.message); }
}
function changed() {
  updateLabels();
  syncCoverPrey();
  updatePublicationUI();
  if(!activeJob && !frameBusy && (!el("frame-image").hidden || !el("video").hidden)) setStatus("Настройки изменены");
}
function reset() {
  if(activeJob || frameBusy || pubBusy) return;
  const d={"compute-backend":"auto",contrast:"natural",activity:"balanced",size:"16",speed:"1",density:"1",duration:"20",unit:"60",resolution:"1280x720",fps:"60","frame-time":"9",volume:"30","prey-mode":"mixed","species-interval":"3",intro:"1",outro:"7"};
  for(const [id,value] of Object.entries(d)) el(id).value=value;
  randomPrey(); newSeed(false);
  countInputs().forEach(input=>input.checked=input.value==="2");
  el("sound").checked=true;
  if(assets.scenes.length) {el("scene").selectedIndex=0;if(assets.scenes.some(a=>a.id==="wooden_planks"))el("scene").value="wooden_planks";}
  changed();updateSceneThumb();updateControls();
}
function updateSceneThumb() {
  const thumb=el("scene-thumb"), id=el("scene").value;
  el("scene").title=selectedLabel("scene");
  thumb.hidden=true;
  if(!id || !/^[A-Za-z0-9_-]{1,100}$/.test(id)){thumb.removeAttribute("src");return;}
  const src="/scene-thumb/"+encodeURIComponent(id)+".jpg";
  if(thumb.getAttribute("src")===src && thumb.complete && thumb.naturalWidth>0){thumb.hidden=false;return;}
  thumb.setAttribute("src",src);
}
el("scene-thumb").addEventListener("load",()=>{el("scene-thumb").hidden=false;});
el("scene-thumb").addEventListener("error",()=>{el("scene-thumb").hidden=true;});
el("scene").addEventListener("change",()=>{updateSceneThumb(); updateControls();});
function newSeed(notify=true) {
  const nums=new Uint32Array(2); crypto.getRandomValues(nums);
  el("seed").value=Number(nums[0]&0x1FFFFF)*4294967296+nums[1];
  if(notify)changed();
}
el("settings-form").addEventListener("submit",e=>{e.preventDefault(); generate("final");});
el("preview").addEventListener("click",()=>generate("preview"));
el("frame").addEventListener("click",generateFrame);
el("cancel").addEventListener("click",cancelJob);
el("reset").addEventListener("click",reset);
el("random-seed").addEventListener("click",newSeed);
for (const id of ["compute-backend","scene","contrast","activity","size","speed","density","seed","duration","unit","resolution","fps","sound","volume","prey-mode","species-interval","intro","outro"]) el(id).addEventListener("input",changed);
countInputs().forEach(input=>input.addEventListener("change",changed));
el("sound").addEventListener("change",()=>{if(el("sound").checked)el("sound-volume-row").scrollIntoView({block:"nearest"});});
el("video").addEventListener("error",()=>showError("Браузер не смог воспроизвести MP4. Попробуйте скачать файл и открыть его в VLC."));
async function init() {
  updateControls(); updateLabels();
  try {
    assets=await (await request("/api/assets")).json();
    assets.prey=Array.isArray(assets.prey)?assets.prey:[];
    assets.scenes=Array.isArray(assets.scenes)?assets.scenes:[];
    putPrey(assets.prey);
    syncCoverPrey(true);
    newSeed(false);
    putOptions("scene",assets.scenes,"Нет доступного окружения");
    if(assets.scenes.some(a=>a.id==="wooden_planks")) el("scene").value="wooden_planks";
    updateSceneThumb(); updateControls(); updateLabels();
    const current=(await (await request("/api/current")).json()).job;
    if (current && (current.status==="running" || current.status === "complete")) {watchJob(current);return;}
    if(!assets.prey.length || !assets.scenes.length) {
      setStatus("Нет ассетов");
      el("empty-text").textContent="Для генерации добавьте проверенные ассеты добычи и фона.";
      showError("В папке assets не найдено готовых сценариев. Генератор не подменяет недостающие материалы заглушками.");
      return;
    }
    setStatus("Готово"); el("empty-text").textContent="Выберите сцену и создайте кадр.";
    await generateFrame();
  } catch(e) {setStatus("Ошибка");el("empty-text").textContent="Не удалось загрузить студию.";showError(e.message);}
}
function publicationOptions(includeOverrides=false) {
  const episode=Number(el("episode").value);
  if(!Number.isSafeInteger(episode)||episode<1||episode>999999) throw new Error("Укажите номер выпуска от 1 до 999999.");
  const selected=[...document.querySelectorAll("#cover-prey-list input:checked")].map(x=>x.value);
  const allowed=chosenPrey().map(x=>x.value);
  const cover=selected.filter(id=>allowed.includes(id));
  const preset=el("cover-palette").value;
  const opts={
    episode_number:episode,
    language:el("publication-language").value,
    cover_prey_ids:cover.length?cover:allowed,
    accent_preset:preset==="custom"?"cyan":preset
  };
  if(coverTextDirty.has("title"))opts.thumbnail_title=el("cover-title").value;
  if(coverTextDirty.has("subtitle"))opts.thumbnail_subtitle=el("cover-subtitle").value;
  if(preset==="custom")opts.accent_color=el("cover-accent").value;
  if(includeOverrides)for(const field of PUB_FIELDS)if(pubDirty.has(field))opts[field]=el("publication-"+field).value;
  return opts;
}
const VIDEO_KEYS=["compute_backend","width","height","fps","duration_seconds","seed","prey_ids","prey_count","scene_id","size_fraction","speed","density","activity","contrast","sound_enabled","sound_volume","prey_mode","species_interval_seconds","intro_seconds","outro_seconds"];
function videoStamp(settings) {
  return JSON.stringify(VIDEO_KEYS.map(key=>settings[key]));
}
function pubStamp(settings,options) {
  return JSON.stringify([videoStamp(settings),options]);
}
function currentPublications() {
  try {
    const settings=readSettings(),options=publicationOptions(false);
    return {settings,options,coverStamp:pubStamp(settings,options),textStamp:JSON.stringify([videoStamp(settings),options.episode_number,options.language])};
  } catch(_) {return null;}
}
function syncCoverPrey(force=false) {
  const selected=chosenPrey();
  const available=selected.map(x=>x.value);
  const nextKey=JSON.stringify(available);
  if(!force && nextKey===coverVideoKey)return;
  coverVideoKey=nextKey;
  if(!coverManual)coverSelected=available;
  else {
    coverSelected=coverSelected.filter(id=>available.includes(id));
    if(!coverSelected.length){coverManual=false;coverSelected=available;}
  }
  const list=el("cover-prey-list");
  list.replaceChildren();
  if(!selected.length){
    const empty=document.createElement("span");empty.className="muted";empty.textContent="Сначала выберите добычу для видео.";list.append(empty);return;
  }
  selected.forEach(source=>{
    const label=document.createElement("label");label.className="prey-choice";
    const input=document.createElement("input");input.type="checkbox";input.value=source.value;input.checked=coverSelected.includes(source.value);
    const name=document.createElement("span");name.textContent=source.dataset.label||source.value;
    label.append(input,name);list.append(label);
    input.addEventListener("change",()=>{
      coverManual=true;
      coverSelected=[...list.querySelectorAll("input:checked")].map(e=>e.value);
      if(!coverSelected.length){coverManual=false;coverSelected=available;[...list.querySelectorAll("input")].forEach(x=>x.checked=true);}
      publicationChanged();
    });
  });
}
function markPublicationError(text) {
  const box=el("pub-error");box.textContent=text;box.hidden=!text;
}
function persistPublicationDraft() {
  try {
    const values={};
    for(const id of ["episode","publication-language","cover-palette","cover-accent"])values[id]=el(id).value;
    for(const field of coverTextDirty)values["cover-"+field]=el("cover-"+field).value;
    for(const field of PUB_FIELDS)if(pubDirty.has(field))values["publication-"+field]=el("publication-"+field).value;
    localStorage.setItem(PUB_DRAFT_KEY,JSON.stringify({values,dirty:[...pubDirty],coverTextDirty:[...coverTextDirty],coverManual,coverSelected}));
  } catch(_) {}
}
function restorePublicationDraft() {
  try{
    const draft=JSON.parse(localStorage.getItem(PUB_DRAFT_KEY)||"null");
    if(!draft || typeof draft.values!=="object")return;
    const allowed=["cover-title","cover-subtitle","episode","publication-language","cover-palette","cover-accent","publication-title","publication-description","publication-tags"];
    for(const id of allowed)if(typeof draft.values[id]==="string")el(id).value=draft.values[id].slice(0,id==="publication-description"?5000:500);
    if(!["cyan","blue","lime","custom"].includes(el("cover-palette").value))el("cover-palette").value="cyan";
    if(!["en","uk","ru"].includes(el("publication-language").value))el("publication-language").value="en";
    if(!Number.isSafeInteger(Number(el("episode").value))||Number(el("episode").value)<1||Number(el("episode").value)>999999)el("episode").value="1";
    pubDirty=new Set(Array.isArray(draft.dirty)?draft.dirty.filter(x=>PUB_FIELDS.includes(x)):[]);
    coverTextDirty=new Set(Array.isArray(draft.coverTextDirty)?draft.coverTextDirty.filter(x=>["title","subtitle"].includes(x)):[]);
    coverManual=!!draft.coverManual;
    coverSelected=Array.isArray(draft.coverSelected)?draft.coverSelected.filter(x=>typeof x==="string"):[];
  }catch(_){}
}
function publicationChanged() {
  persistPublicationDraft();
  updatePublicationUI();
}
function publicationCopyText(field) {
  const x=el("publication-"+field);
  return x?.value || "";
}
function applyCoverSuggestions(meta) {
  if(!meta || typeof meta!=="object")return;
  if(!coverTextDirty.has("title") && typeof meta.thumbnail_title==="string")el("cover-title").value=meta.thumbnail_title;
  if(!coverTextDirty.has("subtitle") && typeof meta.thumbnail_subtitle==="string")el("cover-subtitle").value=meta.thumbnail_subtitle;
}
function applySuggestions(meta) {
  if(!meta || typeof meta!=="object")throw new Error("Не удалось получить предложения.");
  applyCoverSuggestions(meta);
  for(const field of PUB_FIELDS) {
    if(pubDirty.has(field))continue;
    let value=meta[field];
    if(field==="tags")value=meta.tags_csv || (Array.isArray(value)?value.join(", "):value);
    if(typeof value==="string")el("publication-"+field).value=value.slice(0,field==="title"?100:field==="description"?5000:500);
  }
}
function updatePublicationUI() {
  if(!el("pub-notice"))return;
  const c=currentPublications();
  const textCurrent=!!c&&pubTextStamp===c.textStamp;
  const coverCurrent=!!c&&pubCoverStamp===c.coverStamp&&!!pubPreviewUrl;
  const busy=pubBusy||!!activeJob||frameBusy;
  const preset=el("cover-palette").value;
  el("cover-accent").hidden=preset!=="custom";
  el("cover-swatch").hidden=preset==="custom";
  el("cover-swatch").className="accent-swatch "+(preset==="custom"?"cyan":preset);
  el("cover-status").textContent=coverCurrent?"Актуальна":pubPreviewUrl?"Требует обновления":"Не создана";
  el("download-cover").hidden=!coverCurrent;
  el("pub-notice").classList.toggle("stale",pubInitialized&&(!textCurrent||!coverCurrent));
  el("pub-notice").textContent=busy&&pubBusy?"Готовим публикацию…":!c?"Выберите настройки видео и номер выпуска.":pubInitialized&&(!textCurrent||!coverCurrent)?"Настройки изменились. Обновите предложения и обложку. Ручные правки сохранены.":pubInitialized?"Обложка и предложения соответствуют настройкам видео.":"Текст и обложка формируются из текущих настроек видео.";
  ["cover-title","cover-subtitle","episode","publication-language","cover-palette","cover-accent","cover-prey-all","reset-cover-text","publication-title","publication-description","publication-tags","refresh-cover","refresh-publication","reset-publication-text"].forEach(id=>el(id).disabled=busy);
  [...document.querySelectorAll("#cover-prey-list input")].forEach(x=>x.disabled=busy);
  for(const id of ["refresh-cover","refresh-publication","reset-publication-text"])el(id).disabled=busy||!c;
  for(const field of PUB_FIELDS){
    const value=publicationCopyText(field);
    const max=field==="title"?100:field==="description"?5000:500;
    el("publication-"+field+"-count").textContent=value.length+"/"+max+(pubDirty.has(field)?" · вручную":"");
  }
  [...document.querySelectorAll(".copy-button")].forEach(button=>{
    const field=button.dataset.copy.replace("publication-","");
    button.disabled=busy||!textCurrent||!publicationCopyText(field).trim();
  });
  const matching=!!lastFinalJob?.settings&&!!c&&videoStamp(lastFinalJob.settings)===videoStamp(c.settings);
  el("save-publication").hidden=!lastFinalJob;
  el("save-publication").disabled=busy||!matching;
  el("pack-status").textContent=lastFinalJob?.publication?"Готово":lastFinalJob?"Нужно сформировать":"Создаётся вместе с полным видео";
  el("pack-hint").textContent=lastFinalJob?(matching?"Можно обновить пакет без повторного рендера видео.":"Показаны файлы последнего готового ролика. Для сохранения правок верните его настройки или создайте новый."):"MP4, обложка JPG, название, описание, теги и JSON сохраняются в одной папке.";
}
function showPublicationPack(job) {
  const current=job.kind==="final"?job:lastFinalJob;
  const has=!!current?.publication;
  el("video-publication-links").hidden=!(job.kind==="final"&&has);
  el("result-publication-error").hidden=!job.publication_error;
  el("result-publication-error").textContent=job.publication_error?"Видео готово, но пакет не сформирован: "+job.publication_error:"";
  el("pack-files").hidden=!has;
  if(has) {
    const info=current.publication;
    const version="?v="+Date.now();
    for(const field of ["thumbnail","title","description","tags","json"])el("pack-"+field).href=info[field]+version;
    el("result-publication-json").href=info.json+version;
    if(job.kind==="final"&&job.thumbnail){el("thumbnail").src=job.thumbnail+version;el("download-thumb").href=job.thumbnail+version;}
  }
  updatePublicationUI();
}
async function refreshPublication({text=true,cover=true}={}) {
  if(pubBusy||activeJob||frameBusy)return;
  let c;
  try{c=currentPublications();if(!c)throw new Error("Укажите настройки видео и номер выпуска.");}catch(e){markPublicationError(e.message);return;}
  pubBusy=true;pubInitialized=true;markPublicationError("");updateControls();
  try{
    if(text||cover) {
      const meta=await(await request("/api/publication/refresh",{settings:c.settings,options:c.options})).json();
      const now=currentPublications();
      if(text&&now?.textStamp===c.textStamp){applySuggestions(meta);pubTextStamp=c.textStamp;}
      else if(cover&&now?.coverStamp===c.coverStamp)applyCoverSuggestions(meta);
    }
    if(cover){
      const blob=await(await request("/api/publication/thumbnail",{settings:c.settings,options:c.options})).blob();
      if(currentPublications()?.coverStamp===c.coverStamp){
        if(pubPreviewUrl)URL.revokeObjectURL(pubPreviewUrl);
        pubPreviewUrl=URL.createObjectURL(blob);
        el("cover-image").src=pubPreviewUrl;el("cover-image").hidden=false;el("cover-empty").hidden=true;
        el("download-cover").href=pubPreviewUrl;pubCoverStamp=c.coverStamp;
      }
    }
  }catch(e){markPublicationError(e.message);}
  finally{pubBusy=false;persistPublicationDraft();updateControls();}
}
async function exportPublication() {
  if(pubBusy||activeJob||frameBusy||!lastFinalJob)return;
  let settings,options;
  try {settings=readSettings();options=publicationOptions(true);}catch(e){markPublicationError(e.message);return;}
  if(videoStamp(lastFinalJob.settings)!==videoStamp(settings)){markPublicationError("Настройки видео изменились.");return;}
  pubBusy=true;markPublicationError("");updateControls();
  try {
    const job=await(await request("/api/publication/export/"+lastFinalJob.id,{settings,options})).json();
    lastFinalJob=job;
    if(resultJob?.id===job.id)resultJob=job;
    showPublicationPack(resultJob||job);
    const c=currentPublications();
    if(c && job.publication?.metadata){applySuggestions(job.publication.metadata);pubTextStamp=c.textStamp;}
    // The saved JPG is identical to a new cover preview for these settings.
    if(c&&job.publication?.thumbnail){
      if(pubPreviewUrl)URL.revokeObjectURL(pubPreviewUrl);
      pubPreviewUrl=URL.createObjectURL(await(await request(job.publication.thumbnail+"?v="+Date.now())).blob());
      el("cover-image").src=pubPreviewUrl;el("cover-image").hidden=false;el("cover-empty").hidden=true;
      el("download-cover").href=pubPreviewUrl;pubCoverStamp=c.coverStamp;
    }
  }catch(e){markPublicationError(e.message);}
  finally{pubBusy=false;updateControls();}
}
async function copyPublication(field,button){
  if(pubBusy||activeJob||frameBusy)return;
  const c=currentPublications();
  if(!c||pubTextStamp!==c.textStamp){markPublicationError("Сначала обновите предложения.");return;}
  pubBusy=true;markPublicationError("");updateControls();
  try {
    const meta=await(await request("/api/publication/refresh",{settings:c.settings,options:publicationOptions(true)})).json();
    const name=field.replace("publication-","");
    const value=name==="tags"?(meta.tags_csv||meta.tags.join(", ")):meta[name];
    if(typeof value!=="string")throw new Error("Нет текста для копирования.");
    if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(value);
    else {
      const input=document.createElement("textarea");
      input.value=value;input.className="clipboard-fallback";document.body.append(input);
      input.focus();input.select();const ok=document.execCommand("copy");input.remove();
      if(!ok)throw new Error("Не удалось скопировать.");
    }
    const previous=button.textContent;button.textContent="Скопировано";setTimeout(()=>button.textContent=previous,1100);
  }catch(e){markPublicationError(e.message||"Не удалось скопировать текст.");}
  finally{pubBusy=false;updateControls();}
}
function showStudioTab(tab) {
  activeTab=tab;
  for(const id of ["video","publication"]){
    const on=tab===id;
    el(id+"-workspace").hidden=!on;
    el("tab-"+id).classList.toggle("active",on);
    el("tab-"+id).setAttribute("aria-pressed",String(on));
  }
  if(tab==="publication"){
    syncCoverPrey();updatePublicationUI();
    if(!pubInitialized&&!pubBusy&&!activeJob&&!frameBusy)refreshPublication();
  }
}
restorePublicationDraft();
el("tab-video").addEventListener("click",()=>showStudioTab("video"));
el("tab-publication").addEventListener("click",()=>showStudioTab("publication"));
el("open-publication").addEventListener("click",()=>showStudioTab("publication"));
el("cover-prey-all").addEventListener("click",()=>{coverManual=false;syncCoverPrey(true);publicationChanged();});
for(const id of ["episode","publication-language","cover-palette","cover-accent"])el(id).addEventListener("input",publicationChanged);
for(const field of ["title","subtitle"])el("cover-"+field).addEventListener("input",()=>{coverTextDirty.add(field);publicationChanged();});
el("reset-cover-text").addEventListener("click",()=>{coverTextDirty.clear();el("cover-title").value="";el("cover-subtitle").value="";persistPublicationDraft();refreshPublication({text:false,cover:true});});
for(const field of PUB_FIELDS)el("publication-"+field).addEventListener("input",()=>{pubDirty.add(field);publicationChanged();});
el("refresh-publication").addEventListener("click",()=>refreshPublication({text:true,cover:false}));
el("refresh-cover").addEventListener("click",()=>refreshPublication({text:false,cover:true}));
el("reset-publication-text").addEventListener("click",()=>{pubDirty.clear();persistPublicationDraft();refreshPublication({text:true,cover:false});});
el("save-publication").addEventListener("click",exportPublication);
[...document.querySelectorAll(".copy-button")].forEach(button=>button.addEventListener("click",()=>copyPublication(button.dataset.copy,button)));
init();
