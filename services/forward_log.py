"""
向前紀錄（第 10 步）—— 把 App 當下選出的股票記下來，之後用真的走勢來評估。

## 為什麼要有

前 9 步的實證全部是拿過去的資料回頭量的。方法再小心，研究者都已經看過那段歷史：
規格是看著結果挑的、門檻是看著結果訂的。唯一不受這件事影響的證據，是**選股當下就記下來、
之後才知道結果**的紀錄。

## 這份紀錄能回答什麼、不能回答什麼

回測裡趨勢結構分持有 60 個交易日的超額平均 +2.8%，但每一期的起伏大約 ±14%（標準差）
（`backtest_sigma()`）。要用向前資料證明「平均真的大於 0」，
需要約 160 個不重疊的 60 日期間 —— 四十年。所以：
  · 它**不能**在合理的時間內證明策略有效；
  · 它**能**及早發現「實際明顯比回測差」：資料或程式在實盤環境下壞掉、或回測高估得很嚴重。
評估的主要判斷就是這一條（`PROTOCOL["alarm"]`），事先寫好，不看結果再改。

## 做法

  · `forward_log.jsonl`（專案根目錄，進版控）：每次全市場掃描記一筆 —— 時間、資料日期、
    股票池（套用協定的流動性門檻與排除上櫃之後的全部代號）、五個策略各自的前 N 名與分數、
    程式版本。雜湊鏈與試驗紀錄簿同一個實作（`trial_ledger.append_entry`／`verify`），
    已提交的部分由 git 保護（check_consistency 第 5 項）。
  · 選股用的是**協定固定的條件**（`PROTOCOL`），不是使用者當下在畫面上選的門檻：
    流動性 0.5 億、排除上櫃、不加體質與估值門檻、前 10 名 —— 與 strategy_comparison 的量法一致。
    選股本身走 App 同一套程式（`universe.view_filter`、`limit_up.merge_today`、`strategies.select`）。
  · 選的是**掃描那一輪**的結果，還沒有深度分析（新聞、目標價）。趨勢結構分、族群、漲停、
    相對同業本益比都不受影響；逆勢潛伏的潛力分在深度分析後會補上目標價，畫面上的名單可能差一兩檔。
  · 評估（`evaluate()`）：訊號日＝掃描那天（不是交易日就往前取最後一個交易日），
    **之後第一個交易日開盤買、第 h 個交易日之後的開盤賣**，停牌就順延到之後第一個有成交的日子。
    報酬直接呼叫回測引擎的 `ResearchData.forward_returns`（next_open、大盤日曆），不另寫一份。
    盤中掃描用到的是當天還沒收完的 K 棒，但買進在隔天，所以沒有前視。
    等權、不計成本，基準是同一批股票池等權與 0050。
  · 同一個訊號日掃了好幾次只取最早一筆；統計檢定只用不重疊的期間（訊號日相隔至少 h 個交易日）。
"""

import hashlib
import json
import math
import os
import sys
from datetime import datetime, date
from pathlib import Path

import numpy as np

from services import trial_ledger as tl

ROOT = Path(__file__).resolve().parent.parent
LOG_NAME = "forward_log.jsonl"
EVAL_NAME = "forward_eval.json"
MIN_SCANNED = 500          # 掃描少於這麼多檔就當成半套資料，不記（證交所或 Yahoo 只回了一部分）

# ── 協定：事先寫好、不看結果再改。要改就升 version（之後的紀錄用新協定，舊紀錄照舊協定評估）──
PROTOCOL = {
    "version": 1,
    "registered": "2026-12-24",
    "strategies": ["trend", "sectorhot", "limitup", "lowpe", "contrarian"],
    "topn": 10,
    "min_turnover": 5e7,            # 0.5 億（選股頁預設的流動性門檻）
    "exclude_otc": True,            # 選股頁預設；回測也只有上市
    "health_bar": None,
    "pe_bar": None,
    "horizons": [20, 40, 60],
    "entry": "訊號日之後第一個交易日開盤；停牌順延",
    "exit": "訊號日之後第 h 個交易日的下一個交易日開盤；停牌順延",
    "weights": "等權、不計成本",
    "benchmarks": ["pool", "0050"],
    "primary": {"strategy": "trend", "horizon": 60, "benchmark": "pool"},
    "alarm": {
        # 主要判斷：不重疊期間的平均超額，低於「回測平均 − 1.645 × 回測標準差 ÷ √期數」
        # （回測說得對的話，只有 5% 機會這麼差）就示警：實際明顯比回測差。
        "rule": "mean < bt_mean - z * bt_sigma / sqrt(n)",
        "z": 1.645,
        "min_periods": 2,
    },
}


