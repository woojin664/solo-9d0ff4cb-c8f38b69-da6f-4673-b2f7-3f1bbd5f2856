PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>分支预览平台 · 本地演示</title>
<style>
:root{
  --bg:#0b1220; --panel:#111a2e; --panel2:#0f1729; --line:#22314e;
  --text:#e6edf7; --muted:#8fa3c0; --accent:#4f8cff; --ok:#2fbf71;
  --warn:#f0a63a; --bad:#ef5b6b; --chip:#1a2742;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 600px at 20% -10%,#16213c,#0b1220 55%);
     color:var(--text);font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",
     "PingFang SC","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.55}
.wrap{max-width:1240px;margin:0 auto;padding:28px 22px 80px}
header{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:8px}
h1{font-size:22px;margin:0;letter-spacing:.2px}
.sub{color:var(--muted);font-size:13px}
.grid{display:grid;grid-template-columns:minmax(320px,380px) 1fr;gap:18px;
      align-items:start;margin-top:22px}
@media (max-width:900px){.grid{grid-template-columns:1fr}}
.card{background:linear-gradient(180deg,#121c31,#101827);border:1px solid var(--line);
      border-radius:14px;padding:18px}
.card h2{font-size:14px;margin:0 0 14px;color:#c8d6ee;font-weight:600;
         letter-spacing:.04em;text-transform:uppercase}
.card h2 .hint{float:right;text-transform:none;letter-spacing:0;color:var(--muted);
               font-weight:400}
label{display:block;font-size:12px;color:var(--muted);margin:10px 0 6px}
input,select{width:100%;background:#0b1424;border:1px solid var(--line);color:var(--text);
             border-radius:9px;padding:9px 11px;font-size:14px;outline:none}
input:focus,select:focus{border-color:var(--accent)}
button{background:var(--accent);border:0;color:#fff;border-radius:9px;padding:9px 14px;
       font-size:13px;font-weight:600;cursor:pointer}
button:hover{filter:brightness(1.08)}
button:disabled{opacity:.45;cursor:not-allowed}
button.ghost{background:#17233c;border:1px solid var(--line);color:#cfe0ff;font-weight:500}
button.danger{background:transparent;border:1px solid #5a2a34;color:#ff9aa6}
button.small{padding:5px 10px;font-size:12px;border-radius:7px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:3px 10px;
      font-size:12px;border:1px solid var(--line);background:var(--chip);white-space:nowrap}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted);display:inline-block}
.dot.ok{background:var(--ok);box-shadow:0 0 0 3px rgba(47,191,113,.16)}
.dot.bad{background:var(--bad);box-shadow:0 0 0 3px rgba(239,91,107,.16)}
.dot.warn{background:var(--warn);box-shadow:0 0 0 3px rgba(240,166,58,.16)}
.status{display:flex;gap:14px;flex-wrap:wrap;margin:6px 0 0}
.stat{background:var(--panel2);border:1px solid var(--line);border-radius:11px;
      padding:10px 14px;min-width:150px}
.stat .k{font-size:11px;color:var(--muted);letter-spacing:.06em}
.stat .v{font-size:15px;font-weight:600;margin-top:2px}
.preview{border:1px solid var(--line);border-radius:13px;padding:15px 16px;margin-bottom:12px;
         background:linear-gradient(180deg,#121c31,#0e1626)}
.preview.exited{opacity:.72}
.preview .top{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;
              flex-wrap:wrap}
.preview .id{font-family:var(--mono);color:var(--muted);font-size:12px}
.preview a.url{color:#8fc0ff;text-decoration:none;font-family:var(--mono);font-size:13.5px;
               word-break:break-all}
.preview a.url:hover{text-decoration:underline}
.preview .meta{display:flex;gap:16px;flex-wrap:wrap;color:var(--muted);font-size:12.5px;
               margin-top:6px}
.preview .meta b{color:#cfe0ff;font-weight:500;font-variant-numeric:tabular-nums}
.timer{font-variant-numeric:tabular-nums;font-family:var(--mono)}
.bar{height:4px;border-radius:999px;background:#1a2742;overflow:hidden;margin-top:12px}
.bar > i{display:block;height:100%;background:linear-gradient(90deg,#4f8cff,#2fbf71);
         transition:width .5s linear}
.bar.warn > i{background:linear-gradient(90deg,#f0a63a,#ef5b6b)}
.detail{margin-top:8px;color:#f3c98b;font-size:12.5px}
.detail.bad{color:#ff9aa6}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.empty{color:var(--muted);text-align:center;padding:34px 0;border:1px dashed var(--line);
       border-radius:12px}
.events{max-height:520px;overflow:auto;font-size:12.5px}
.event{display:grid;grid-template-columns:64px 1fr;gap:10px;padding:7px 0;
       border-bottom:1px solid #17223a}
.event .t{color:var(--muted);font-family:var(--mono)}
.kind{font-family:var(--mono);font-size:10.5px;color:#9db3d6;background:#16223a;
      border-radius:5px;padding:1px 6px;margin-right:6px}
.kind.bad{color:#ffb3bd}.kind.ok{color:#8fe3b4}.kind.warn{color:#ffd28c}
#toast{position:fixed;right:22px;bottom:22px;display:flex;flex-direction:column;gap:8px;
       z-index:9}
.toast{background:#14213a;border:1px solid var(--line);border-left:3px solid var(--accent);
       padding:10px 14px;border-radius:9px;box-shadow:0 10px 30px rgba(0,0,0,.35);
       max-width:420px;font-size:13px}
.toast.err{border-left-color:var(--bad)}
code{font-family:var(--mono);background:#0a1220;border:1px solid #1b2944;border-radius:5px;
     padding:1px 6px;font-size:12px}
.note{color:var(--muted);font-size:12px;margin:8px 0 0}
.banner{border:1px solid #5a3a1c;background:#241a10;color:#ffd28c;border-radius:11px;
        padding:10px 14px;margin-top:16px;font-size:13px;display:none}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>分支预览平台</h1>
    <span class="sub">本地 HTTP 样例 · 带到期时间 · 手动回收 · 管理进程可重启</span>
    <span id="mgrPill" class="pill" style="margin-left:auto"><span class="dot"></span>
      <span id="mgrText">管理进程状态读取中…</span></span>
  </header>

  <div class="status">
    <div class="stat"><div class="k">管理进程</div>
      <div class="v" id="statMgr">—</div></div>
    <div class="stat"><div class="k">心跳年龄</div>
      <div class="v" id="statBeat">—</div></div>
    <div class="stat"><div class="k">运行中预览</div>
      <div class="v" id="statLive">—</div></div>
    <div class="stat"><div class="k">预留端口</div>
      <div class="v" id="statClaims">—</div></div>
    <div class="stat"><div class="k">端口范围</div>
      <div class="v" id="statRange">—</div></div>
  </div>

  <div id="mgrBanner" class="banner"></div>

  <div class="grid">
    <div>
      <div class="card">
        <h2>新建预览</h2>
        <label for="label">分支 / 标签</label>
        <input id="label" placeholder="例如 feature/login" maxlength="80">
        <label for="ttl">到期时间（秒）</label>
        <input id="ttl" type="number" min="5" value="900">
        <div class="row" style="margin-top:8px">
          <button class="ghost small" data-ttl="30">30s</button>
          <button class="ghost small" data-ttl="120">2m</button>
          <button class="ghost small" data-ttl="900">15m</button>
          <button class="ghost small" data-ttl="3600">1h</button>
        </div>
        <div class="row" style="margin-top:14px">
          <label for="failMode" style="margin:0">启动样例（演示）</label>
          <select id="failMode" style="max-width:230px">
            <option value="">正常启动</option>
            <option value="error">启动时报错后退出</option>
            <option value="exit7">不报错、退出码 7</option>
            <option value="sigterm">被 SIGTERM 终止</option>
            <option value="slow">迟迟不就绪（超时）</option>
          </select>
        </div>
        <div class="row" style="margin-top:16px">
          <button id="createBtn">启动预览</button>
        </div>
        <p class="note">端口只会在旧实例确认退出且空闲后重新分配。</p>
      </div>

      <div class="card" style="margin-top:18px">
        <h2>演示：重启管理进程</h2>
        <p class="note" style="margin-top:0">
          重启负责到期回收的管理进程。仍有效的预览保持原地址和到期时间；
          恢复后继续回收到期或尚未收完的实例。
        </p>
        <div class="row" style="margin-top:12px">
          <button id="restartMgrBtn" class="ghost">重启管理进程</button>
        </div>
        <p class="note" id="restartHint">等价命令（终端执行）：</p>
        <pre style="background:#0a1220;border:1px solid #1b2944;border-radius:9px;
                    padding:12px;font-family:var(--mono);font-size:12.5px;overflow:auto;
                    margin:6px 0 0">docker compose exec preview-platform \
  python -I /app/ctl.py restart-manager</pre>
      </div>
    </div>

    <div>
      <div class="card">
        <h2>预览实例 <span class="hint" id="autoHint">每 1s 刷新</span></h2>
        <div id="previews"><div class="empty">暂无预览</div></div>
      </div>
      <div class="card" style="margin-top:18px">
        <h2>事件 <span class="hint">最新 60 条</span></h2>
        <div class="events" id="events"><div class="empty">暂无事件</div></div>
      </div>
    </div>
  </div>
</div>
<div id="toast"></div>

<script>
const $ = (s, el=document) => el.querySelector(s);
let STATE = null;
let seen = new Set();
let managerWasAlive = null;

function toast(msg, err=false){
  const el = document.createElement('div');
  el.className = 'toast' + (err ? ' err' : '');
  el.textContent = msg;
  $('#toast').appendChild(el);
  setTimeout(()=>{ el.style.opacity='0'; el.style.transition='opacity .4s';
                   setTimeout(()=>el.remove(), 450); }, 4200);
}

async function api(path, opts={}){
  const res = await fetch(path, {headers:{'Content-Type':'application/json'}, ...opts});
  let data = {};
  try { data = await res.json(); } catch(e) {}
  if(!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

function stateName(s){
  return {starting:'启动中', running:'运行中', stopping:'回收中', terminating:'收尾中',
          exited:'已退出'}[s] || s;
}
function stateDot(s){
  return {starting:'warn', running:'ok', stopping:'warn', terminating:'warn',
          exited:'bad'}[s] || '';
}
function esc(s){
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',
    '"':'&quot;',"'":'&#39;'}[c]));
}
function dur(sec){
  const neg = sec < 0; sec = Math.abs(Math.round(sec));
  const h = Math.floor(sec/3600), m = Math.floor(sec%3600/60), s = sec%60;
  let out = h ? `${h}h${String(m).padStart(2,'0')}m` : (m ? `${m}m${String(s).padStart(2,'0')}s` : `${s}s`);
  return (neg?'-':'') + out;
}

function renderManager(st){
  const m = st.manager;
  const pill = $('#mgrPill .dot');
  pill.className = 'dot ' + (m.alive ? 'ok' : 'bad');
  $('#mgrText').textContent = m.alive ? '管理进程在线' : '管理进程离线';
  $('#statMgr').textContent = m.alive ? '在线' : '离线';
  $('#statBeat').textContent = m.heartbeat_age == null ? '—' :
      dur(m.heartbeat_age) + ' 前';
  const banner = $('#mgrBanner');
  if(!m.alive){
    banner.style.display = 'block';
    banner.innerHTML = '管理进程当前不在线：到期回收与手动回收会暂停，' +
      '但预览本身（独立进程/容器）继续运行。重启管理进程后会自动继续回收。'
      + ' 最后身份：<code>' + esc(m.identity || '未知') + '</code>';
  } else {
    banner.style.display = 'none';
  }
  if(managerWasAlive === false && m.alive){
    toast('管理进程已恢复，继续处理到期与未完成的回收');
  }
  if(managerWasAlive === true && !m.alive){
    toast('管理进程失联：预览保持运行，回收暂停', true);
  }
  managerWasAlive = m.alive;
}

function renderPreviews(st){
  const box = $('#previews');
  const list = st.previews;
  const live = list.filter(p => p.state !== 'exited').length;
  $('#statLive').textContent = live + ' / ' + list.length;
  $('#statClaims').textContent = st.port_claims + ' 个';
  $('#statRange').textContent = st.port_range[0] + '–' + st.port_range[1];
  if(!list.length){
    box.innerHTML = '<div class="empty">暂无预览，先在左侧启动一个。</div>';
    return;
  }
  box.innerHTML = list.map(p => {
    const rem = p.remaining;
    const pct = Math.max(0, Math.min(100, 100 * rem / Math.max(1, p.ttl)));
    const warn = p.state !== 'exited' && rem < Math.min(60, p.ttl * .2) ? ' warn' : '';
    const exitedCls = p.state === 'exited' ? ' exited' : '';
    const urlHtml = p.url
      ? `<a class="url" href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.url)}</a>`
      : `<span class="url" style="color:#6f819e">（地址已释放端口 ${p.port}）</span>`;
    let detail = '';
    if(p.detail) detail = `<div class="detail${p.state==='exited'?' bad':''}">${esc(p.detail)}</div>`;
    if(p.start_error && p.start_error !== p.detail)
      detail += `<div class="detail bad">${esc(p.start_error)}</div>`;
    const liveCtl = p.state !== 'exited';
    let demo = '';
    if(st.demo_tools && p.state === 'running'){
      demo += `<button class="ghost small" data-act="crash" data-id="${p.id}"
        title="模拟预览进程被外部杀掉（不走平台回收）">模拟进程崩溃</button>`;
      demo += `<button class="ghost small" data-act="steal" data-id="${p.id}" data-port="${p.port}"
        title="让另一个进程抢占该端口">模拟端口被抢占</button>`;
    }
    if(st.demo_tools && p.claimed && p.listener_pid &&
       (!p.alive || p.listener_pid !== p.pid) && p.state === 'exited'){
      demo += `<button class="ghost small" data-act="release" data-port="${p.port}"
        title="让外部占用进程退出">释放外部占用</button>`;
    }
    return `<div class="preview${exitedCls}">
      <div class="top">
        <div>
          <div class="id">#${p.id} · ${esc(p.label || '未命名分支')}</div>
          <div style="margin-top:4px">${urlHtml}</div>
        </div>
        <span class="pill"><span class="dot ${stateDot(p.state)}"></span>
          ${esc(stateName(p.state))}${p.reason ? ' · ' + esc(p.reason) : ''}</span>
      </div>
      <div class="meta">
        <span>端口 <b>${p.port}</b></span>
        <span>PID <b>${p.pid ?? '—'}</b></span>
        <span>剩余 <b class="timer" data-rem="${rem}">${dur(rem)}</b></span>
        <span>到期 <b>${esc(p.expires_text)}</b></span>
        <span>监听 <b>${p.listening ? (p.listener_pid ? 'pid '+p.listener_pid : '未知进程') : '空闲'}</b></span>
        <span>端口预留 <b>${p.claimed ? '是' : '否'}</b></span>
      </div>
      <div class="bar${warn}"><i style="width:${p.state==='exited'?0:pct}%"></i></div>
      ${detail}
      <div class="actions">
        <button class="ghost small" data-act="open" data-id="${p.id}"
          ${p.url ? '' : 'disabled'}>打开预览</button>
        <button class="danger small" data-act="stop" data-id="${p.id}"
          ${liveCtl ? '' : 'disabled'}>回收</button>
        ${demo}
      </div>
    </div>`;
  }).join('');
}

function renderEvents(events){
  const box = $('#events');
  const cls = k => k.includes('fail') || k.includes('taken') ? 'bad'
      : (k.includes('reclaim') || k.includes('created') || k.includes('manager')
         ? 'ok' : (k.includes('held') || k.includes('stop') || k.includes('adopt') ? 'warn' : ''));
  if(!events.length){ box.innerHTML = '<div class="empty">暂无事件</div>'; return; }
  box.innerHTML = events.map(e => `<div class="event">
    <div class="t">${esc(e.time)}</div>
    <div><span class="kind ${cls(e.kind)}">${esc(e.kind)}</span>${esc(e.message)}</div>
  </div>`).join('');
  for(const e of events){
    if(!seen.has(e.ts + e.kind + e.message)){ seen.add(e.ts + e.kind + e.message); }
  }
}

async function refresh(){
  try {
    const [st, events] = await Promise.all([api('/api/state'), api('/api/events')]);
    STATE = st;
    renderManager(st);
    renderPreviews(st);
    renderEvents(events);
    $('#ttl').placeholder = '默认 ' + st.default_ttl;
  } catch(e) {
    $('#mgrText').textContent = '无法连接网页服务';
    $('#mgrPill .dot').className = 'dot bad';
  }
}

// Local countdown between polls
setInterval(()=>{
  document.querySelectorAll('.timer[data-rem]').forEach(el=>{
    const started = Number(el.dataset.stamp || 0);
    const base = Number(el.dataset.rem);
    if(!el.dataset.stamp){ el.dataset.stamp = String(Date.now()); el.dataset.base = String(base); }
    const rem = Number(el.dataset.base) - (Date.now() - Number(el.dataset.stamp))/1000;
    el.textContent = dur(rem);
  });
}, 1000);

document.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('button[data-act]');
  if(btn){
    const id = btn.dataset.id, act = btn.dataset.act;
    try {
      if(act === 'stop'){
        btn.disabled = true;
        await api(`/api/previews/${id}/stop`, {method:'POST', body:'{}'});
        toast(`已请求回收预览 #${id}，管理进程将确认退出后释放端口`);
      } else if(act === 'open'){
        const p = STATE.previews.find(x => x.id === Number(id));
        if(p && p.url) window.open(p.url, '_blank', 'noopener');
      } else if(act === 'crash'){
        const r = await api(`/api/previews/${id}/crash`, {method:'POST', body:'{}'});
        toast(`已模拟进程崩溃：${JSON.stringify(r.runner)}`);
      } else if(act === 'steal'){
        await api('/api/demo/steal-port', {method:'POST',
          body: JSON.stringify({port: Number(btn.dataset.port)})});
        toast(`外部进程已尝试占用端口 ${btn.dataset.port}`);
      } else if(act === 'release'){
        await api('/api/demo/release-port', {method:'POST',
          body: JSON.stringify({port: Number(btn.dataset.port)})});
        toast(`已通知外部进程释放端口 ${btn.dataset.port}`);
      }
    } catch(e){ toast(e.message, true); }
    refresh();
    return;
  }
  if(ev.target.dataset.ttl){
    $('#ttl').value = ev.target.dataset.ttl;
    return;
  }
  if(ev.target.id === 'restartMgrBtn'){
    const btn = ev.target;
    btn.disabled = true; btn.textContent = '重启中…';
    try {
      const r = await api('/api/demo/restart-manager', {method:'POST', body:'{}'});
      toast(`管理进程已重启：pid ${r.old_pid} → ${r.new_pid}，预览未受影响`);
    } catch(e){ toast(e.message, true); }
    btn.disabled = false; btn.textContent = '重启管理进程';
    setTimeout(refresh, 800);
    return;
  }
});

$('#createBtn').addEventListener('click', async () => {
  const btn = $('#createBtn');
  btn.disabled = true; btn.textContent = '启动中…';
  try {
    const ttl = Number($('#ttl').value || 900);
    const failMode = $('#failMode') ? $('#failMode').value : '';
    const data = await api('/api/previews', {method:'POST',
      body: JSON.stringify({label: $('#label').value, ttl, fail_mode: failMode})});
    const p = data.preview;
    if(p.state === 'running') toast(`预览 #${p.id} 已启动：${p.url}`);
    else toast(`预览 #${p.id} 启动失败：${p.start_error || p.detail || p.reason}`, true);
    refresh();
  } catch(e) { toast(e.message, true); }
  btn.disabled = false; btn.textContent = '启动预览';
});

refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>
"""
