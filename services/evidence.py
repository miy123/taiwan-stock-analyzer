"""
回測實證資料 —— 讓 App 顯示「這個策略歷史上到底有沒有用」。

資料來源（都在專案根目錄，由研究腳本產生，官方快照 20261113-1826-twse）：
  · strategy_comparison.json —— 五個策略的同場對照（App 的策略定義本身），**策略的實證一律讀這份**
  · trend_score_thresholds.json —— 趨勢結構分的分桶
  · backtest_results.json —— backtest_research 的各模型（official_2005 2005 起每天進場、main_3y 近 3 年；
    畫面預設讀 `primary_run()`），含分盤勢平均（by_regime_1m，只是分組平均、沒有檢定）
  · portfolio_sim.json —— 滾動持倉模擬（換股頻率、出場規則）
結論不寫在這裡：各處的「顯著」一律由 _calibrated() 現算或讀實證檔，現況見 CLAUDE.md 文末各節。
⚠️ 這裡原本寫的「近3年139期 + 近1年39期，兩期間排名一致」是修正前的兩個舊 run（robustness_1y、
   factor_3y），第 8 步已從 backtest_results.json 移除。
"""

import json
import os
import re

from services.backtest_stats import significance

_FILE = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backtest_results.json")
)


# ── 顯著性：一律用校準過的門檻（2026-10-23）────────────────────────────────
# 畫面上的 ✅／⛔／「顯著」都從這裡來。先前各處寫 `abs(t) >= 1.96`，但專案的
# Newey-West t 在重疊視窗下會過度拒絕（179 期、持有 60 日時誤判率 14.9%），
# 正確的門檻依期數、持有天數、換股間隔而定，由 backtest_stats.significance() 模擬算出。
# 實證檔若已存了 t_crit（新版研究腳本會存），就用存的；舊檔就在這裡現算。
_EVERY_RE = re.compile(r"每\s*(\d+)\s*交易日")


def _calibrated(d: dict, t_key: str, hold_days: int, every) -> dict:
    """在一筆統計上補 t_crit／p_value／significant（舊檔存的 1.96 判定一併改掉）。"""
    if not d:
        return d
    d = dict(d)
    if d.get("t_crit") is None:
        if not every:
            # 換股間隔不明就不下判定 —— 猜錯間隔，門檻就跟著錯
            d.update({"t_crit": None, "p_value": None, "significant": False,
                      "every_unknown": True})
        else:
            sig = significance(d.get(t_key), d.get("periods"), hold_days, every)
            d.update({"t_crit": sig["t_crit"], "p_value": sig["p_value"],
                      "significant": sig["significant"]})
    if (d.get("persistence") or {}).get("flag"):
        d["threshold_may_be_low"] = True      # 持有期以外還有自我相關，見 excess_persistence
    return d


def _run_every(run: str):
    """
    backtest_results.json 某個 run 的換股間隔：依序讀 run 的 every、label、method。
    ⚠️ 不讀整份檔案的 meta —— 那是最近一次執行寫的，套到別的 run 上會猜錯。
    都讀不到回 None（該 run 就不下顯著判定）。
    """
    r = load_evidence().get("runs", {}).get(run, {})
    if r.get("every"):
        return int(r["every"])
    for txt in (r.get("label") or "", r.get("method") or ""):
        m = _EVERY_RE.search(str(txt))
        if m:
            return int(m.group(1))
    return None


# ⚠️ 這裡曾有一份「App 策略鍵 → 回測模型名稱」對照表（STRATEGY_TO_MODEL /
# MODEL_TO_STRATEGY）以及依賴它的 model_for / get_stats / regime_stats /
# best_strategies_for_regime。策略整併為 5 個之後它們全部沒有呼叫端，
# 鍵名（momentum / bestproven / sleeper / balanced）也都是已刪除的策略——
# 留著就是第二份會與策略表不一致的對照關係。
# 現在策略自己的實證一律讀 strategy_comparison.json（strategy_stats），策略表的 `evidence_model`
# 只拿來查分盤勢平均（regime_stats_for_model）。
#
# 同時移除了 score_bucket_stats / buy_threshold / load_thresholds：它們讀的是
# `score_thresholds.json`（**舊離散長線分**的分桶表）。分數換成連續趨勢分之後
# 那張表就不是同一個量表，UI 一律改讀 trend_score_thresholds.json
# （trend_bucket_stats / trend_threshold / trend_bucket_rows）。