def protocol_id(protocol=None):
    p = protocol or PROTOCOL
    return hashlib.sha256(tl._canon(p).encode("utf-8")).hexdigest()[:12]


def log_path():
    """紀錄位置。測試用環境變數 FORWARD_LOG 指到別處，不要碰到專案的那一份。"""
    return Path(os.environ.get("FORWARD_LOG") or (ROOT / LOG_NAME))


def _num(x, nd=2):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, nd) if math.isfinite(x) else None


# ════════════════════════════════════════════════════════════════════════
# 記
# ════════════════════════════════════════════════════════════════════════

def picks_from_rows(rows, regime_adj=0, protocol=None):
    """
    全市場掃描的 rows（已疊上今日漲停）→ (股票池代號, {策略: [前 N 名]})。
    條件一律取協定的，不看使用者在畫面上選了什麼。
    """
    from services.strategies import get as get_strategy, select
    from services.recommendation import buy_threshold
    from services.scoring import BUY_BAR
    from services.universe import view_filter
    p = protocol or PROTOCOL
    pool = view_filter(rows, p["min_turnover"], p["exclude_otc"])
    ctx = {"buy_bar": buy_threshold(regime_adj), "trend_bar": BUY_BAR,
           "health_bar": p["health_bar"], "pe_bar": p["pe_bar"]}
    out = {}
    for key in p["strategies"]:
        sdef = get_strategy(key)
        view = select(sdef, pool, ctx)[: p["topn"]]
        out[key] = [{"code": r["stock_id"], "rank": i,
                     "metric": _num(sdef["metric"](r)),
                     "trend_score": _num(r.get("trend_score")),
                     "exchange": r.get("exchange")}
                    for i, r in enumerate(view, 1)]
    return sorted(r["stock_id"] for r in pool), out


def data_date_of(frames):
    """這次掃描用到的最後一根 K 棒的日期（各股取最大）。"""
    last = [df.index[-1] for df in (frames or {}).values() if df is not None and len(df)]
    return str(max(last).date()) if last else None


def build_entry(rows, data_date, source, regime_adj=0, scanned_at=None, protocol=None):
    if len(rows) < MIN_SCANNED:
        raise ValueError(f"這次掃描只有 {len(rows)} 檔（少於 {MIN_SCANNED}），"
                         "像是只拿到一部分資料，不記。")
    if not data_date:
        raise ValueError("算不出資料日期（掃描沒有回傳日線），不記。")
    p = protocol or PROTOCOL
    pool, picks = picks_from_rows(rows, regime_adj, p)
    ts = scanned_at or datetime.now().astimezone()
    return {
        "v": 1,
        "kind": "forward_picks",
        "ts": ts.isoformat(timespec="seconds"),
        "source": source,
        "protocol": {"version": p["version"], "id": protocol_id(p)},
        "data_date": data_date,
        "regime_adj": regime_adj,
        "git": tl._git_state(),
        "n_scanned": len(rows),
        "pool": pool,
        "picks": picks,
    }


def record(rows, data_date, source, regime_adj=0, scanned_at=None, path=None):
    return tl.append_entry(build_entry(rows, data_date, source, regime_adj, scanned_at),
                           path or log_path())


def record_quietly(*a, **kw):
    """App 用：記不進去只警告，不影響選股頁。"""
    try:
        return record(*a, **kw)
    except Exception as exc:
        print(f"⚠️ 向前紀錄沒有寫入：{exc}", file=sys.stderr)
        return None


def record_now(source="cli", path=None):
    """
    自己跑一次全市場掃描再記一筆 —— 命令列 `forward_log.py record` 與選股頁的「📮 現在記一筆」按鈕共用。
    掃描走 scan_universe（有硬碟快取，一小時內再按很快）。回傳 (entry, 注意事項)。
    """
    from services.universe import scan_universe
    from services.limit_up import get_limit_up_stocks, merge_today
    rows, _snap, frames = scan_universe(min_turnover=PROTOCOL["min_turnover"])
    notes = []
    try:
        merge_today(rows, get_limit_up_stocks(top_n=30))
    except Exception as exc:
        notes.append(f"今日漲停清單取不到（{exc}）")
    try:
        from services.market import get_market_regime
        adj = (get_market_regime() or {}).get("threshold_adj", 0)
    except Exception as exc:
        adj = 0
        notes.append(f"大盤環境取不到，綜合評分門檻不調整（{exc}）")
    return record(rows, data_date_of(frames), source=source, regime_adj=adj, path=path), notes


