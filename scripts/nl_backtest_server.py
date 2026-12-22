from __future__ import annotations

"""Local web screen for natural-language backtests.

Run on your own computer (WSL2/Ubuntu) from the repository root:

    python scripts/nl_backtest_server.py            # http://127.0.0.1:8765

The page lets you type a Korean request or build one from drop-downs. Every run
goes through the same path as the command line:

    strategy_nl_compiler -> Strategy DSL -> strategy_dsl_runner.py
    (automatic preflight, PIT execution, canonical CURRENT report)

The server listens on 127.0.0.1 only, runs one backtest at a time, never runs a
DSL that the compiler did not produce from the request text, and serves files
only from its own run directories. It adds no metric calculations: the numbers
shown come from the run's canonical ``report/metrics_CURRENT.csv``.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
import argparse
import csv
import hashlib
import json
import mimetypes
import re
import subprocess
import sys
import threading

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, SCRIPT_DIR.as_posix())

from strategy_dsl_aliases import ALIAS_RULES  # noqa: E402
from strategy_nl_compiler import compile_request  # noqa: E402

ROOT = SCRIPT_DIR.parent
DEFAULT_RUNS_DIR = ROOT / "results/nl_ui/runs"
RUN_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
SERVED_SUFFIXES = {".html", ".csv", ".json", ".png", ".svg", ".txt", ".log"}
MAX_BODY = 64 * 1024
# One requested-period report over the whole requested window (existing report contract).
REPORT_PERIODS = [{"id": "longest", "label": "요청 기간 전체", "start": "longest", "end": "latest"}]

Runner = Callable[[Path, Path, Path, Path], int]


def default_runner(strategy: Path, periods: Path, output_dir: Path, log: Path) -> int:
    cmd = [sys.executable, "-u", (SCRIPT_DIR / "strategy_dsl_runner.py").as_posix(), strategy.as_posix(),
           "--report-periods", periods.as_posix(), "--output-dir", output_dir.as_posix()]
    with log.open("w", encoding="utf-8") as fh:
        return subprocess.run(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT).returncode


@dataclass
class App:
    runs_dir: Path = DEFAULT_RUNS_DIR
    runner: Runner = default_runner
    lock: threading.Lock = field(default_factory=threading.Lock)
    active: str | None = None

    # ---- runs -------------------------------------------------------------
    def start_run(self, text: str) -> tuple[int, dict[str, Any]]:
        compiled = compile_request(text)
        if compiled["status"] != "ok":
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "request_not_ready", "compile": compiled}
        with self.lock:
            if self.active is not None:
                return HTTPStatus.CONFLICT, {"error": "busy", "active_run": self.active,
                                             "message": "다른 백테스트가 실행 중입니다. 끝난 뒤 다시 실행해 주세요."}
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            run_id = f"{stamp}-{hashlib.sha256((stamp + text).encode('utf-8')).hexdigest()[:8]}"
            base = self.runs_dir / run_id
            base.mkdir(parents=True, exist_ok=False)
            (base / "request.json").write_text(json.dumps(
                {"request": text, "compile": compiled, "started_at": stamp}, ensure_ascii=False, indent=2), encoding="utf-8")
            (base / "strategy.json").write_text(json.dumps(compiled["strategy"], ensure_ascii=False, indent=2), encoding="utf-8")
            (base / "report_periods.json").write_text(json.dumps(REPORT_PERIODS, ensure_ascii=False, indent=2), encoding="utf-8")
            self.active = run_id
        threading.Thread(target=self._execute, args=(run_id,), daemon=True).start()
        return HTTPStatus.ACCEPTED, {"run_id": run_id, "compile": compiled}

    def _execute(self, run_id: str) -> None:
        base = self.runs_dir / run_id
        try:
            code = self.runner(base / "strategy.json", base / "report_periods.json", base / "run", base / "runner.log")
        except Exception as exc:  # recorded for the page; never hidden
            code = -1
            (base / "runner.log").write_text(f"runner crashed: {type(exc).__name__}: {exc}\n", encoding="utf-8")
        (base / "exit_code.txt").write_text(str(code), encoding="utf-8")
        with self.lock:
            self.active = None

    def run_dir(self, run_id: str) -> Path | None:
        if not RUN_ID_RE.match(run_id):
            return None
        base = self.runs_dir / run_id
        return base if base.is_dir() else None

    def describe(self, run_id: str) -> dict[str, Any] | None:
        base = self.run_dir(run_id)
        if base is None:
            return None
        request = _read_json(base / "request.json") or {}
        out: dict[str, Any] = {"run_id": run_id, "request": request.get("request"),
                               "assumptions": (request.get("compile") or {}).get("assumptions", [])}
        exit_file = base / "exit_code.txt"
        out["state"] = "finished" if exit_file.exists() else "running"
        out["exit_code"] = int(exit_file.read_text().strip()) if exit_file.exists() else None
        status = _read_json(base / "run" / "run_status.json")
        out["run_status"] = None if status is None else {
            k: status.get(k) for k in ("status", "phase", "nav_ready", "report_ready", "error", "completed_stages")}
        preflight = _read_json(base / "run" / "preflight.json")
        if preflight:
            out["skipped_final_signal_dates"] = preflight.get("skipped_final_signal_dates", [])
            out["signal_count"] = len(preflight.get("signal_dates") or [])
        metrics = base / "run" / "report" / "metrics_CURRENT.csv"
        out["metrics"] = _read_csv(metrics) if metrics.exists() else []
        report = base / "run" / "report" / "report_CURRENT.html"
        out["report_url"] = f"/runs/{run_id}/run/report/report_CURRENT.html" if report.exists() else None
        log = base / "runner.log"
        out["log_tail"] = log.read_text(encoding="utf-8", errors="replace")[-3000:] if log.exists() else ""
        return out

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self.runs_dir.exists():
            return []
        rows = []
        for base in sorted((p for p in self.runs_dir.iterdir() if RUN_ID_RE.match(p.name)), reverse=True)[:limit]:
            request = _read_json(base / "request.json") or {}
            status = _read_json(base / "run" / "run_status.json") or {}
            rows.append({"run_id": base.name, "request": request.get("request"),
                         "state": "finished" if (base / "exit_code.txt").exists() else "running",
                         "status": status.get("status")})
        return rows

    def static_file(self, run_id: str, rel: str) -> Path | None:
        base = self.run_dir(run_id)
        if base is None or not rel:
            return None
        target = (base / rel).resolve()
        if base.resolve() not in target.parents or not target.is_file() or target.suffix.lower() not in SERVED_SUFFIXES:
            return None
        return target


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def factor_options() -> list[dict[str, Any]]:
    """One drop-down entry per registered alias rule (first Korean-friendly term)."""
    out = []
    for rule in ALIAS_RULES:
        term = next((t for t in rule.terms if re.search(r"[가-힣]", t)), rule.terms[0])
        out.append({"term": term, "fixed_direction": rule.fixed_direction, "source": rule.source,
                    "field": rule.field, "note": rule.note})
    return out


def make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "nl-backtest/1"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet console
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload: Any) -> None:
            self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _body(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if length <= 0 or length > MAX_BODY:
                return None
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
            return data if isinstance(data, dict) else None

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/options":
                self._json(200, {"factors": factor_options()})
            elif path == "/api/runs":
                self._json(200, {"runs": app.list_runs(), "active_run": app.active})
            elif path.startswith("/api/runs/"):
                info = app.describe(path[len("/api/runs/"):])
                self._json(200, info) if info else self._json(404, {"error": "not_found"})
            elif path.startswith("/runs/"):
                parts = path[len("/runs/"):].split("/", 1)
                target = app.static_file(parts[0], parts[1] if len(parts) == 2 else "")
                if target is None:
                    self._json(404, {"error": "not_found"})
                else:
                    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                    if ctype.startswith("text/") or ctype.endswith("json"):
                        ctype += "; charset=utf-8"
                    self._send(200, target.read_bytes(), ctype)
            else:
                self._json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            body = self._body()
            text = body.get("text") if body else None
            if not isinstance(text, str) or not text.strip() or len(text) > 2000:
                self._json(400, {"error": "text is required (max 2000 characters)"})
                return
            if self.path == "/api/compile":
                self._json(200, compile_request(text))
            elif self.path == "/api/run":
                code, payload = app.start_run(text)
                self._json(int(code), payload)
            else:
                self._json(404, {"error": "not_found"})

    return Handler


def make_server(app: App, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("this server only listens on the local machine")
    return ThreadingHTTPServer((host, port), make_handler(app))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Local web screen for natural-language backtests")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR.as_posix())
    args = ap.parse_args(argv)
    server = make_server(App(runs_dir=Path(args.runs_dir)), port=args.port)
    print(f"자연어 백테스트 화면: http://127.0.0.1:{args.port}  (종료: Ctrl+C)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


PAGE = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>자연어 백테스트</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d2330;--muted:#667085;--line:#e3e6eb;--accent:#2f5bea;--bad:#c0392b;--warn:#a86400;--good:#1e7d4f}
@media (prefers-color-scheme:dark){:root{--bg:#14171c;--card:#1c2027;--ink:#e8eaee;--muted:#9aa3b2;--line:#2c323c;--accent:#7f9cff;--bad:#ff7b6b;--warn:#f0b35a;--good:#5fd39a}}
*{box-sizing:border-box}body{margin:0;font:15px/1.55 system-ui,-apple-system,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;background:var(--bg);color:var(--ink)}
main{max-width:980px;margin:0 auto;padding:24px 16px 64px}h1{font-size:22px;margin:0 0 4px}p.sub{color:var(--muted);margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:16px}
textarea{width:100%;min-height:86px;font:inherit;padding:10px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit}
button{font:inherit;border:1px solid var(--line);background:transparent;color:inherit;border-radius:8px;padding:7px 12px;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}button:disabled{opacity:.5;cursor:default}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px}
select,input{font:inherit;padding:6px;border:1px solid var(--line);border-radius:6px;background:transparent;color:inherit}
.chip{font-size:13px;padding:4px 10px;border-radius:999px}.muted{color:var(--muted)}.bad{color:var(--bad)}.warn{color:var(--warn)}.good{color:var(--good)}
ul{margin:6px 0;padding-left:20px}table{border-collapse:collapse;width:100%;font-size:14px}th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:right}th:first-child,td:first-child{text-align:left}
pre{white-space:pre-wrap;font-size:12px;max-height:280px;overflow:auto;background:transparent;border:1px solid var(--line);border-radius:8px;padding:8px}
details summary{cursor:pointer;color:var(--muted)}h2{font-size:16px;margin:0 0 8px}
</style></head><body><main>
<h1>자연어 백테스트</h1>
<p class="sub">문장으로 쓰거나 아래에서 조건을 골라 실행합니다. 모든 실행은 저장소의 같은 검증 경로(사전점검 → 시점 데이터 실행 → 표준 성과 계산)를 거칩니다.</p>

<div class="card">
  <h2>요청</h2>
  <textarea id="text" placeholder="예: 코스닥에서 PBR 낮은 20종목, 2015년부터 2024년까지 4월과 10월에 리밸런싱, 코스피 대비"></textarea>
  <div class="row" id="examples"></div>
  <div class="row"><button class="primary" id="compileBtn">해석하기</button><button id="runBtn" disabled>백테스트 실행</button><span id="busy" class="muted"></span></div>
</div>

<div class="card">
  <details><summary>조건을 골라서 문장 만들기</summary>
  <div class="row">시장 <select id="bMarket"><option value="">전체</option><option>코스피</option><option>코스닥</option></select>
    종목 수 <input id="bN" type="number" min="1" max="200" value="20" style="width:70px">
    리밸런싱 <select id="bReb"><option>분기마다</option><option>매월</option><option>반기마다</option><option>4월과 10월</option></select>
    기간 <input id="bStart" type="number" value="2015" style="width:80px">~<input id="bEnd" type="number" value="2024" style="width:80px">
    비교 <select id="bBench"><option value="">없음</option><option>코스피</option><option>코스닥</option><option>코스피200</option><option>코스닥150</option></select></div>
  <div id="bFactors"></div>
  <div class="row"><button id="bAdd">지표 추가</button><button id="bMake">문장으로 넣기</button></div>
  </details>
</div>

<div class="card" id="interp" hidden></div>
<div class="card" id="result" hidden></div>
<div class="card"><h2>최근 실행</h2><div id="runs" class="muted">없음</div></div>
</main>
<script>
const $=s=>document.querySelector(s);let options=[],compiled=null,poll=null;
const examples=["코스닥에서 PBR 낮은 20종목, 2015년부터 2024년까지 4월과 10월에 리밸런싱, 코스피 대비","시가총액 하위 20% 안에서 12-1 모멘텀 높은 30개 종목을 분기마다 2012~2020","저PBR 소형주 10분위 2019년 1월부터 2020년 12월까지"];
examples.forEach(e=>{const b=document.createElement('button');b.className='chip';b.textContent=e.length>34?e.slice(0,34)+'…':e;b.title=e;b.onclick=()=>{$('#text').value=e;compile()};$('#examples').append(b)});
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function api(path,body){const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});return [r.status,await r.json()]}
function applyOption(phrase,opt){const t=$('#text');let v=t.value;let o=opt.replace(/\s*\(.*\)$/,'');v=phrase&&v.includes(phrase)?v.replace(phrase,o):(v+' '+o);t.value=v.trim();compile()}
async function compile(){const text=$('#text').value.trim();if(!text)return;const [s,r]=await api('/api/compile',{text});compiled=r;renderCompile(r)}
function renderCompile(r){const el=$('#interp');el.hidden=false;$('#runBtn').disabled=r.status!=='ok';
 const label={ok:'<span class="good">실행할 수 있습니다</span>',needs_clarification:'<span class="warn">확인이 필요합니다</span>',capability_gap:'<span class="bad">지원하지 않는 조건이 있습니다</span>'}[r.status]||esc(r.status);
 let h=`<h2>해석 결과: ${label}</h2>`;
 if(r.gaps&&r.gaps.length){h+='<ul>'+r.gaps.map((g,i)=>`<li class="${g.kind==='capability_gap'?'bad':'warn'}">${g.phrase?'<b>'+esc(g.phrase)+'</b>: ':''}${esc(g.reason)}${(g.options||[]).length?'<div class="row">'+g.options.map((o,j)=>`<button class="chip" data-g="${i}" data-o="${j}">${esc(o)}</button>`).join('')+'</div>':''}</li>`).join('')+'</ul>'}
 if(r.interpretation&&r.interpretation.length)h+='<div class="muted">읽은 내용</div><ul>'+r.interpretation.map(x=>`<li><b>${esc(x.phrase)}</b> → ${esc(x.meaning)}</li>`).join('')+'</ul>';
 if(r.assumptions&&r.assumptions.length)h+='<div class="muted">채운 기본값</div><ul>'+r.assumptions.map(a=>`<li>${esc(a)}</li>`).join('')+'</ul>';
 if(r.strategy)h+=`<details><summary>전략 JSON (지문 ${esc(r.strategy_fingerprint.slice(0,12))})</summary><pre>${esc(JSON.stringify(r.strategy,null,2))}</pre></details>`;
 el.innerHTML=h;el.querySelectorAll('button[data-g]').forEach(b=>b.onclick=()=>{const g=r.gaps[+b.dataset.g];applyOption(g.phrase,g.options[+b.dataset.o])})}
async function run(){const text=$('#text').value.trim();const [s,r]=await api('/api/run',{text});
 if(s===202){watch(r.run_id)}else if(r.compile){renderCompile(r.compile)}else{$('#busy').textContent=r.message||r.error}}
function pct(v){const x=parseFloat(v);return isFinite(x)?(x*100).toFixed(2)+'%':esc(v)}
function num(v){const x=parseFloat(v);return isFinite(x)?x.toFixed(2):esc(v)}
async function watch(id){clearInterval(poll);$('#runBtn').disabled=true;$('#busy').textContent='실행 중…';const tick=async()=>{const [s,r]=await api('/api/runs/'+id);renderRun(r);if(r.state==='finished'){clearInterval(poll);$('#busy').textContent='';$('#runBtn').disabled=!(compiled&&compiled.status==='ok');loadRuns()}};poll=setInterval(tick,2000);tick()}
function renderRun(r){const el=$('#result');el.hidden=false;const st=r.run_status||{};
 let h=`<h2>실행 결과 <span class="muted">${esc(r.run_id)}</span></h2><div class="muted">${esc(r.request)}</div>`;
 if(r.state==='running')h+='<p>실행 중입니다. 데이터 양에 따라 시간이 걸립니다.</p>';
 else if(st.status==='ok')h+=`<p class="good">완료 (${st.report_ready?'표준 보고서 생성':'NAV만 생성'})</p>`;
 else h+=`<p class="bad">${esc({data_gap:'자료가 부족해 실행하지 않았습니다',capability_gap:'지원하지 않는 조건입니다',failed:'실행 중 멈췄습니다'}[st.status]||'실패')}: ${esc(st.error&&st.error.message)}</p>`;
 if((r.skipped_final_signal_dates||[]).length)h+=`<p class="muted">기간 마지막 신호 ${r.skipped_final_signal_dates.join(', ')}는 기간 안에 체결할 수 없어 실행하지 않았습니다.</p>`;
 if(r.metrics&&r.metrics.length){h+='<table><tr><th>시리즈</th><th>CAGR</th><th>누적수익률</th><th>MDD</th><th>Sharpe</th><th>최종배수</th><th>기간</th></tr>'+r.metrics.map(m=>`<tr><td>${esc(m['전략'])}</td><td>${pct(m.CAGR)}</td><td>${pct(m['누적수익률'])}</td><td>${pct(m.MDD)}</td><td>${num(m.Sharpe)}</td><td>${num(m['최종배수'])}</td><td>${esc(m.actual_start)}~${esc(m.actual_end)}</td></tr>`).join('')+'</table>'}
 if(r.report_url)h+=`<p><a href="${esc(r.report_url)}" target="_blank">그래프가 있는 전체 보고서 열기</a></p>`;
 if(r.assumptions&&r.assumptions.length)h+='<details><summary>이 실행에 쓴 기본값</summary><ul>'+r.assumptions.map(a=>`<li>${esc(a)}</li>`).join('')+'</ul></details>';
 if(r.log_tail)h+=`<details><summary>실행 기록</summary><pre>${esc(r.log_tail)}</pre></details>`;el.innerHTML=h}
async function loadRuns(){const [s,r]=await api('/api/runs');const el=$('#runs');if(!r.runs.length){el.textContent='없음';return}
 el.innerHTML='<ul>'+r.runs.map(x=>`<li><a href="#" data-id="${esc(x.run_id)}">${esc(x.request)}</a> <span class="muted">${esc(x.state==='running'?'실행 중':(x.status||'?'))}</span></li>`).join('')+'</ul>';
 el.querySelectorAll('a[data-id]').forEach(a=>a.onclick=e=>{e.preventDefault();watch(a.dataset.id)});if(r.active_run)watch(r.active_run)}
function addFactor(){const d=document.createElement('div');d.className='row';d.innerHTML=`<select class="fTerm">${options.map((o,i)=>`<option value="${i}">${esc(o.term)}</option>`).join('')}</select><select class="fDir"><option>낮은</option><option>높은</option></select><button class="chip">빼기</button>`;
 const sync=()=>{d.querySelector('.fDir').disabled=!!options[+d.querySelector('.fTerm').value].fixed_direction};d.querySelector('.fTerm').onchange=sync;d.querySelector('button').onclick=()=>d.remove();$('#bFactors').append(d);sync()}
function makeSentence(){const parts=[];if($('#bMarket').value)parts.push($('#bMarket').value+'에서');
 const fs=[...document.querySelectorAll('#bFactors .row')].map(r=>{const o=options[+r.querySelector('.fTerm').value];return o.fixed_direction?o.term:o.term+' '+r.querySelector('.fDir').value});
 parts.push(fs.join(', '));parts.push($('#bN').value+'종목');parts.push($('#bReb').value);parts.push($('#bStart').value+'~'+$('#bEnd').value);
 if($('#bBench').value)parts.push($('#bBench').value+' 대비');$('#text').value=parts.filter(Boolean).join(' ');compile()}
$('#compileBtn').onclick=compile;$('#runBtn').onclick=run;$('#bAdd').onclick=addFactor;$('#bMake').onclick=makeSentence;
api('/api/options').then(([s,r])=>{options=r.factors;addFactor()});loadRuns();
</script></body></html>
"""

if __name__ == "__main__":
    raise SystemExit(main())
