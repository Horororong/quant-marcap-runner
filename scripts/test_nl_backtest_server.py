from __future__ import annotations

"""Local web screen: compile/run API, one-run-at-a-time, and file-serving boundaries."""

from pathlib import Path
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, (ROOT / "scripts").as_posix())

import nl_backtest_server as srv  # noqa: E402

GOOD = "코스닥에서 PBR 낮은 20종목, 2015년부터 2024년까지 4월과 10월에 리밸런싱, 코스피 대비"


def request(base: str, path: str, body: dict | None = None) -> tuple[int, dict | str]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw, code, ctype = resp.read(), resp.status, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        raw, code, ctype = exc.read(), exc.code, exc.headers.get("Content-Type", "")
    text = raw.decode("utf-8")
    return code, (json.loads(text) if "json" in ctype else text)


def main() -> None:
    release = threading.Event()
    calls: list[tuple[Path, Path, Path]] = []

    def fake_runner(strategy: Path, periods: Path, output_dir: Path, log: Path) -> int:
        calls.append((strategy, periods, output_dir))
        assert json.loads(strategy.read_text(encoding="utf-8"))["strategy_id"].startswith("nl-")
        assert json.loads(periods.read_text(encoding="utf-8")) == srv.REPORT_PERIODS
        release.wait(10)
        (output_dir / "report").mkdir(parents=True)
        (output_dir / "run_status.json").write_text(json.dumps(
            {"status": "ok", "phase": "complete", "nav_ready": True, "report_ready": True}), encoding="utf-8")
        (output_dir / "preflight.json").write_text(json.dumps(
            {"signal_dates": ["2015-04-30"], "skipped_final_signal_dates": []}), encoding="utf-8")
        (output_dir / "report" / "metrics_CURRENT.csv").write_text(
            "period,전략,CAGR,누적수익률,MDD,Sharpe,최종배수,actual_start,actual_end\n"
            "longest,NAV_Gross,0.1,0.5,-0.2,0.8,1.5,2015-01-02,2024-12-30\n", encoding="utf-8")
        (output_dir / "report" / "report_CURRENT.html").write_text("<html>report</html>", encoding="utf-8")
        log.write_text("done\n", encoding="utf-8")
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        app = srv.App(runs_dir=Path(tmp) / "runs", runner=fake_runner)
        server = srv.make_server(app, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            code, page = request(base, "/")
            assert code == 200 and "자연어 백테스트" in page
            code, opts = request(base, "/api/options")
            assert code == 200 and any(o["term"] == "주가순자산비율" or o["term"] == "PBR" for o in opts["factors"])

            code, r = request(base, "/api/compile", {"text": GOOD})
            assert code == 200 and r["status"] == "ok" and r["strategy"]["universe"]["markets"] == ["KOSDAQ"]
            code, r = request(base, "/api/compile", {"text": "PER 낮은 20개"})
            assert code == 200 and r["status"] == "needs_clarification"
            assert request(base, "/api/compile", {"text": ""})[0] == 400
            assert request(base, "/api/compile", {"nope": 1})[0] == 400

            # A request that is not ready never starts a run.
            code, r = request(base, "/api/run", {"text": "PBR 낮은 20개 손절"})
            assert code == 422 and r["compile"]["status"] == "capability_gap" and not calls

            code, r = request(base, "/api/run", {"text": GOOD})
            assert code == 202, r
            run_id = r["run_id"]
            assert srv.RUN_ID_RE.match(run_id)
            # Only one backtest at a time.
            code, busy = request(base, "/api/run", {"text": GOOD})
            assert code == 409 and busy["active_run"] == run_id
            code, info = request(base, f"/api/runs/{run_id}")
            assert info["state"] == "running"

            release.set()
            for _ in range(100):
                code, info = request(base, f"/api/runs/{run_id}")
                if info["state"] == "finished":
                    break
                time.sleep(0.05)
            assert info["state"] == "finished" and info["exit_code"] == 0
            assert info["run_status"]["status"] == "ok"
            assert info["metrics"][0]["CAGR"] == "0.1"
            assert info["report_url"] == f"/runs/{run_id}/run/report/report_CURRENT.html"
            assert any("초기 자금" in a for a in info["assumptions"])
            code, html = request(base, info["report_url"])
            assert code == 200 and html == "<html>report</html>"

            code, runs = request(base, "/api/runs")
            assert runs["runs"][0]["run_id"] == run_id and runs["active_run"] is None

            # File serving stays inside the run directory and an allow-list of types.
            for bad in (f"/runs/{run_id}/../../etc/passwd", f"/runs/{run_id}/%2e%2e/x.json",
                        "/runs/../runs/x/strategy.json", f"/runs/{run_id}/", "/runs/not-a-run/strategy.json"):
                assert request(base, bad)[0] == 404, bad
            (Path(tmp) / "runs" / run_id / "secret.py").write_text("x", encoding="utf-8")
            assert request(base, f"/runs/{run_id}/secret.py")[0] == 404
            assert request(base, "/api/runs/../../x")[0] == 404
        finally:
            server.shutdown()
            server.server_close()

    try:
        srv.make_server(srv.App(), host="0.0.0.0", port=0)
    except ValueError:
        pass
    else:
        raise AssertionError("server must listen on the local machine only")
    print("NL BACKTEST SERVER TEST: PASS")


if __name__ == "__main__":
    main()
