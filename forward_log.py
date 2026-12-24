"""
向前紀錄（forward_log.jsonl）的命令列工具。說明見 services/forward_log.py。

    python3 forward_log.py record      # 跑一次全市場掃描，記下五個策略當下的前 10 名（約 3～5 分鐘）
    python3 forward_log.py evaluate    # 每季跑：抓到期的價格，和同池等權、0050 比，寫 forward_eval.json
    python3 forward_log.py status      # 記了幾筆、最近一筆、各持有期到期了幾個
    python3 forward_log.py --verify    # 雜湊鏈，以及已提交的部分沒被改寫

選股頁每做一次全市場掃描也會自動記一筆（同一天只有最早那筆會被評估）。
建議固定每週收盤後跑一次 record，讓訊號日平均散開。
"""

import argparse
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

from services import forward_log as fl
from services import trial_ledger as tl

ROOT = Path(__file__).resolve().parent


def cmd_record(args):
    from services.universe import scan_universe
    from services.limit_up import get_limit_up_stocks, merge_today
    rows, _snap, frames = scan_universe(min_turnover=fl.PROTOCOL["min_turnover"])
    note = []
    try:
        merge_today(rows, get_limit_up_stocks(top_n=30))
    except Exception as exc:
        note.append(f"今日漲停清單取不到（{exc}）")
    try:
        from services.market import get_market_regime
        adj = get_market_regime().get("threshold_adj", 0)
    except Exception as exc:
        adj = 0
        note.append(f"大盤環境取不到，綜合評分門檻不調整（{exc}）")
    e = fl.record(rows, fl.data_date_of(frames), source="cli", regime_adj=adj)
    print(f"已記入向前紀錄第 {e['seq']} 筆：掃描 {e['n_scanned']} 檔、股票池 {len(e['pool'])} 檔、"
          f"資料日期 {e['data_date']}（{fl.log_path().name}）")
    for k, picks in e["picks"].items():
        print(f"  {k:<11} " + " ".join(p["code"] for p in picks))
    for n in note:
        print(f"⚠️ {n}", file=sys.stderr)


def _fetch(codes, start):
    """yfinance 日線（還原權值），{代號: DataFrame(Open, Close, Volume)}。"""
    import yfinance as yf
    from services.stock_data import _is_otc
    out = {}
    codes = sorted(set(codes))
    for i in range(0, len(codes), 120):
        part = codes[i:i + 120]
        tickers = {c: c + (".TWO" if _is_otc(c) else ".TW") for c in part}
        data = yf.download(list(tickers.values()), start=start, auto_adjust=True, progress=False,
                           threads=True, group_by="ticker")
        if data is None or data.empty:
            continue
        for c, tk in tickers.items():
            try:
                d = data[tk][["Open", "Close", "Volume"]].dropna(how="all")
            except Exception:
                continue
            if len(d):
                d.index = d.index.tz_localize(None) if d.index.tz is not None else d.index
                out[c] = d
    return out


def cmd_evaluate(args):
    entries = fl.load()
    if not entries:
        print("向前紀錄還是空的。先跑 `python3 forward_log.py record`。")
        return
    first = min(e["ts"][:10] for e in entries)
    start = (date.fromisoformat(first) - timedelta(days=10)).isoformat()
    codes = {c for e in entries for c in e["pool"]}
    codes |= {p["code"] for e in entries for ps in e["picks"].values() for p in ps}
    print(f"下載 {len(codes)} 檔與 0050 自 {start} 起的日線…", file=sys.stderr)
    prices = _fetch(codes | {"0050"}, start)
    bt = json.loads((ROOT / "strategy_comparison.json").read_text(encoding="utf-8"))
    res = fl.evaluate(entries, fl.market_data(prices), bt)
    res["generated"] = date.today().isoformat()
    res["prices_missing"] = sorted(codes - set(prices))
    out = Path(os.environ.get("FORWARD_EVAL") or (ROOT / fl.EVAL_NAME))   # 測試用環境變數指到別處
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(report(res))
    cells = [tl.cell("forward", f"{s['strategy']}|{s['benchmark']}", s["horizon"], t=s["t"], n=s["n"],
                     estimate=s["mean"])
             for s in res["stats"].values() if s["n"]]
    tl.record_quietly("forward_log.py evaluate", cells, config={"protocol": res["protocol"]},
                      argv=sys.argv[1:], outputs=[out], note="向前紀錄的每季評估（不重疊期間）")


