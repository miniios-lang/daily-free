// Cloudflare Worker: Web Push subscriptions (KV: SUBS) + dynamic RSS
// Secrets: VAPID_PRIVATE_KEY, PUSH_TOKEN. Vars: VAPID_PUBLIC_KEY, VAPID_SUBJECT
// Routes: POST /subscribe, POST /notify (Bearer PUSH_TOKEN), GET /feed.xml, GET /vapid
// Cron: every 30 min compare data.json addedAt vs KV state:lastSeen, push new items.
// Redeploy note: set Cron Trigger */30 * * * * in Cloudflare Worker settings.
const esc=s=>String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
async function feed(){
 const d=await (await fetch('https://miniios.loc.cc/data.json')).json();
 let items='';
 for(const day of d.days.slice(0,3))for(const a of day.apps.slice(0,100)){
  const link=esc(a.claimUrl||'https://miniios.loc.cc/');
  items+=`<item><title>${esc('['+(a.type||'')+'] '+(a.name||''))}</title><link>${link}</link><description>${esc(a.descriptionCN||a.description||a.deal||'')}</description><pubDate>${day.date}</pubDate><guid>${link}#${day.date}</guid></item>`;
 }
 return new Response(`<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>每日限免</title><link>https://miniios.loc.cc/</link><description>每日限免</description><language>zh-CN</language>${items}</channel></rss>`,{headers:{'Content-Type':'application/rss+xml; charset=utf-8','Access-Control-Allow-Origin':'*'}});
}
const CORS={'Access-Control-Allow-Origin':'*','Access-Control-Allow-Methods':'GET,POST,OPTIONS','Access-Control-Allow-Headers':'Content-Type,Authorization'};
async function broadcast(env,payload){
 const list=await env.SUBS.list();let sent=0,dead=0;
 for(const k of list.keys){
  if(k.name.startsWith('state:'))continue;
  const raw=await env.SUBS.get(k.name);if(!raw)continue;
  let sub;try{sub=JSON.parse(raw)}catch(e){continue}
  if(!sub.endpoint)continue;
  const r=await sendPush(sub,payload,env);
  if(r.ok)sent++;else if(r.status===404||r.status===410){await env.SUBS.delete(k.name);dead++;}
 }
 return{sent,dead};
}
async function checkNew(env){
 const d=await (await fetch('https://miniios.loc.cc/data.json')).json();
 const items=[];
 for(const day of (d.days||[]).slice(0,2))for(const a of day.apps||[])if(a.addedAt)items.push(a);
 if(!items.length)return;
 const max=items.map(a=>a.addedAt).sort().pop();
 const last=await env.SUBS.get('state:lastSeen');
 await env.SUBS.put('state:lastSeen',max);
 if(!last)return; // first run: record only, no blast
 const fresh=items.filter(a=>a.addedAt>last).sort((x,y)=>x.addedAt<y.addedAt?-1:1);
 if(!fresh.length)return;
 const names=fresh.slice(0,3).map(a=>a.name).join('、');
 const payload=JSON.stringify({title:'每日限免 · 新增 '+fresh.length+' 条',body:names+(fresh.length>3?' 等':''),url:'https://miniios.loc.cc/'});
 await broadcast(env,payload);
}
export default{
 async scheduled(event,env,ctx){ctx.waitUntil(checkNew(env));},
 async fetch(req,env){
 const u=new URL(req.url);
 if(req.method==='OPTIONS')return new Response(null,{headers:CORS});
 if(u.pathname==='/feed.xml')return feed();
 if(u.pathname==='/vapid')return Response.json({publicKey:env.VAPID_PUBLIC_KEY},{headers:CORS});
 if(u.pathname==='/subscribe'&&req.method==='POST'){
  const sub=await req.json();
  if(!sub.endpoint)return new Response('bad',{status:400});
  await env.SUBS.put(await sha(sub.endpoint),JSON.stringify(sub));
  return Response.json({ok:true},{headers:CORS});
 }
 if(u.pathname==='/notify'&&req.method==='POST'){
  if(req.headers.get('Authorization')!=='Bearer '+env.PUSH_TOKEN)return new Response('unauthorized',{status:401});
  const payload=await req.text();
  return Response.json(await broadcast(env,payload),{headers:CORS});
 }
 return new Response('每日限免 push', {headers:CORS});
}};
async function sha(s){const h=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(s));return [...new Uint8Array(h)].map(b=>b.toString(16).padStart(2,'0')).join('');}
// Web Push with VAPID + aes128gcm encryption (RFC 8291)
const b64u=b=>btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g,'-').replace(/\//g,'_').replace(/=/g,'');
const ub64=s=>Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));
async function sendPush(sub,payload,env){
 const aud=new URL(sub.endpoint).origin;
 const header=b64u(new TextEncoder().encode(JSON.stringify({typ:'JWT',alg:'ES256'})));
 const claims=b64u(new TextEncoder().encode(JSON.stringify({aud,exp:Math.floor(Date.now()/1000)+43200,sub:env.VAPID_SUBJECT||'mailto:admin@miniios.loc.cc'})));
 const key=await crypto.subtle.importKey('pkcs8',ub64(env.VAPID_PRIVATE_KEY),{name:'ECDSA',namedCurve:'P-256'},false,['sign']);
 const sig=await crypto.subtle.sign({name:'ECDSA',hash:'SHA-256'},key,new TextEncoder().encode(header+'.'+claims));
 const jwt=header+'.'+claims+'.'+b64u(sig);
 const body=await encrypt(sub,payload);
 return fetch(sub.endpoint,{method:'POST',headers:{Authorization:`vapid t=${jwt}, k=${env.VAPID_PUBLIC_KEY}`,'Content-Encoding':'aes128gcm','Content-Type':'application/octet-stream',TTL:'86400'},body});
}
async function encrypt(sub,payload){
 const uaPub=ub64(sub.keys.p256dh),auth=ub64(sub.keys.auth);
 const kp=await crypto.subtle.generateKey({name:'ECDH',namedCurve:'P-256'},true,['deriveBits']);
 const asPub=new Uint8Array(await crypto.subtle.exportKey('raw',kp.publicKey));
 const uaKey=await crypto.subtle.importKey('raw',uaPub,{name:'ECDH',namedCurve:'P-256'},false,[]);
 const secret=await crypto.subtle.deriveBits({name:'ECDH',public:uaKey},kp.privateKey,256);
 const salt=crypto.getRandomValues(new Uint8Array(16));
 const info=new TextEncoder().encode('WebPush: info\0');
 const ikm=await hkdf(auth,secret,concat(info,uaPub,asPub),32);
 const cek=await hkdf(salt,ikm,new TextEncoder().encode('Content-Encoding: aes128gcm\0'),16);
 const nonce=await hkdf(salt,ikm,new TextEncoder().encode('Content-Encoding: nonce\0'),12);
 const aes=await crypto.subtle.importKey('raw',cek,{name:'AES-GCM'},false,['encrypt']);
 const plain=concat(new TextEncoder().encode(payload),new Uint8Array([2]));
 const cipher=new Uint8Array(await crypto.subtle.encrypt({name:'AES-GCM',iv:nonce},aes,plain));
 const rs=new Uint8Array(4);new DataView(rs.buffer).setUint32(0,4096);
 return concat(salt,rs,new Uint8Array([asPub.length]),asPub,cipher);
}
async function hkdf(salt,ikm,info,len){
 const k=await crypto.subtle.importKey('raw',ikm,'HKDF',false,['deriveBits']);
 return new Uint8Array(await crypto.subtle.deriveBits({name:'HKDF',hash:'SHA-256',salt,info},k,len*8));
}
function concat(...arrs){const n=arrs.reduce((a,b)=>a+b.length,0),o=new Uint8Array(n);let p=0;for(const a of arrs){o.set(a,p);p+=a.length;}return o;}
