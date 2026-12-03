"""
連續趨勢結構分 —— 全站唯一的排序分數。

## 為什麼要有這個檔

舊的長線分是 `50 ± 14 ± 12 ± 8 + 10` 這種**離散跳點**，全市場只有 40 種可能值，
滿分 94 有 277 檔並列（49%）。「取前 10 名」實際上是在同分群裡亂數挑，
後來只好加「距季線幅度」當平手鍵——但那等於**真正在排序的是平手鍵，不是分數**。

這裡改用 **橫斷面百分位**（cross-sectional percentile rank）：
每個因子在「當天所有股票」中排名 → 0~100 百分位 → 加權平均。
天生連續、天生同日可比、缺資料給中性 50。實測最大並列數 = 1.0。

## 用哪些因子：2026-09 的因子研究選的

2026-09 以舊算法（重疊視窗沒有修正、股票池用今天的成交金額回頭挑、Yahoo 資料）測了 22 個模型，
趨勢(連續) 的 t 值最高，加動能／量能／資券／估值都更差，所以本檔只用三個趨勢因子。
⚠️ 那張表的數字（+7.18%、t=5.52、勝率 66% 等）**全部作廢，不要再引用**
（見 CLAUDE.md 最上方與 BACKTEST_FINDINGS.md「第十三輪」）。

官方快照重跑後（第 5 步，`factor_model_results.json`，2023-09 ~ 2026-07、139 期，2026-11）
**沒有任何組合達到顯著**：趨勢(連續) 3 個月 +2.61%（t 0.74）、加資券的 M1 +5.99%（t 2.29）、
純低本益比 −2.91%（t −0.94）。「加資券更差」在新資料上不成立，但兩者的差也沒有做配對檢定，
不能說加了比較好。數字一律讀實證檔，不要再寫進這裡。

「固定用一個模型、不要看最近哪個強就換」也是舊算法時的走查結論；官方快照重跑的走查結果
沒有存進實證檔，畫面與文件都不要替它背書。
"""

import datetime as _dt
import json
from pathlib import Path

import numpy as np

DIST_PATH = Path(__file__).resolve().parent.parent / "market_distribution.json"
BUCKET_PATH = Path(__file__).resolve().parent.parent / "trend_score_thresholds.json"

# 買進線 —— **全站唯一定義**。先前 app.py 有一個常數、strategies.py 的說明文字
# 另外寫死一個數字，改了常數卻沒改文字，畫面就出現「門檻 ≥70」但實際用 50。
# 依 trend_score_buckets.py 實測（官方快照、2005 起每天進場 5,266 期，第 5 步、2026-11）：
# 1 個月與 3 個月的分數與後續超額完全同向（Spearman ρ=+1.000），超額在 50 分那一格由負轉正。
# 3 個月：0~40 分各格顯著為負、40~60 分不顯著、60 分以上各格顯著為正（90~100 分 +2.09%）。
# **買進線取 50 ＝ 超額由負轉正的那一格**，舊資料與官方資料都在同一個位置。
# 數字一律讀 trend_score_thresholds.json（畫面用 `evidence.trend_bucket_rows`），不要寫進這裡。
BUY_BAR = 50.0

# 回測選出的權重。改這裡等於改掉全站排序，動之前請先用
# factor_model_research.py 驗證，並確認走查前後段都不變差。
FACTOR_WEIGHTS = {
    "dist_ma120": 1.0,        # 收盤價高出季線幾 %
    "ma60_vs_ma120": 1.0,     # 季線之上的中期均線乖離
    "ma120_slope": 1.0,       # 季線 20 日斜率
}

FACTOR_LABELS = {
    "dist_ma120": "距季線幅度",
    "ma60_vs_ma120": "中長期均線排列",
    "ma120_slope": "季線斜率",
}


def _safe(x):
    try:
        v = float(x)
        return v if v == v else None
    except Exception:
        return None


