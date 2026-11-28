"""A single-page drill console served at /ui (pure vanilla JS)."""

CONSOLE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>促销改价 · 核对补同步演练台</title>
<style>
  :root { --c:#1f6feb; --ok:#1a7f37; --warn:#9a6700; --err:#cf222e; --line:#d0d7de; --bg:#f6f8fa; }
  * { box-sizing: border-box; }
  body { margin:0; font:14px/1.5 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; background:var(--bg); color:#1f2328; }
  header { background:#0d1117; color:#fff; padding:14px 22px; }
  header h1 { margin:0; font-size:18px; }
  header .meta { color:#9da7b3; font-size:12px; margin-top:4px; }
  main { max-width:1180px; margin:18px auto; padding:0 16px; display:grid; grid-template-columns: 380px 1fr; gap:16px; }
  .card { background:#fff; border:1px solid var(--line); border-radius:10px; padding:14px 16px; margin-bottom:14px; }
  .card h2 { font-size:15px; margin:0 0 10px; }
  .step { border-left:3px solid var(--c); padding-left:10px; margin:10px 0; }
  label { display:block; font-size:12px; color:#57606a; margin:6px 0 2px; }
  input { width:100%; padding:6px 8px; border:1px solid var(--line); border-radius:6px; font-size:13px; }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  button { cursor:pointer; border:1px solid var(--c); background:var(--c); color:#fff; border-radius:6px; padding:7px 10px; font-size:13px; margin:4px 6px 0 0; }
  button.ghost { background:#fff; color:var(--c); }
  button.warn { border-color:var(--warn); background:var(--warn); }
  button.danger { border-color:var(--err); background:var(--err); }
  button:active { opacity:.8; }
  #out { background:#0d1117; color:#d6e2f0; border-radius:10px; padding:14px; min-height:420px; max-height:78vh; overflow:auto;
          font:12px/1.55 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; white-space:pre-wrap; word-break:break-word; }
  .pill { display:inline-block; padding:1px 8px; border-radius:999px; font-size:12px; margin-right:6px; }
  .pill.central { background:#ddf4ff; color:#0969da; border:1px solid #54aeff66; }
  .pill.store { background:#dafbe1; color:#1a7f37; border:1px solid #4ac26b66; }
  .muted { color:#57606a; font-size:12px; }
  a { color:var(--c); }
  .ok { color:#3fb950; } .bad { color:#ff7b72; } .warnc { color:#d29922; }
</style>
</head>
<body>
<header>
  <h1>促销改价 · 门店副本核对 / 发单 / 补同步 / 续办 演练台</h1>
  <div class="meta">
    <a href="/docs" style="color:#79c0ff">当前服务 Swagger /docs</a>
    &nbsp;|&nbsp; 中心 <input id="centralBase" style="display:inline-block;width:230px;padding:2px 6px" />
    &nbsp; 门店 <input id="storeBase" style="display:inline-block;width:230px;padding:2px 6px" />
  </div>
</header>
<main>
  <section>
    <div class="card">
      <h2>参数</h2>
      <div class="row">
        <div><label>商品号 (1~4096)</label><input id="pid" type="number" value="7" min="1" max="4096"/></div>
        <div><label>价格（元）</label><input id="price" value="19.90"/></div>
      </div>
      <div class="row">
        <div><label>第二个差异商品</label><input id="pid2" type="number" value="8"/></div>
        <div><label>价格2</label><input id="price2" value="29.90"/></div>
      </div>
      <div class="muted">所有操作也可直接在各服务的 /docs 中调用。</div>
    </div>

    <div class="card">
      <h2>① 制造漏同步</h2>
      <div class="step">
        <button onclick="centralPrice()">中心改价（只写中心）</button>
        <button class="ghost" onclick="storePrice()">门店改价（只写门店）</button>
        <button class="warn" onclick="centralDelist()">中心下架</button>
      </div>
    </div>

    <div class="card">
      <h2>② 核对摘要 / 发单</h2>
      <div class="step">
        <button onclick="reconcile()">POST /reconcile</button>
        <button class="ghost danger" onclick="failNext()">武装“下次发单失败”</button>
        <div class="muted">差异 ≤3 才发新单并替换原单名单；&gt;3 或发单失败保留原单。</div>
      </div>
    </div>

    <div class="card">
      <h2>③ 收银对单</h2>
      <div class="step">
        <label>核对商品号（逗号分隔，留空=当前单名单）</label>
        <input id="cashierIds" value="7,8,9"/>
        <button onclick="cashier()">GET /cashier</button>
        <div id="sourcePreview" style="margin-top:6px"></div>
      </div>
    </div>

    <div class="card">
      <h2>④ 补同步 / 确认 / 续办</h2>
      <div class="step">
        <button onclick="syncLatest()">凭最新单补同步 /sync</button>
        <button class="ghost" onclick="confirmLatest()">中心确认</button>
        <button class="ghost" onclick="resume()">原单续办 /resume</button>
      </div>
    </div>

    <div class="card">
      <h2>⑤ 丢确认演练 / 两边直查</h2>
      <div class="step">
        <button class="warn" onclick="lostAck()">门店提交补写后丢失确认</button>
        <button class="ghost" onclick="storeActual()">查门店实价+版本</button>
        <button class="ghost" onclick="centralOrder()">查中心单据状态</button>
        <button class="ghost" onclick="latestOrder()">最新单完整名单</button>
      </div>
    </div>

    <div class="card">
      <h2>⑥ 本库流水回收（在各自库内独立进行）</h2>
      <div class="step">
        <label>保留最近几条已提交流水（0~64）</label>
        <input id="keepRecent" type="number" value="8" min="0" max="64"/>
        <button onclick="recycleStart()">受理回收作业 /recycle/jobs</button>
        <button class="ghost" onclick="recycleAdvance()">推进一步（≤64 访问/步）</button>
        <button class="ghost" onclick="recycleList()">查回收作业与进度</button>
        <button class="ghost" onclick="recycleArchive()">查已回收归档</button>
        <button class="ghost danger" onclick="recycleFailStep()">武装“下一步失败”</button>
        <div class="muted">受理冻结窗口：开工后写入的流水全部保留；单步失败回滚，重启后凭回收号继续。</div>
      </div>
    </div>

    <div class="card">
      <h2>运维</h2>
      <button class="danger" onclick="resetBoth()">清空两边数据</button>
      <button class="ghost" onclick="health()">健康/版本</button>
      <div class="muted">重启演练：<code>docker compose restart central store</code> 后用原单号续办。</div>
    </div>
  </section>

  <section>
    <div id="out">就绪。选择左侧步骤开始；所有返回 JSON 会显示在这里。</div>
  </section>
</main>
<script>
const loc = window.location;
const host = loc.hostname || '127.0.0.1';
document.getElementById('centralBase').value = localStorage.cb || (`http://${host}:8000`);
document.getElementById('storeBase').value   = localStorage.sb || (`http://${host}:8001`);
for (const [id,key] of [['centralBase','cb'],['storeBase','sb']]) {
  document.getElementById(id).onchange = e => localStorage[key] = e.target.value.replace(/\/$/,'');
}
const cb = () => document.getElementById('centralBase').value.replace(/\/$/,'');
const sb = () => document.getElementById('storeBase').value.replace(/\/$/,'');
const pid = () => parseInt(document.getElementById('pid').value || '1', 10);
const pid2 = () => parseInt(document.getElementById('pid2').value || '2', 10);
const price = () => document.getElementById('price').value;
const out = (data, tag) => {
  const el = document.getElementById('out');
  const head = tag ? `### ${tag} ###\n` : '';
  el.textContent = head + (typeof data === 'string' ? data : JSON.stringify(data, null, 2));
};
async function req(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  let resp, text;
  try { resp = await fetch(url, opt); text = await resp.text(); }
  catch (e) { out('请求失败（服务是否启动 / 跨域）: ' + e + '\n' + url, 'ERROR'); throw e; }
  let data; try { data = JSON.parse(text); } catch { data = text; }
  out({ http_status: resp.status, ...(typeof data === 'object' && data ? data : { raw: data }) }, `${method} ${url}`);
  return data;
}
const centralPrice = () => req('POST', `${cb()}/products/${pid()}/price`, { price: price(), side: 'central' });
const storePrice   = () => req('POST', `${sb()}/products/${pid()}/price`, { price: price(), side: 'local' });
const centralDelist= () => req('POST', `${cb()}/products/${pid()}/delist`, { side: 'central' });
const reconcile    = () => req('POST', `${cb()}/reconcile`, {});
const failNext     = () => req('POST', `${cb()}/drill/fail-next-order`, {});
const latestOrder  = () => req('GET', `${cb()}/orders/latest`);
const centralOrder = async () => {
  const o = await req('GET', `${cb()}/orders/latest`);
  if (o && o.id) out({ order_id:o.id, status:o.status, phase:o.phase, confirmed:o.confirmed,
      restored:o.restored, cashier_source:o.cashier_source, product_ids:o.product_ids,
      clean:o.clean, dirty:o.dirty, status_label_zh:o.status_label_zh }, '中心单据状态');
};
const storeActual  = () => req('GET', `${sb()}/products/${pid()}/actual`);
const syncLatest   = () => req('POST', `${cb()}/sync`, {});
const confirmLatest= () => req('POST', `${cb()}/orders/latest/confirm`, {});
const resume       = () => req('POST', `${cb()}/resume`, {});
const lostAck      = () => req('POST', `${cb()}/drill/lost-ack`, { product_id: pid() });

// 流水回收走“相对路径”：在哪个节点的 /ui 打开，就回收哪个节点的本库
const keepRecent   = () => {
  const v = parseInt(document.getElementById('keepRecent').value || '0', 10);
  return Math.min(64, Math.max(0, isNaN(v) ? 0 : v));
};
let currentRecycleJob = null;
const recycleStart  = async () => {
  const d = await req('POST', '/recycle/jobs', { keep_recent: keepRecent() });
  if (d && d.job_id) currentRecycleJob = d.job_id;
};
const recycleAdvance = () => {
  const id = currentRecycleJob;
  if (!id) return out('请先受理一个回收作业（或用 /recycle/jobs 查回收号）', '提示');
  return req('POST', `/recycle/jobs/${id}/advance`, {});
};
const recycleList   = async () => {
  const d = await req('GET', '/recycle/jobs?limit=20');
  if (d && d.jobs && d.jobs.length) currentRecycleJob = d.jobs[0].job_id;
};
const recycleArchive = () => req('GET', '/recycle/archive?limit=100');
const recycleFailStep = () => req('POST', '/recycle/drill/fail-next-step', {});
const health       = async () => {
  const a = await fetch(`${cb()}/health`).then(r=>r.json()).catch(e=>({error:String(e)}));
  const b = await fetch(`${sb()}/health`).then(r=>r.json()).catch(e=>({error:String(e)}));
  out({ central:a, store:b }, 'health');
};
async function cashier() {
  const ids = document.getElementById('cashierIds').value.trim();
  const data = await req('GET', `${cb()}/cashier` + (ids ? `?ids=${encodeURIComponent(ids)}` : ''));
  const pv = document.getElementById('sourcePreview');
  if (data && data.items) {
    pv.innerHTML = data.items.map(i =>
      `<span class="pill ${i.source}">#${i.product_id} ${i.source==='central'?'中心':'门店'} `+
      `${i.price===null||i.price===undefined?'无值':('¥'+i.price)} ${i.status||''}</span>`).join('');
  }
}
async function resetBoth() {
  if (!confirm('清空中心与门店的全部演练数据？')) return;
  await req('POST', `${cb()}/admin/reset`, {});
  await req('POST', `${sb()}/admin/reset`, {});
}
</script>
</body>
</html>
"""