def status(entries=None, today=None):
    """
    給畫面用：{n, signal_dates, last_ts, days_since, today_done}。
    today_done＝今天已經記過（同一天再記不會被評估，所以按鈕不必再出現）。
    """
    entries = load() if entries is None else entries
    today = today or date.today()
    if not entries:
        return {"n": 0, "signal_dates": 0, "last_ts": None, "days_since": None, "today_done": False}
    last = max(e["ts"] for e in entries)
    last_day = date.fromisoformat(last[:10])
    return {"n": len(entries), "signal_dates": len(signal_dates(entries)), "last_ts": last,
            "days_since": (today - last_day).days, "today_done": last_day == today}


# ════════════════════════════════════════════════════════════════════════
# 評估
# ════════════════════════════════════════════════════════════════════════

def load(path=None):
    return [e for e in tl.load(path or log_path()) if e.get("kind") == "forward_picks"]


def signal_dates(entries):
    """
    同一個訊號日只留最早一筆。訊號日＝掃描的日曆日（盤中掃描也一樣：用的是當天還沒收完的 K 棒，
    買進在隔天）。回傳 [(掃描日期 str, entry)]，依日期排序。
    """
    best = {}
    for e in entries:
        d = e["ts"][:10]
        if d not in best or e["ts"] < best[d]["ts"]:
            best[d] = e
    return sorted(best.items())


def market_data(prices):
    """{代號: DataFrame(Open, Close, Volume；DatetimeIndex)} → 回測引擎的 ResearchData（不算指標）。"""
    from services.backtest_engine import ResearchData
    return ResearchData(prices)


def signal_index(data, day):
    """day（YYYY-MM-DD）當天或之前最後一個交易日在 data.common 的位置。"""
    import pandas as pd
    return int(data.common.searchsorted(pd.Timestamp(day), side="right")) - 1


def holding_return(data, code, si, h):
    """
    訊號日在 data.common 第 si 天，持有 h 日的報酬 %。**直接呼叫回測引擎的 `forward_returns`**
    （next_open、大盤日曆：之後第一個沒停牌的交易日開盤買，第 si+h 天之後第一個沒停牌的開盤賣；
    開盤缺值用收盤；之後沒有成交用最後收盤）—— 向前與回測是同一個定義、同一份程式。
    出場那天還沒到（資料最後一天沒超過第 si+h 天）回 None，不拿最後收盤頂替。
    """
    if si < 0 or si + h + 1 >= len(data.common) or code not in data.enriched:
        return None
    r = data.forward_returns({"stock_id": code}, si, [h], execution="next_open", calendar="market")
    return None if r is None else r[h]


def eval_entry(entry, data, horizons, bench="0050"):
    """
    一筆紀錄 → {h: {strategy: {ret, n, missing}, "pool": {...}, "0050": {...}, signal_date}}；
    還沒到期的 h 不出現。data 是 `market_data()`，含 bench。
    """
    si = signal_index(data, entry["ts"][:10])
    out = {}
    for h in horizons:
        if si < 0 or si + h + 1 >= len(data.common):
            continue

        def basket(codes):
            rs = [holding_return(data, c, si, h) for c in codes]
            got = [r for r in rs if r is not None]
            return {"ret": float(np.mean(got)) if got else None, "n": len(got),
                    "missing": len(rs) - len(got)}

        row = {"pool": basket(entry["pool"]),
               bench: {"ret": holding_return(data, bench, si, h)}}
        for k, picks in entry["picks"].items():
            row[k] = basket([p["code"] for p in picks])
        row["signal_date"] = str(data.common[si].date())
        out[h] = row
    return out


def nonoverlap_chain(signal_idx, h):
    """依序挑訊號日，相鄰兩個至少隔 h 個交易日（從第一筆開始的貪婪鏈）。回傳被挑中的位置。"""
    chosen, last = [], None
    for i, si in enumerate(signal_idx):
        if last is None or si - last >= h:
            chosen.append(i)
            last = si
    return chosen