def load_evidence() -> dict:
    try:
        with open(_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


# backtest_research 的模型實證從哪一次 run 讀：2005 起每天進場（official_2005，5 千多期）優先，
# 沒有才退回近 3 年（main_3y）。⚠️ 第 8 步以前畫面一律讀 main_3y（139 期）：樣本小，幾乎什麼都不顯著，
# 而 2005 起的 run 裡短線分、極短線分、強勢族群的落後股都顯著為負 —— 畫面低估了證據。
PRIMARY_RUNS = ("official_2005", "main_3y")


def primary_run() -> str:
    """畫面預設讀的 backtest_research run（`PRIMARY_RUNS` 裡第一個存在的）。"""
    runs = load_evidence().get("runs", {})
    return next((r for r in PRIMARY_RUNS if r in runs), PRIMARY_RUNS[-1])


def run_desc(run: str = None) -> str:
    """某次 run 的樣本說明（「2005 年起、每天進場、5266 期」）—— 從 run 自己的欄位生成，不要寫死。"""
    run = run or primary_run()
    r = load_evidence().get("runs", {}).get(run) or {}
    if not r:
        return ""
    every = r.get("every") or _run_every(run)
    span = (f"{str(r['start'])[:4]} 年起" if r.get("start")
            else "近 " + str(r.get("label") or "").split(" / ")[0].replace(".0 年", " 年").strip())
    freq = "每天進場" if every == 1 else (f"每 {every} 個交易日換股" if every else "")
    return "、".join(x for x in (span, freq, f"{r.get('periods', '—')} 期") if x)


def get_stats_for_model(model_name, hold_days: int = 20, run: str = None):
    """直接以回測模型名稱查詢；run 沒給就讀 `primary_run()`。"""
    ev = load_evidence()
    if not ev or not model_name:
        return {}
    run = run or primary_run()
    models = ev.get("runs", {}).get(run, {}).get("models", {})
    d = dict(models.get(model_name, {}).get(str(hold_days), {}) or
             models.get(model_name, {}).get(hold_days, {}) or {})
    return _calibrated(d, "t_stat", hold_days, _run_every(run))


# 分盤勢表從哪一次 run 讀：與模型實證同一個順序（全部歷史優先，含 2008 等空頭）
_REGIME_RUNS = PRIMARY_RUNS


def regime_stats_for_model(model_name, app_regime: str = "neutral") -> dict:
    """
    指定模型在目前大盤環境下的歷史超額報酬（持有 1 個月）：
    {excess_return, periods, regime_label, run, rule}。**只是分組平均，沒有檢定**，畫面不能把它當成實證判定。

    ⚠️ 第 8 步以前這裡讀 main_3y 的 by_regime_1m，那一塊是從舊檔沿用的 179 期舊表（期數比 main_3y 還多），
       backtest_research 每次都重算卻沒有寫回。現在讀這一次算的；run 沒有分盤勢表就回 {}。
    """
    ev = load_evidence()
    if not ev or not model_name:
        return {}
    # 大盤環境判讀失敗（unknown）就不給數字：不能拿「震盪」的平均假裝是目前環境
    bucket = _REGIME_MAP.get(app_regime)
    if not bucket:
        return {}
    for run in _REGIME_RUNS:
        r = ev.get("runs", {}).get(run) or {}
        d = ((r.get("by_regime_1m") or {}).get(model_name) or {}).get(bucket)
        if d:
            return dict(d, regime_label=bucket, run=run, rule=r.get("by_regime_rule"))
    return {}


def verdict(stats: dict) -> dict:
    """Turn raw stats into a display verdict."""
    if not stats:
        return {"label": "未回測", "color": "#78909c", "icon": "❔",
                "note": "此策略尚未納入回測驗證"}
    exc = stats.get("excess_return", 0)
    sig = stats.get("significant", False)
    if exc > 0 and sig:
        return {"label": "實證有效", "color": "#4caf50", "icon": "✅",
                "note": "歷史超額報酬顯著為正"}
    if exc < 0 and sig:
        return {"label": "實證為負", "color": "#f44336", "icon": "⛔",
                "note": "歷史上顯著輸給『隨便買』，請謹慎"}
    if exc > 0:
        return {"label": "略優但不顯著", "color": "#a9e34b", "icon": "➕",
                "note": "超額報酬為正但統計上與運氣難以區分"}
    return {"label": "無明顯優勢", "color": "#ff9800", "icon": "➖",
            "note": "超額報酬為負或接近零"}


def all_model_rows(hold_days: int = 20, run: str = None) -> list:
    """Every backtested model at a holding period, best excess first（run 沒給就讀 `primary_run()`）。"""
    ev = load_evidence()
    run = run or primary_run()
    models = ev.get("runs", {}).get(run, {}).get("models", {})
    every = _run_every(run)
    rows = []
    for name, hz in models.items():
        d = hz.get(str(hold_days)) or hz.get(hold_days)
        if d:
            rows.append({"name": name, **_calibrated(d, "t_stat", hold_days, every)})
    rows.sort(key=lambda r: -r["excess_return"])
    return rows


def benchmark_return(hold_days: int = 20, run: str = None):
    ev = load_evidence()
    b = ev.get("runs", {}).get(run or primary_run(), {}).get("benchmark_return", {})
    return b.get(str(hold_days), b.get(hold_days))


def meta() -> dict:
    return load_evidence().get("meta", {})


# ── 分大盤環境 ──────────────────────────────────────────────────────────────
# 分盤勢的數字由 backtest_research.py 每次重算、寫在各 run 的 by_regime_1m（只是分組平均，沒有檢定）。
# ⚠️ 這裡原本寫著「5年179期的分環境檢驗…動能類多頭 +3.95%…低基期類空頭 +2.23%」等結論，
#    那是修正前的舊表；不要再把數字寫在註解或畫面上，一律讀實證檔。

# App 大盤 regime → 回測環境分類
_REGIME_MAP = {
    "bull": "多頭", "mild_bull": "多頭",
    "neutral": "震盪",
    "mild_bear": "空頭", "bear": "空頭",
}


# ── 四個週期分數的實證效力 ──────────────────────────────────────────────────
# ⚠️ 命名澄清：這些分數的差別是「**用多長的指標計算**」，不是「**建議抱多久**」。
# 兩者是獨立的：你可以用長線分選股、然後只抱一週。
# ⚠️ 這裡原本有一張「179 期實證」的 t 值表（長線 3 個月 t=6.32 之類），是修正前的舊算法，已刪除。
# 各週期分數的「基礎指標」—— 這是**事實描述**（那個分數在看什麼），不是實證數字，
# 所以留在程式裡。效力判定（✅/🟡/🔴 與 t 值）一律由 backtest_results.json（`primary_run()`）生成。
#
# ⚠️ 這張表原本連效力與 t 值都寫死（「三種持有期都顯著（t=2.61/4.71/6.32）」）。
#    2026-09-24 修掉重疊視窗造成的 t 高估之後，那些數字全部作廢，
#    而它們是寫在程式裡的字串，沒有任何檢查會抓到——`check_consistency` 只掃
#    app.py 與 services/ui.py。**畫面上的實證數字一律生成，這裡也不例外。**
_HORIZON_BASIS = {
    "long": "季線MA120、MA60>MA120、半年報酬",
    "medium": "MA20/MA60 排列與斜率、近月報酬",
    "short": "MA5/MA10、MACD交叉、量能",
    "ultra_short": "當日量價、KD/RSI極值、MA5",
}
# 週期 → 回測裡對應的模型名稱（backtest_research.py 的 MODELS）
_HORIZON_MODEL = {"long": "長線", "medium": "中線",
                  "short": "短線", "ultra_short": "極短線"}
_HORIZON_HOLDS = (5, 20, 60)
_HOLD_LABEL = {5: "1週", 20: "1個月", 60: "3個月"}


def horizon_efficacy(key: str) -> dict:
    """
    這個週期分數有沒有預測力 —— **由實證檔生成**，不是寫死的判定。

    回傳 {tag, label, color, basis, note}；查無資料時明說「尚未量過」，
    不要沉默也不要沿用舊結論。
    """
    basis = _HORIZON_BASIS.get(key)
    if not basis:
        return {}
    name = _HORIZON_MODEL.get(key)
    ts, excs, bits, sigs, negs = [], [], [], [], []
    for h in _HORIZON_HOLDS:
        d = get_stats_for_model(name, h)
        if not d:
            continue
        t = d.get("t_stat")
        ts.append(t)
        excs.append(d.get("excess_return"))
        sigs.append(bool(d.get("significant")) and (t or 0) > 0)
        negs.append(bool(d.get("significant")) and (t or 0) < 0)
        crit = f"，門檻 ±{d['t_crit']:.2f}" if d.get("t_crit") else ""
        bits.append(f"{_HOLD_LABEL.get(h, str(h))} {d.get('excess_return'):+.2f}%"
                    f"（t={t:+.2f}{crit}）")
    if not ts:
        return {"tag": "", "label": "尚未量過", "color": "#78909c",
                "basis": basis, "note": "這個週期分數還沒有納入回測，效力未知。"}

    sig_pos, sig_neg = sum(sigs), sum(negs)   # 校準門檻（get_stats_for_model 已補上）
    all_pos = all((e or 0) > 0 for e in excs)
    if sig_pos and sig_neg:
        tag, label, color = "⚠️", f"方向不一致（{sig_pos} 段顯著為正、{sig_neg} 段顯著為負）", "#ff9800"
    elif sig_neg:
        tag, label, color = "⛔", f"{sig_neg}/{len(ts)} 段顯著為負", "#f44336"
    elif sig_pos == len(ts):
        tag, label, color = "✅", "三段都顯著", "#4caf50"
    elif sig_pos:
        tag, label, color = "✅", f"{sig_pos}/{len(ts)} 段顯著", "#a9e34b"
    elif all_pos:
        tag, label, color = "🟡", "為正但不顯著", "#ff9800"
    else:
        tag, label, color = "🔴", "無預測力", "#f44336"
    note = "、".join(bits)
    if not sig_pos and not sig_neg:
        note += ("　——**沒有任何持有期達到統計顯著**，"
                 "方向可參考但不足以當買賣依據。")
    return {"tag": tag, "label": label, "color": color,
            "basis": basis, "note": note}



# ── 連續趨勢分的分桶實證（trend_score_buckets.py 產生）─────────────────────
# UI 一律讀這裡，不要在畫面上寫死任何分桶數字——寫死的那份已經過期兩次：
# 第一次是換成純技術長線分時，第二次是換成連續趨勢分時。
_trend_buckets = None


def load_trend_buckets() -> dict:
    global _trend_buckets
    if _trend_buckets is None:
        try:
            import json
            from services.scoring import BUCKET_PATH
            _trend_buckets = json.loads(BUCKET_PATH.read_text())
        except Exception:
            _trend_buckets = {}
    return _trend_buckets


def trend_bucket_stats(score, hold_days: int = 20) -> dict:
    """某個趨勢分落在哪個實證區間 → 該區間的歷史超額與勝率（含校準過的顯著性）。"""
    if score is None:
        return {}
    for row in trend_bucket_rows(hold_days):
        if row["lo"] <= score < row["hi"] or (row["hi"] >= 100 and score >= row["lo"]):
            return row
    return {}


def trend_threshold(hold_days: int = 20):
    """超額報酬轉正的最低分數區間（實測值，不是猜的）。"""
    data = load_trend_buckets().get("buckets", {}).get(str(hold_days))
    return data.get("turns_positive_at") if data else None


def trend_monotonicity(hold_days: int = 20):
    data = load_trend_buckets().get("buckets", {}).get(str(hold_days))
    return data.get("spearman") if data else None


def trend_bucket_rows(hold_days: int = 20) -> list:
    tb = load_trend_buckets()
    data = tb.get("buckets", {}).get(str(hold_days))
    if not data:
        return []
    return [_calibrated(r, "t", hold_days, tb.get("every")) for r in data["rows"]]


# ── 策略對照（strategy_comparison.py 產生）─────────────────────────────────
# **唯一可以拿來比較策略強弱的來源。** 其他 run 的數字是不同批日期、
# 不同方法量出來的，跨 run 比名次無效（全距 0.6~0.76% > 模型間差異）。
_strat_cmp = None


def load_strategy_comparison() -> dict:
    global _strat_cmp
    if _strat_cmp is None:
        try:
            import json
            from pathlib import Path
            p = Path(__file__).resolve().parent.parent / "strategy_comparison.json"
            _strat_cmp = json.loads(p.read_text())
        except Exception:
            _strat_cmp = {}
    return _strat_cmp


def strategy_stats(key: str, hold_days: int = 60) -> dict:
    """某策略某持有期的實證，含校準過的 t_crit／p_value／significant。"""
    cmp_ = load_strategy_comparison()
    d = (cmp_.get("strategies", {}).get(key) or {}).get(f"h{hold_days}") or {}
    return _calibrated(d, "t", hold_days, cmp_.get("every") or 5)


def strategy_vs_0050(key: str, hold_days: int = 60) -> dict:
    """
    某策略對 0050 的超額（同一批進場日、買 0050 抱同樣天數），含校準過的 significant。
    第 9 步的產品決定：0050 是投資人真的買得到的替代方案，選股頁的實證旁要看得到它。
    """
    cmp_ = load_strategy_comparison()
    d = ((cmp_.get("strategies", {}).get(key) or {}).get(f"h{hold_days}") or {}).get("vs_0050") or {}
    if d.get("excess") is None or d.get("t") is None:
        return {}
    return _calibrated(d, "t", hold_days, cmp_.get("every") or 5)


def strategy_walk_forward(key: str, hold_days: int = 60) -> dict:
    d = load_strategy_comparison().get("strategies", {}).get(key) or {}
    return (d.get("walk_forward") or {}).get(f"h{hold_days}") or {}


def strategy_ranking(hold_days: int = 60) -> list:
    """依超額報酬排名，回傳 [(key, stats)]，最強在前。"""
    cmp = load_strategy_comparison().get("strategies", {})
    rows = [(k, v.get(f"h{hold_days}")) for k, v in cmp.items()
            if v.get(f"h{hold_days}")]
    rows.sort(key=lambda kv: -kv[1]["excess"])
    return rows


def cross_stats(key_a: str, key_b: str, hold_days: int = 60) -> dict:
    """兩個策略「交集」的實證表現（strategy_comparison.py 的 cross_screen 段）。"""
    cs = load_strategy_comparison().get("cross_screen", {}).get("pairs", {})
    for kk in (f"{key_a}+{key_b}", f"{key_b}+{key_a}"):
        if kk in cs:
            d = cs[kk]
            out = dict(d.get(f"h{hold_days}") or {})
            out["avg_picks"] = d.get("avg_picks")
            out["vs_best_solo_h60"] = d.get("vs_best_solo_h60")
            # 同一批日期的配對檢定（新版 strategy_comparison 才有；舊檔沒有就是 None）
            out["paired"] = d.get(f"paired_vs_best_solo_h{hold_days}")
            return out
    return {}


_sim_cache = {}


def load_portfolio_sim(sizing: str = "equal") -> dict:
    """
    portfolio_sim.py 的滾動持倉模擬結果（出場規則、換股頻率、最大回檔）。
    sizing="invvol" 讀依波動調整比例的那一份（portfolio_sim_invvol.json，`--sizing invvol` 寫的）。
    """
    if sizing not in _sim_cache:
        name = "portfolio_sim.json" if sizing == "equal" else f"portfolio_sim_{sizing}.json"
        try:
            from pathlib import Path as _P
            p = _P(__file__).resolve().parent.parent / name
            _sim_cache[sizing] = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            # 與 load_strategy_comparison / load_trend_buckets 一致：
            # 讀不到就當沒有，不要讓 ui.exit_plan 把整頁 render 拖掛。
            _sim_cache[sizing] = {}
    return _sim_cache[sizing]


def sizing_comparison() -> list:
    """
    每檔一樣多 vs 依波動調整，同一份快照、同一組設定（只差 sizing）的逐列對照。
    回傳 [{kind, key, label, eq, iv}]（eq／iv 是 portfolio_sim 的那一列）；兩份不可比就回 []。
    """
    eq, iv = load_portfolio_sim("equal"), load_portfolio_sim("invvol")
    if not eq or not iv:
        return []
    if (eq.get("data_snapshot") or {}).get("id") != (iv.get("data_snapshot") or {}).get("id"):
        return []
    e1 = {k: v for k, v in (eq.get("engine") or {}).items() if k != "sizing"}
    e2 = {k: v for k, v in (iv.get("engine") or {}).items() if k != "sizing"}
    if e1 != e2 or (iv.get("engine") or {}).get("sizing") != "invvol":
        return []
    if any(eq.get(k) != iv.get(k) for k in ("topn", "date_range", "exit_every", "grid")):
        return []
    def _norm(r):
        # 換股頻率表的中位數叫 excess_annual_median_pct、成本叫 avg_cost_pct；統一成出場規則表的鍵名
        r = dict(r)
        r.setdefault("excess_annual_pct", r.get("excess_annual_median_pct"))
        r.setdefault("cost_pct", r.get("avg_cost_pct"))
        r.setdefault("max_drawdown_pct", r.get("max_drawdown_median_pct"))
        return r

    out = []
    for kind in ("by_exit_rule", "by_interval"):
        a, b = eq.get(kind) or {}, iv.get(kind) or {}
        for k in a:
            # 「每 exit_every 日換股」就是出場規則表裡的「掉出前 N 名」，同一個模擬，不重複算
            if kind == "by_interval" and str(k) == str(eq.get("exit_every")):
                continue
            if k in b:
                out.append({"kind": kind, "key": k, "label": a[k].get("label", k),
                            "eq": _norm(a[k]), "iv": _norm(b[k])})
    return out


def exit_rules() -> dict:
    """
    各種出場規則的實測結果 —— {mode: {label, excess_annual_pct,
    max_drawdown_pct, median_holding_days, avg_turnover, cost_pct}}。

    畫面建議「跌破買進線才賣」，掉出前 N 名與持滿 60 日列為參考（第 9 步的產品決定）。
    建議站不站得住、參考做法是否較高、持滿 20 日是否全為負，一律讀這裡的數字
    （含所有起始位移的範圍）判斷，不要寫死（`ui.exit_plan`）。
    """
    return load_portfolio_sim().get("by_exit_rule") or {}


def method_meta() -> dict:
    """
    回測的做法與已知限制 —— 給畫面用。

    ⚠️ 這些限制**必須看得見**。使用者問過「真的有嚴格驗證過嗎」，而在那之前
    畫面上只有漂亮的超額報酬與 t 值，沒有任何一句話說 t 值是在重疊視窗上算的、
    或股票池只含今天還在上市的公司。數字愈好看，限制愈該寫出來。
    """
    d = load_strategy_comparison()
    return {"periods": d.get("generated_periods") or 0,
            "date_range": d.get("date_range") or [],
            "every": d.get("every"),
            "universe": d.get("universe") or {},
            "caveats": d.get("caveats") or {},
            "topn": d.get("topn"),
            # 官方快照、而且實際載入了已下市的公司，才沒有生存者偏誤（Yahoo 快照只有仍掛牌的公司）
            "survivorship_free": bool(d.get("survivorship_free"))}


def nonoverlap_stats(key: str, hold_days: int = 60) -> dict:
    """完全不重疊子樣本的 t 值範圍（strategy_comparison 的 nonoverlap 段）。"""
    d = (load_strategy_comparison().get("strategies", {}).get(key) or {})
    return dict((d.get(f"h{hold_days}") or {}).get("nonoverlap") or {})


def total_periods() -> int:
    """策略對照回測的總期數 —— 畫面要講「N 期裡只有 M 期」時用，不要寫死。"""
    return load_strategy_comparison().get("generated_periods") or 0


def addon_pe_stats(key: str, hold_days: int = 60) -> dict:
    """
    「加掛估值門檻」疊在某個策略上的實證（strategy_comparison.py 的 addon_pe 段）。

    回傳含 `excess` / `t` / `delta_vs_base`（與該策略原本定義的差，負值＝被拖低）
    / `avg_picks` / `bar`。查無回 {}。

    ⚠️ 體質門檻沒有對應的東西是**刻意的**：財報沒有歷史快照，量不出來。
       估值門檻量得到，是因為本益比在回測裡是 point-in-time 算出來的。
    """
    d = load_strategy_comparison().get("addon_pe", {}).get(key) or {}
    if not d:
        return {}
    out = dict(d.get(f"h{hold_days}") or {})
    if not out:
        return {}
    out["avg_picks"] = d.get("avg_picks")
    out["bar"] = d.get("bar")
    return out


def cross_top_n() -> int:
    return load_strategy_comparison().get("cross_screen", {}).get(
        "top_n_per_strategy", 20)


def run_periods(run: str = None):
    """某次回測的期數 —— 說明文字要顯示期數時從這裡取，不要寫死（run 沒給就讀 `primary_run()`）。"""
    r = load_evidence().get("runs", {}).get(run or primary_run()) or {}
    return r.get("periods")


def run_method(run: str = None) -> str:
    """某次 run 的做法說明（換股間隔取 run 自己的，不讀整份檔案的 meta —— 那是最後一次執行寫的）。"""
    run = run or primary_run()
    r = load_evidence().get("runs", {}).get(run) or {}
    every = r.get("every") or _run_every(run)
    m = load_evidence().get("meta", {}).get("method") or ""
    return _EVERY_RE.sub(f"每 {every} 交易日", m) if every else m


# 各 run 的重跑指令（與第 5 步、第 8 步實際產生它們的指令相同；價格快照預設就是最新的官方快照）
_RUN_COMMANDS = {
    "official_2005": "python3 backtest_research.py --start 2005-01-03 --every 1 --run-key official_2005",
    "main_3y": "python3 backtest_research.py --years 3 --every 5",
}


def run_command(run: str = None) -> str:
    """畫面上「重跑指令」：顯示的是哪個 run 就給哪個 run 的指令。"""
    return _RUN_COMMANDS.get(run or primary_run(), "")


def run_caveats(run: str = None) -> list:
    """某次 run 的限制說明（文字，不是鍵名）：run 自己的 caveats，加上整份檔案共用的 t 值說明。"""
    run = run or primary_run()
    r = load_evidence().get("runs", {}).get(run) or {}
    out = [str(v) for v in (r.get("caveats") or {}).values() if v]
    t_note = (load_evidence().get("meta", {}).get("caveats") or {}).get("t_stat")
    if t_note:
        out.append(str(t_note))
    return out
