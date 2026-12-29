#!/usr/bin/env python3
"""Interactive live panel for a running SandboxSession (stdlib only).

The panel is a tiny HTTP server with one HTML page:
  GET  /            -> page
  GET  /api/state   -> {time_ns, values, widgets, log, done}
  POST /api/input   -> {"changes": {"sw[0]": "1"}, "pulse": ["btn[0]"]}
  POST /api/finish  -> end the session now

A background thread advances the simulation in small real-time-ish steps so
LEDs / seven-segment displays / serial output update continuously.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


PAGE = r"""<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>شبیه‌سازی زنده FPGA</title>
<style>
 body{font-family:system-ui,Tahoma,sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:14px}
 h1{font-size:17px;margin:0 0 10px}
 .card{background:#1e293b;border-radius:12px;padding:12px;margin-bottom:12px}
 .row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
 .bit{display:inline-flex;flex-direction:column;align-items:center;font-size:11px;color:#94a3b8}
 .led{width:22px;height:22px;border-radius:50%;background:#334155;border:2px solid #475569}
 .led.on{background:#22c55e;border-color:#4ade80;box-shadow:0 0 10px #22c55e}
 .led.x{background:#b45309;border-color:#f59e0b}
 .sw{width:46px;height:26px;border-radius:13px;background:#334155;position:relative;cursor:pointer;border:none}
 .sw.on{background:#2563eb}
 .sw::after{content:"";position:absolute;top:3px;right:3px;width:20px;height:20px;border-radius:50%;background:#e2e8f0;transition:.15s}
 .sw.on::after{right:23px}
 .btn{padding:8px 16px;border-radius:8px;border:none;background:#7c3aed;color:#fff;font-size:14px;cursor:pointer}
 .btn:active{background:#a78bfa}
 .btn.finish{background:#dc2626}
 .val{font-family:monospace;font-size:12px;color:#cbd5e1}
 pre{background:#0b1220;padding:10px;border-radius:8px;max-height:180px;overflow:auto;font-size:12px;margin:0}
 .muted{color:#94a3b8;font-size:12px}
</style></head><body>
<h1>🧪 شبیه‌سازی زنده FPGA</h1>
<div class="card"><div class="row"><span id="time" class="val">زمان: 0 ns</span>
 <span id="status" class="muted">در حال اجرا…</span></div></div>
<div id="inputs"></div>
<div id="outputs"></div>
<div class="card"><div class="muted" style="margin-bottom:6px">خروجی سریال / لاگ</div><pre id="log"></pre></div>
<div class="card"><button class="btn finish" onclick="finish()">پایان و دریافت نتیجه</button></div>
<script>
let widgets=[], state={}, pending=false;
async function load(){
  const r=await fetch('/api/state'); const s=await r.json();
  state=s; render(s); document.getElementById('time').textContent='زمان: '+Math.round(s.time_ns)+' ns';
  document.getElementById('status').textContent = s.done ? 'پایان یافت' : 'در حال اجرا…';
  document.getElementById('log').textContent = s.log||'';
}
function bits(v){return (v||'').split('').reverse();}
function render(s){
  if(!s.widgets) return;
  if(widgets.length!==s.widgets.length){ build(s.widgets); }
  for(const w of s.widgets){
    const val=s.values[w.name]||'';
    const b=bits(val);
    if(w.kind==='input'){
      const el=document.getElementById('in_'+w.name);
      if(el) el.className='sw'+(b[0]==='1'?' on':'');
    } else if(w.kind==='button'){
      // momentary: nothing to update
    } else if(w.kind==='led'){
      b.forEach((bit,i)=>{const e=document.getElementById('led_'+w.name+'_'+i); if(e) e.className='led'+(bit==='1'?' on':(bit==='x'||bit==='z'?' x':''));});
    } else if(w.kind==='seg'){
      b.forEach((bit,i)=>{const e=document.getElementById('led_'+w.name+'_'+i); if(e) e.className='led'+(bit==='1'?' on':(bit==='x'||bit==='z'?' x':''));});
    } else {
      const e=document.getElementById('val_'+w.name); if(e) e.textContent=val;
    }
  }
}
function build(ws){
  widgets=ws;
  const ins=document.getElementById('inputs'), outs=document.getElementById('outputs');
  ins.innerHTML='<div class="card"><div class="muted" style="margin-bottom:8px">ورودی‌ها</div><div class="row" id="inrow"></div></div>';
  outs.innerHTML='<div class="card"><div class="muted" style="margin-bottom:8px">خروجی‌ها</div><div class="row" id="outrow"></div></div>';
  const inrow=document.getElementById('inrow'), outrow=document.getElementById('outrow');
  for(const w of ws){
    if(w.kind==='input'){
      const d=document.createElement('div'); d.className='bit';
      const b=document.createElement('button'); b.className='sw'; b.id='in_'+w.name;
      b.onclick=()=>{ const cur=(state.values[w.name]||'0')[0]; send({changes:{[w.name]: cur==='1'?'0':'1'}}); };
      d.appendChild(b); d.appendChild(document.createTextNode(w.label)); inrow.appendChild(d);
    } else if(w.kind==='button'){
      const d=document.createElement('div'); d.className='bit';
      const b=document.createElement('button'); b.className='btn'; b.textContent=w.label;
      b.onmousedown=()=>send({changes:{[w.name]:'1'},pulse:[w.name]});
      b.ontouchstart=(e)=>{e.preventDefault();send({changes:{[w.name]:'1'},pulse:[w.name]});};
      d.appendChild(b); d.appendChild(document.createTextNode(w.label)); inrow.appendChild(d);
    } else if(w.kind==='led'||w.kind==='seg'){
      const n=(w.width||1);
      for(let i=0;i<n;i++){
        const d=document.createElement('div'); d.className='bit';
        const l=document.createElement('div'); l.className='led'; l.id='led_'+w.name+'_'+i;
        d.appendChild(l); d.appendChild(document.createTextNode(n>1?i:w.label)); outrow.appendChild(d);
      }
    } else {
      const d=document.createElement('div'); d.className='bit';
      const v=document.createElement('span'); v.className='val'; v.id='val_'+w.name; v.textContent='-';
      d.appendChild(v); d.appendChild(document.createTextNode(w.label)); outrow.appendChild(d);
    }
  }
}
async function send(body){
  await fetch('/api/input',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
}
async function finish(){ await fetch('/api/finish',{method:'POST'}); }
setInterval(load, 120); load();
</script></body></html>
"""


class LivePanel:
    """Owns the HTTP server and the simulation stepping thread."""

    def __init__(self, session, report, widgets, step_ns, interval=0.02, max_seconds=1200,
                 idle_grace=90):
        self.session = session
        self.report = report
        self.widgets = widgets
        self.step_ns = float(step_ns)
        self.interval = interval
        self.max_seconds = max_seconds
        self.idle_grace = idle_grace
        self.seen = 0
        self.values = {}
        self.log = ""
        self.time_ns = 0.0
        self.done = False
        self.changes = {}
        self.pulse = []
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.finished = threading.Event()
        self.httpd = None
        self.thread = None
        self.port = None

    # ---- server ----
    def start_server(self, host="127.0.0.1", port=0):
        panel = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def _send(self, code, body, ctype="application/json"):
                data = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.startswith("/api/state"):
                    panel.seen += 1
                    payload = json.dumps({
                        "time_ns": panel.time_ns,
                        "values": panel.values,
                        "widgets": panel.widgets,
                        "log": panel.log,
                        "done": panel.done,
                    })
                    self._send(200, payload)
                else:
                    self._send(200, PAGE, "text/html; charset=utf-8")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:  # noqa: BLE001
                    body = {}
                if self.path.startswith("/api/input"):
                    with panel.lock:
                        for k, v in (body.get("changes") or {}).items():
                            panel.changes[k] = str(v)
                        for k in (body.get("pulse") or []):
                            panel.pulse.append(str(k))
                    self._send(200, '{"ok":true}')
                elif self.path.startswith("/api/finish"):
                    panel.finish()
                    self._send(200, '{"ok":true}')
                else:
                    self._send(404, '{"error":"not found"}')

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self.port

    # ---- stepping ----
    def _apply_changes(self):
        """Turn panel.changes into SandboxSession changes dict."""
        with self.lock:
            changes = dict(self.changes)
            self.changes.clear()
            pulses = list(self.pulse)
            self.pulse.clear()
        return changes, pulses

    def run(self):
        """Step the simulation until finish() or the time cap."""
        started = time.monotonic()
        try:
            while not self.stop_event.is_set():
                elapsed = time.monotonic() - started
                if elapsed > self.max_seconds:
                    break
                if self.seen == 0 and elapsed > self.idle_grace:
                    self.log = (self.log + "\nپنل زنده تا ۹۰ ثانیه باز نشد؛ جاب خودکار تمام شد.")[-4000:]
                    break
                changes, pulses = self._apply_changes()
                try:
                    result = self.session.advance(self.step_ns, changes, trace=False)
                except Exception as exc:  # noqa: BLE001
                    self.log = (self.log + "\n" + str(exc))[-4000:]
                    break
                port_values = result.get("values") or {}
                values = dict(port_values)
                for w in self.widgets:
                    raw = port_values.get(w.get("port"), "")
                    pos = w.get("pos")
                    if pos is None:
                        values[w["name"]] = raw
                    else:
                        values[w["name"]] = raw[pos] if 0 <= pos < len(raw) else "0"
                self.values = values
                self.time_ns = result.get("time_ns") or self.time_ns
                if result.get("log"):
                    self.log = result["log"][-4000:]
                if pulses:
                    with self.lock:
                        for name in pulses:
                            self.changes[name] = "0"
                time.sleep(self.interval)
        finally:
            self.done = True
            self.finished.set()

    def finish(self):
        self.stop_event.set()

    def close(self):
        self.stop_event.set()
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
            self.httpd = None