def raw_factors(df):
    """
    由 K 線（需含 MA60/MA120）算出各因子原始值。與回測用的完全同一套定義——
    回測算一套、App 算另一套，是這個專案已經踩過的坑。
    """
    if df is None or df.empty:
        return {}
    close = _safe(df["Close"].iloc[-1])
    ma120 = _safe(df["MA120"].iloc[-1]) if "MA120" in df else None
    ma60 = _safe(df["MA60"].iloc[-1]) if "MA60" in df else None
    prev120 = (_safe(df["MA120"].iloc[-21])
               if "MA120" in df and len(df) > 21 else None)
    return {
        "dist_ma120": (close / ma120 - 1) * 100 if (close and ma120) else None,
        "ma60_vs_ma120": (ma60 / ma120 - 1) * 100 if (ma60 and ma120) else None,
        "ma120_slope": (ma120 / prev120 - 1) * 100 if (ma120 and prev120) else None,
    }


def pct_rank_column(values):
    """
    一整欄的橫斷面百分位（0~100）。None 給中性 50，不參與排名。

    用排名而非 z 分數：台股因子分布厚尾（漲停股、雞蛋水餃股），
    z 分數會被離群值主宰，排名不會。
    """
    idx = [i for i, v in enumerate(values) if v is not None]
    out = [50.0] * len(values)
    if len(idx) < 5:
        return out
    vals = np.array([values[i] for i in idx], dtype=float)
    scaled = vals.argsort().argsort() / max(len(vals) - 1, 1) * 100
    for k, i in enumerate(idx):
        out[i] = float(scaled[k])
    return out


def score_cross_section(rows_factors):
    """
    一次算一整批（智能選股用）—— 百分位直接由當批股票算出，最精確。

    rows_factors: [{factor: value}] → 回傳 [{score, percentiles}]
    """
    n = len(rows_factors)
    if not n:
        return []
    ranks = {f: pct_rank_column([r.get(f) for r in rows_factors])
             for f in FACTOR_WEIGHTS}
    total_w = sum(FACTOR_WEIGHTS.values())
    out = []
    for i in range(n):
        s = sum(ranks[f][i] * w for f, w in FACTOR_WEIGHTS.items()) / total_w
        out.append({
            "score": round(float(s), 1),
            "percentiles": {f: round(ranks[f][i], 1) for f in FACTOR_WEIGHTS},
        })
    return out


# ── 單檔評分：對照「上次全市場掃描」的分布 ────────────────────────────────
# 個股分析與我的持股一次只看幾檔，沒有當日橫斷面可用。若各自用手邊那幾檔
# 算百分位，同一檔股票在不同頁會得到不同分數——這正是本專案反覆出過的錯。
# 因此固定對照一份**全市場分布快照**，三頁共用同一把尺。

def save_distribution(rows_factors):
    """
    全市場掃描完呼叫，把各因子的分布落地，供單檔頁面對照。

    ⚠️ **必須同時更新 `_dist_cache`。** 先前只寫檔案，於是同一個 Streamlit
    行程裡：使用者先開個股分析（此時還沒有分布 → `load_distribution()` 把 `{}`
    快取起來）→ 去跑全市場掃描 → 回個股分析，仍然顯示「尚未跑過全市場掃描」，
    要重啟服務才會好。檔案已經寫了，但記憶體裡那份 `{}` 永遠不會失效。
    """
    global _dist_cache
    dist = {}
    for f in FACTOR_WEIGHTS:
        vals = sorted(v for v in (r.get(f) for r in rows_factors) if v is not None)
        if len(vals) >= 50:
            # 存 101 個分位點就夠還原百分位，不必存整份原始資料
            dist[f] = [float(np.percentile(vals, p)) for p in range(101)]
    if dist:
        # ⚠️ `asof` 是必要的，不是裝飾。這份分布是**某一天**的全市場橫斷面，
        #    而趨勢分的意思是「贏過當天全市場幾 %」。沒有日期的話，一份幾個月前
        #    的分布會被當成基準**靜靜沿用**，畫面上完全看不出來——那正是本模組
        #    自己寫的「寧可明講也不要給一個假的排名」要防的事。
        payload = {"factors": dist, "n": len(rows_factors),
                   "asof": _dt.date.today().isoformat()}
        _dist_cache = payload          # 同一行程內立即生效，不必等重啟
        try:
            DIST_PATH.write_text(json.dumps(payload))
        except Exception:
            pass
    return dist