def report(res):
    lines = [f"向前紀錄評估（協定 v{res['protocol']['version']}，價格到 {res['calendar_last']}）：",
             f"  {res['n_records']} 筆紀錄、{res['n_signal_dates']} 個訊號日"]
    p = res.get("primary") or {}
    lines.append("")
    lines.append("主要判斷：趨勢結構分前 10 名，持有 60 日，對同池等權")
    if not p.get("n"):
        lines.append(f"  還沒有到期的 60 日期間（已到期 {p.get('matured', 0)} 筆）。")
    else:
        lines.append(f"  不重疊期間 {p['n']} 個，平均超額 {p['mean']:+.2f}%"
                     + (f"（t {p['t']:+.2f}）" if p.get("t") is not None else ""))
        if p.get("alarm") is None:
            lines.append(f"  期數不足 {fl.PROTOCOL['alarm']['min_periods']} 個，還不做判斷。")
        elif p["alarm"]:
            lines.append(f"  ⚠️ 低於示警線 {p['alarm_bound']:+.2f}%：實際明顯比回測（{p['bt_mean']:+.2f}%）差。")
        else:
            lines.append(f"  沒有低於示警線 {p['alarm_bound']:+.2f}%（回測平均 {p['bt_mean']:+.2f}%）。")
    if p.get("periods_needed"):
        lines.append(f"  要證明平均大於 0，大約需要 {p['periods_needed']} 個不重疊期間；"
                     "這份紀錄主要用來及早發現「明顯比回測差」。")
    lines.append("")
    lines.append("其他（參考，沒有校正多重比較）：")
    for s in res["stats"].values():
        if s["n"] and s is not p:
            lines.append(f"  {s['strategy']:<11} {s['horizon']:>2} 日 對{s['benchmark']:<4} "
                         f"{s['n']:>3} 期 平均 {s['mean']:+.2f}%"
                         + ("  ⚠️示警" if s.get("alarm") else ""))
    if res.get("prices_missing"):
        lines.append(f"\n⚠️ 下載不到價格：{len(res['prices_missing'])} 檔（下市或代號變更），算報酬時不計。")
    return "\n".join(lines)


def cmd_status(args):
    entries = fl.load()
    ok, problems = tl.verify(fl.log_path())
    print(f"向前紀錄：{len(entries)} 筆、{len(fl.signal_dates(entries))} 個訊號日"
          + ("" if ok else f"；⚠️ 雜湊鏈有 {len(problems)} 個問題"))
    if entries:
        e = entries[-1]
        print(f"最近一筆：{e['ts']}（{e['source']}，資料日期 {e['data_date']}）")
    old = [e for e in entries if e.get("protocol", {}).get("id") != fl.protocol_id()]
    if old:
        print(f"其中 {len(old)} 筆是別的協定版本記的，評估時不算進這一版。")


def cmd_verify(args):
    ok, problems = tl.verify(fl.log_path())
    hist = tl.history_problems(ROOT, name=fl.LOG_NAME)
    for p in problems + hist:
        print(f"⚠️ {p}")
    if ok and not hist:
        print("✅ 向前紀錄完整")
    sys.exit(0 if ok and not hist else 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", choices=["record", "evaluate", "status"], default="status")
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()
    if args.verify:
        return cmd_verify(args)
    {"record": cmd_record, "evaluate": cmd_evaluate, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    main()
