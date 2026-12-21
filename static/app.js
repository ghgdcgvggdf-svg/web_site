const today=document.currentScript.dataset.today;
let month=today.slice(0,7), selected="", doctor=document.querySelector("#doctor");
const cal=document.querySelector("#calendar"), time=document.querySelector("#time");
let generation=0;
async function render(){
 const g=++generation; selected=""; document.querySelector("#day").value=""; time.innerHTML='<option value="">Выберите время</option>';
 document.querySelector("#selected").textContent="Выберите дату";
 document.querySelector("#month").textContent=new Date(month+"-01T12:00:00").toLocaleDateString("ru-RU",{month:"long",year:"numeric"});
 document.querySelector("#prev").disabled=month<=today.slice(0,7);
 cal.textContent="Загружаем календарь…";
 try {
 const res=await fetch("/api/calendar?doctor="+doctor.value+"&month="+month);
 if(!res.ok) throw Error(); const days=await res.json(); if(g!==generation)return;
 cal.innerHTML="";
 ["Пн","Вт","Ср","Чт","Пт","Сб","Вс"].forEach(x=>{let s=document.createElement("small");s.textContent=x;cal.append(s)});
 let offset=(new Date(month+"-01T12:00:00").getDay()+6)%7;
 for(let i=0;i<offset;i++)cal.append(document.createElement("span"));
 Object.entries(days).forEach(([day,info])=>{
 let b=document.createElement("button");b.type="button";b.textContent=Number(day.slice(-2));
 b.disabled=info.closed || info.available===0;
 if(info.fully_booked)b.classList.add("full");
 b.onclick=async()=>{selected=day;document.querySelector("#day").value=day;document.querySelector("#selected").textContent="Выбрана дата: "+new Date(day+"T12:00:00").toLocaleDateString("ru-RU",{weekday:"long",day:"numeric",month:"long",year:"numeric"});cal.querySelectorAll("button").forEach(x=>x.classList.remove("active"));b.classList.add("active");time.innerHTML='<option value="">Выберите время</option>';
 let r=await fetch("/api/slots?doctor="+doctor.value+"&day="+day);let slots=await r.json();if(selected!==day)return;slots.forEach(t=>{let o=document.createElement("option");o.value=t;o.textContent=t;time.append(o)});};cal.append(b);
 });
 }catch(e){if(g===generation)cal.textContent="Не удалось загрузить календарь. Обновите страницу."}
}
function move(n){let d=new Date(month+"-01T12:00:00");d.setMonth(d.getMonth()+n);month=d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0");render()}
document.querySelector("#prev").onclick=()=>move(-1);document.querySelector("#next").onclick=()=>move(1);doctor.onchange=render;render();
document.querySelector("#booking form").onsubmit=e=>{if(!selected){e.preventDefault();document.querySelector("#selected").textContent="Пожалуйста, сначала выберите дату приёма."}};