_dist_cache = None


def load_distribution():
    global _dist_cache
    if _dist_cache is None:
        try:
            _dist_cache = json.loads(DIST_PATH.read_text())
        except Exception:
            _dist_cache = {}
    return _dist_cache


def _pct_of(breaks, v):
    """
    v 落在分位點陣列的第幾百分位（0~100）。

    ⚠️ `searchsorted` 回傳的是**插入位置**（1~101），不是百分位：
    等於最小值時會得到 1、等於最大值時會得到 101。先前直接回傳它，
    於是單檔路徑的分數比掃描路徑系統性高約 1 分，還會出現「贏過全市場 101%」。
    """
    if v is None or not breaks:
        return 50.0
    idx = int(np.searchsorted(breaks, v, side="right")) - 1
    return float(min(max(idx, 0), 100))


# 分布幾天以內算新鮮。市場結構不會一天變一次，但拿一個月前的橫斷面當
# 「贏過全市場幾 %」的基準就不誠實了。超過就標 outdated（**不是**隱藏分數——
# 隱藏會讓個股頁變成廢頁；做法是照樣給分，但畫面明講基準是哪一天的）。
DIST_FRESH_DAYS = 7


def distribution_age():
    """
    (asof, age_days) —— 目前分布的基準日與距今幾天。沒有分布回 (None, None)。

    舊版的 `market_distribution.json` 沒有 `asof` 欄位，這時回 age_days=None，
    畫面會說「基準日未知」而不是假裝它是今天的。
    """
    d = load_distribution()
    asof = d.get("asof")
    if not asof:
        return None, None
    try:
        return asof, (_dt.date.today() - _dt.date.fromisoformat(asof)).days
    except ValueError:
        return asof, None


def score_single(df):
    """
    單檔評分（個股分析／我的持股用）。對照最近一次全市場掃描的分布。

    回傳 {score, percentiles, factors, stale, asof, age_days, outdated}。
      stale=True    還沒跑過全市場掃描 → 分數 None。
                    寧可明講也不要拿手邊 9 檔股票算百分位、給出一個假的排名。
      outdated=True 有分布，但它是 `DIST_FRESH_DAYS` 天以前的。分數照給，
                    但呼叫端**必須把基準日顯示出來**——趨勢分講的是
                    「贏過**當天**全市場幾 %」，基準日不講清楚就是另一種假排名。
    """
    raw = raw_factors(df)
    dist = load_distribution().get("factors") or {}
    if not dist:
        return {"score": None, "percentiles": {}, "factors": raw, "stale": True,
                "asof": None, "age_days": None, "outdated": False}
    pcts = {f: _pct_of(dist.get(f), raw.get(f)) for f in FACTOR_WEIGHTS}
    total_w = sum(FACTOR_WEIGHTS.values())
    s = sum(pcts[f] * w for f, w in FACTOR_WEIGHTS.items()) / total_w
    asof, age = distribution_age()
    return {"score": round(float(s), 1),
            "percentiles": {f: round(v, 1) for f, v in pcts.items()},
            "factors": raw, "stale": False,
            "asof": asof, "age_days": age,
            "outdated": (age is None or age > DIST_FRESH_DAYS)}


def explain(percentiles):
    """把百分位翻成人話，讓使用者知道分數是怎麼來的。"""
    out = []
    for f, label in FACTOR_LABELS.items():
        p = percentiles.get(f)
        if p is None:
            continue
        tag = ("領先全市場" if p >= 80 else "中上" if p >= 60
               else "中等" if p >= 40 else "落後" if p >= 20 else "明顯落後")
        out.append(f"{label} 贏過 {p:.0f}% 的股票（{tag}）")
    return out