def backtest_sigma(cell, h):
    """
    回測裡持有 h 日的超額，一期（不重疊）的標準差估計。cell 是 strategy_comparison.json 的
    strategies[k]["h{h}"]。

    全期平均的標準誤是 |平均| ÷ |t|（Newey-West）；第 2 步量過 Newey-West 在重疊視窗下會低估標準誤，
    t 的 5% 門檻是 t_crit 而不是 1.96，所以標準誤乘上 t_crit ÷ 1.96 校正。再乘 √(期數 ÷ h) 換成一期的標準差
    （期數 ÷ h ≈ 不重疊的期數）。趨勢分 60 日：14.0%；用不重疊子樣本 t 中位數反推是 15.0%，一致。
    ⚠️ 不要改用「平均 × √n ÷ 不重疊 t 中位數」：中位數那組子樣本的平均不是全期平均，
       t 中位數接近 0 時（漲停動能 60 日 0.02）會推出 268% 這種數字。
    算不出（t 為 0、缺欄位）回 None。
    """
    if not cell:
        return None
    m, t, tc, n = cell.get("excess"), cell.get("t"), cell.get("t_crit"), cell.get("periods")
    if m is None or not t or not tc or not n:
        return None
    return abs(m) / abs(t) * (tc / 1.96) * math.sqrt(n / h)


def summarize(series, bt_cell, h, alarm=None):
    """
    不重疊期間的超額 → 平均、t、與回測的比較。series 是 % 的 list。
    alarm：實際平均低於「回測平均 − z × 回測標準差 ÷ √n」就是 True（n 不足 min_periods 回 None）。
    """
    a = alarm or PROTOCOL["alarm"]
    xs = [x for x in series if x is not None]
    n = len(xs)
    res = {"n": n, "mean": _num(np.mean(xs)) if xs else None, "t": None,
           "bt_mean": None, "bt_sigma": None, "alarm_bound": None, "alarm": None,
           "periods_needed": None}
    if n >= 2:
        sd = float(np.std(xs, ddof=1))
        res["t"] = _num(np.mean(xs) / (sd / math.sqrt(n))) if sd > 0 else None
    if bt_cell:
        mu, sig = bt_cell.get("excess"), backtest_sigma(bt_cell, h)
        res["bt_mean"], res["bt_sigma"] = _num(mu), _num(sig)
        if mu is not None and sig:
            # 回測平均若是真的，要多少個不重疊期間才有八成機會看到「顯著大於 0」（單尾 5%）
            res["periods_needed"] = int(math.ceil(((1.645 + 0.842) * sig / mu) ** 2)) if mu > 0 else None
            if n >= a["min_periods"]:
                bound = mu - a["z"] * sig / math.sqrt(n)
                res["alarm_bound"] = _num(bound)
                res["alarm"] = bool(np.mean(xs) < bound)
    return res


def evaluate(entries, data, bt=None, protocol=None, bench="0050"):
    """
    全部紀錄 → 評估結果 dict。data：`market_data(prices)`；bt：strategy_comparison.json（回測平均與標準差）。
    逐筆結果全部留著（`records`），統計只用不重疊的期間。
    """
    p = protocol or PROTOCOL
    pid = protocol_id(p)
    # 只評估這一版協定記的紀錄：協定改了，選股條件或判斷就不同，混在一起算不出意義
    other = [e for e in entries if (e.get("protocol") or {}).get("id") != pid]
    entries = [e for e in entries if (e.get("protocol") or {}).get("id") == pid]
    rows = []
    for day, e in signal_dates(entries):
        rows.append({"scan_date": day, "ts": e["ts"], "seq": e.get("seq"),
                     "protocol": e.get("protocol"),
                     "results": eval_entry(e, data, p["horizons"], bench)})
    stats = {}
    for h in p["horizons"]:
        done = [r for r in rows if h in r["results"]]
        idx = [signal_index(data, r["scan_date"]) for r in done]
        chain = [done[i] for i in nonoverlap_chain(idx, h)]
        for k in p["strategies"]:
            bt_cell = (((bt or {}).get("strategies") or {}).get(k) or {}).get(f"h{h}")
            for bname in ("pool", bench):
                xs = []
                for r in chain:
                    res = r["results"][h]
                    s, b = (res.get(k) or {}).get("ret"), (res.get(bname) or {}).get("ret")
                    xs.append(s - b if s is not None and b is not None else None)
                # 回測的不重疊標準差只有對同池等權的；對 0050 只報實際數字、不做回測比較
                ref = bt_cell if bname == "pool" else None
                stats[f"{k}|h{h}|{bname}"] = dict(summarize(xs, ref, h, p["alarm"]),
                                                  strategy=k, horizon=h, benchmark=bname,
                                                  matured=len(done))
    prim = p["primary"]
    return {
        "protocol": {"version": p["version"], "id": protocol_id(p)},
        "calendar_last": str(data.common[-1].date()) if len(data.common) else None,
        "n_records": len(entries),
        "n_other_protocol": len(other),
        "n_signal_dates": len(rows),
        "primary": stats.get(f"{prim['strategy']}|h{prim['horizon']}|{prim['benchmark']}"),
        "stats": stats,
        "records": rows,
    }
