"""
回測統計的**唯一實作** —— 五支回測腳本一律 import 這裡，不要各寫一份。

為什麼要抽出來：`_t()` 曾經在 `strategy_comparison.py` / `backtest_research.py` /
`trend_score_buckets.py` / `score_threshold_analysis.py` / `factor_model_research.py`
裡**各有一份**完全相同的程式碼。2026-09-24 發現那個算法對重疊視窗會系統性高估
t 值時，等於要在五個地方各修一次——漲停的定義就是這樣漂移掉的
（見 CLAUDE.md 第五輪稽核）。

同樣地，「每期的可投資範圍」也在五個檔案裡各寫一份
`sorted(snap, key=turnover)[:N]`，而那一行正是前視偏誤的來源。
`pit_universe()` 是它的替代品。
"""

import functools
import math

import numpy as np


def t_stat(xs):
    """
    一般 t 值 —— **只在視窗不重疊時可以照字面解讀**。

    ⚠️ 回測通常每 `every` 個交易日換一次股卻持有 `h` 天，相鄰 `h/every` 期的
    持有區間大幅重疊，觀測**不是獨立樣本**。對外報告一律用 `t_newey_west()`。
    保留這個函式只是為了把未修正的數字存成 `t_raw` 供對照。
    """
    if len(xs) < 3:
        return 0.0
    m, sd = float(np.mean(xs)), float(np.std(xs, ddof=1))
    return m / (sd / math.sqrt(len(xs))) if sd else 0.0


def t_newey_west(xs, lag):
    """
    Newey-West t 值（Bartlett kernel）—— 重疊視窗的標準修正。

    `lag` 取 `持有天數 / 換股間隔 − 1`：那正是還會與當期重疊的期別數
    （每 5 天換股、持有 60 天 → lag=11）。自我相關被算進標準誤，
    t 因此比 `t_stat()` 小，那才是誠實的數字。

    **平均值是無偏的**，重疊不影響它；被高估的只有顯著性。

    實測（白噪音做 12 期移動平均、真實訊號為 0）：
    `t_stat` 0.69 ／ `t_newey_west` 0.26 ／不重疊子樣本中位 0.20。
    """
    n = len(xs)
    if n < 3:
        return 0.0
    x = np.asarray(xs, dtype=float)
    e = x - x.mean()
    var = float(e @ e) / n
    for l in range(1, min(int(lag), n - 1) + 1):
        w = 1.0 - l / (lag + 1.0)
        var += 2.0 * w * float(e[l:] @ e[:-l]) / n
    if var <= 0:
        return 0.0
    return float(x.mean()) / math.sqrt(var / n)


def nonoverlap(xs, stride):
    """
    完全不重疊的子樣本檢驗 —— Newey-West 之外的第二道佐證。

    每隔 `stride` 期取一個（stride = 持有天數 / 換股間隔）得到互不重疊的序列；
    `stride` 種起始位移各是一個獨立子樣本，**全部都算**再報 t 的中位與範圍。
    只報其中一組等於挑對自己有利的那一條。

    回傳 {n, subsamples, t_min, t_med, t_max}；平均值與全樣本相同，不重複回傳。
    """
    stride = max(1, int(stride))
    ts, ns = [], []
    for off in range(stride):
        sub = xs[off::stride]
        if len(sub) < 3:
            continue
        ts.append(t_stat(sub))
        ns.append(len(sub))
    if not ts:
        return {}
    ts.sort()
    return {"n": int(np.median(ns)), "subsamples": len(ts),
            "t_min": round(ts[0], 2),
            "t_med": round(float(np.median(ts)), 2),
            "t_max": round(ts[-1], 2)}


# ════════════════════════════════════════════════════════════════════════
# 校準過的顯著性（2026-10-23）
# ════════════════════════════════════════════════════════════════════════
# `t_newey_west` 本身照舊，數字可以與歷史對照。但它在重疊視窗下會**過度拒絕**：
# 模擬（真實超額為 0、只有持有期重疊）時，|t|≥1.96 的誤判率是
#     持有 20 日、每 5 日換股、179 期 → 11.9%（正確的 5% 門檻約 2.48）
#     持有 60 日、每 5 日換股、179 期 → 14.9%（正確的門檻約 2.73）
# 原因是 Bartlett 權重配 lag = q−1 只吃進重疊報酬約 67~69% 的長期變異數，
# 再加上小樣本會低估自我共變異數。所以判斷「顯著」一律用 `significance()`：
# 在相同的期數、持有天數、換股間隔下模擬虛無分布，|t| 的 95% 分位數就是門檻。
#
# 假設：各期報酬獨立、真實超額為 0。實測厚尾（t 分布 3 自由度）的門檻與常態只差約 0.02。
# ⚠️ 這**只校準了重疊視窗，沒有校準多重檢定**：同時比很多模型時，最好那個的 t
#    本來就會偏大（22 個相關策略時，最大 t 的 5% 門檻約 3.9），要再用 `holm()`。

NULL_REPS = 40000           # 模擬次數：95% 分位數的誤差約 ±0.02
_NULL_SEED = 20261023       # 固定種子 —— 同樣的 (n, 持有, 間隔) 永遠得到同一個門檻


def _t_nw_rows(x, lag):
    """`t_newey_west` 的向量化版本：x 的每一列各算一個 t，公式完全相同。"""
    x = np.asarray(x, dtype=float)
    n = x.shape[1]
    m = x.mean(axis=1)
    e = x - m[:, None]
    var = (e * e).sum(axis=1) / n
    for l in range(1, min(int(lag), n - 1) + 1):
        w = 1.0 - l / (lag + 1.0)
        var = var + 2.0 * w * (e[:, l:] * e[:, :-l]).sum(axis=1) / n
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(var > 0, m / np.sqrt(np.where(var > 0, var, 1.0) / n), 0.0)


def _null_drawer(rng, n, hold, every):
    """
    虛無模型的序列產生器：每日（或每個換股間隔）的超額獨立同分布、真實平均為 0，
    相依**只**來自持有期重疊 —— 每 `every` 天取一期、每期加總 `hold` 天，
    與回測在**連續期數**時的結構相同（有缺期時實際重疊較少，門檻偏保守）。
    回傳 (draw(m) → m×n 陣列, 每列的寬度)。
    """
    if hold % every == 0:
        q = hold // every
        width = n + q - 1

        def draw(m):
            c = np.cumsum(rng.standard_normal((m, width)), axis=1)
            c = np.concatenate([np.zeros((m, 1)), c], axis=1)
            return c[:, q:q + n] - c[:, :n]
    else:
        width = (n - 1) * every + hold
        starts = np.arange(n) * every

        def draw(m):
            c = np.cumsum(rng.standard_normal((m, width)), axis=1)
            c = np.concatenate([np.zeros((m, 1)), c], axis=1)
            return c[:, starts + hold] - c[:, starts]

    return draw, width


def _simulate(stat_fn, n, hold, every, reps, seed_tag):
    """在虛無模型下算 reps 次 stat_fn(m×n 陣列) → 已排序、唯讀的陣列。"""
    rng = np.random.default_rng([_NULL_SEED + seed_tag, n, hold, every])
    draw, width = _null_drawer(rng, n, hold, every)
    chunk = max(200, int(3_000_000 // max(width, 1)))
    parts, done = [], 0
    while done < reps:
        m = min(chunk, reps - done)
        parts.append(stat_fn(draw(m)))
        done += m
    arr = np.sort(np.concatenate(parts))
    arr.setflags(write=False)        # 快取共用，呼叫端不能改到它
    return arr


@functools.lru_cache(maxsize=128)
def _null_abs_t(n, hold, every):
    """虛無假設下 |t_newey_west| 的分布（已排序）。"""
    lag = hold / every - 1
    return _simulate(lambda x: np.abs(_t_nw_rows(x, lag)), n, hold, every, NULL_REPS, 0)


def _valid(n, hold, every):
    """期數 ≥3，持有天數與換股間隔是正整數（2.5 這種不收，免得被默默截成 2）。"""
    try:
        h, e = float(hold), float(every)
        return int(n) >= 3 and h > 0 and e > 0 and h.is_integer() and e.is_integer()
    except (TypeError, ValueError):
        return False


def _finite(v):
    try:
        return v is not None and math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def t_crit(n, hold, every, alpha=0.05):
    """
    `t_newey_west` 要超過多少才算顯著（雙尾 alpha）。
    n＝期數、hold＝持有天數、every＝換股間隔（交易日）。資料不足回 None。
    """
    if not _valid(n, hold, every):
        return None
    a = _null_abs_t(int(n), int(hold), int(every))
    return float(np.quantile(a, 1 - alpha))


def p_value(t, n, hold, every):
    """雙尾 p 值：虛無分布裡 |t| 不小於觀察值的比例（加 1 校正，最小 1/(N+1)）。"""
    if not _finite(t) or not _valid(n, hold, every):
        return None
    a = _null_abs_t(int(n), int(hold), int(every))
    k = len(a) - int(np.searchsorted(a, abs(float(t)), side="left"))
    return float((k + 1) / (len(a) + 1))


def significance(t, n, hold, every, alpha=0.05):
    """
    {t, t_crit, p_value, significant} —— 研究輸出與畫面判斷「顯著」的**唯一入口**。
    不要再寫 `abs(t) >= 1.96`。
    """
    crit = t_crit(n, hold, every, alpha)
    if not _finite(t) or crit is None:
        return {"t": t, "t_crit": None, "p_value": None, "significant": False}
    p = p_value(t, n, hold, every)
    # 判定以 p 值為準：t_crit 是內插的分位數，正好落在門檻上時兩者可能差一點點，
    # 統一用 p 才不會出現「p 一樣、判定不同」。t_crit 只是給人看的參考線。
    return {"t": round(float(t), 2), "t_crit": round(crit, 2),
            "p_value": round(p, 6), "significant": bool(p <= alpha)}


@functools.lru_cache(maxsize=128)
def _null_acf_tail(n, hold, every):
    """虛無模型下，lag q..2q（已經不重疊）樣本自我相關之和的分布（已排序）。"""
    q = int(math.ceil(hold / every))

    def stat(x):
        e = x - x.mean(axis=1, keepdims=True)
        den = (e * e).sum(axis=1)
        num = sum((e[:, l:] * e[:, :-l]).sum(axis=1) for l in range(q, 2 * q + 1))
        return np.where(den > 0, num / np.where(den > 0, den, 1.0), 0.0)
    return _simulate(stat, n, hold, every, 10000, 1)


def excess_persistence(xs, hold, every, alpha=0.05):
    """
    校準門檻的**前提檢查**：持有期以外還有沒有自我相關。

    `significance()` 假設相依只來自持有期重疊。若序列在 lag q 到 2q（已經不重疊）
    仍有明顯的正自我相關 —— 例如風格或估值循環造成的連續好壞 —— 真實的標準誤更大，
    校準門檻就會偏低（實測緩慢擺盪占 60 日變異 10~20% 時，誤判率回到 7~23%）。
    回傳 {acf_sum, null_q95, flag}；flag=True 時，對外結論要說「門檻可能偏低」。
    期數不足（≤ 2q+2）回 None。
    """
    if not _valid(len(xs), hold, every):
        return None
    q = int(math.ceil(hold / every))
    n = len(xs)
    if n <= 2 * q + 2 or not all(_finite(v) for v in xs):
        return None
    x = np.asarray(xs, dtype=float)[None, :]
    e = x - x.mean()
    den = float((e * e).sum())
    if den <= 0:
        return None
    obs = float(sum((e[:, l:] * e[:, :-l]).sum() for l in range(q, 2 * q + 1)) / den)
    null = _null_acf_tail(n, int(hold), int(every))
    q95 = float(np.quantile(null, 1 - alpha))
    return {"acf_sum": round(obs, 3), "null_q95": round(q95, 3), "flag": bool(obs > q95)}


def t_hansen_hodrick(xs, lag):
    """
    Hansen–Hodrick t（等權 kernel）。重疊 q 期移動加總的長期變異數理論上正好是
    「前 q−1 階自我共變異數等權相加」，所以比 Bartlett 不會系統性低估；
    但小樣本仍略偏大（179 期、重疊 12 期時誤判率約 9%），判斷顯著仍以 `significance()` 為準。
    變異數 ≤0（小樣本時常見）回 None —— 不要默默換成另一個統計量。
    """
    n = len(xs)
    if n < 3:
        return 0.0
    x = np.asarray(xs, dtype=float)
    e = x - x.mean()
    g0 = float(e @ e) / n
    var = g0
    for l in range(1, min(int(lag), n - 1) + 1):
        var += 2.0 * float(e[l:] @ e[:-l]) / n
    # 「≤0」之外，抵銷到只剩浮點殘差（例如正負交錯的序列）也算退化，否則 t 會是天文數字
    if var <= 1e-10 * g0 or g0 <= 0:
        return None
    return float(x.mean()) / math.sqrt(var / n)


def paired_test(a, b, hold, every, alpha=0.05):
    """
    兩個策略在**同一批日期**的超額報酬差，是否顯著不為 0。

    a、b 可以是 {日期: 值}（只比兩邊都有的日期），或等長、逐期對齊的序列。
    ⚠️ 比較兩個模型**不能**看兩個 t 值誰大、或兩段範圍有沒有重疊：兩者高度相關時，
       差的標準誤遠小於各自的標準誤，要直接檢定逐期差。
    """
    if isinstance(a, dict) != isinstance(b, dict):
        raise TypeError("a、b 要同時是 {日期: 值}，或同時是逐期對齊的序列")
    if isinstance(a, dict):
        common = [k for k in set(a) & set(b) if _finite(a[k]) and _finite(b[k])]
        try:
            keys = sorted(common)
        except TypeError:
            keys = sorted(common, key=str)
        d = [float(a[k]) - float(b[k]) for k in keys]
    else:
        if len(a) != len(b):
            raise ValueError("兩個序列長度不同 —— 請改傳 {日期: 值}，只比共同日期")
        d = [float(x) - float(y) for x, y in zip(a, b) if _finite(x) and _finite(y)]
    n = len(d)
    empty = {"n": n, "mean_diff": None, "t": None, "t_crit": None,
             "p_value": None, "significant": False}
    if n < 3:
        return empty
    if float(np.std(d)) <= 1e-12 * max(1.0, abs(float(np.mean(d)))):
        # 逐期差幾乎是常數：t 會由浮點殘差決定（可能是 0 也可能是 1e16），不下判定
        return dict(empty, mean_diff=round(float(np.mean(d)), 3), degenerate=True)
    out = significance(t_newey_west(d, hold / every - 1), n, hold, every, alpha)
    out.update({"n": n, "mean_diff": round(float(np.mean(d)), 3)})
    return out


def holm(pvalues):
    """
    Holm 校正：{名稱: p} → {名稱: 校正後 p}。
    同時檢定好幾個候選時用它，控制「至少誤判一個」的機率；None 原樣保留。
    """
    items = sorted(((p, k) for k, p in pvalues.items() if p is not None),
                   key=lambda pk: (pk[0], str(pk[1])))
    m, out, running = len(items), {}, 0.0
    for i, (p, k) in enumerate(items):
        running = max(running, min(1.0, (m - i) * p))
        out[k] = running
    for k, p in pvalues.items():
        if p is None:
            out[k] = None
    return out


def ols_hac(y, X, lag):
    """
    最小平方法＋Newey–West（HAC）標準誤。X 不含常數項（會自動加）；一維或二維都可以。

    回傳 {alpha, beta: [...], se: [alpha 的, 各 beta 的], t: [...], r2, n}；
    做不了（期數太少、有缺值、共線）時各欄是 None，並附 reason。
    用途：把「超額報酬」拆成 beta（承擔市場起伏）與 alpha（選股能力）——
    策略報酬對基準報酬迴歸，beta>1 時，多頭裡的超額有一大部分只是槓桿。

    ⚠️ 只用在**不重疊**的逐期報酬（例如持倉模擬每個換股間隔的報酬），lag 取 4 左右即可。
       重疊持有期的報酬（每 5 日進場、各持有 60 日）會讓 t 嚴重偏大
       （模擬：真實 alpha=0 時，|t|≥1.96 的誤判率 lag=4 是 28%、lag=11 仍有 17%），
       這裡的 t 沒有校準，不能拿 1.96 判讀。
    ⚠️ 有缺值就整段不做：中間刪列會讓 HAC 的相鄰期配錯。
    """
    y = np.asarray(y, dtype=float)
    X = np.asarray(X, dtype=float)
    if X.ndim == 1:
        X = X[:, None]
    n, k = len(y), X.shape[1] + 1

    def _none(reason):
        return {"alpha": None, "beta": [None] * (k - 1), "se": [None] * k,
                "t": [None] * k, "r2": None, "n": n, "reason": reason}
    if X.shape[0] != n:
        return _none("y 與 X 的期數不同")
    if not (np.isfinite(y).all() and np.isfinite(X).all()):
        return _none("序列有缺值")
    if n <= k + 1:
        return _none("期數太少")
    Z = np.column_stack([np.ones(n), X])
    if np.linalg.matrix_rank(Z) < k:
        return _none("自變數共線（或是常數）")
    zz = np.linalg.inv(Z.T @ Z)
    coef = zz @ Z.T @ y
    u = y - Z @ coef
    S = (Z * u[:, None]).T @ (Z * u[:, None])
    for l in range(1, min(int(lag), n - 1) + 1):
        w = 1.0 - l / (lag + 1.0)
        G = (Z[l:] * u[l:, None]).T @ (Z[:-l] * u[:-l, None])
        S = S + w * (G + G.T)
    V = zz @ S @ zz
    se = np.sqrt(np.clip(np.diag(V), 0.0, None))
    tt = np.where(se > 0, coef / np.where(se > 0, se, 1.0), 0.0)
    ss = float(((y - y.mean()) ** 2).sum())
    return {"alpha": float(coef[0]), "beta": [float(c) for c in coef[1:]],
            "se": [float(v) for v in se], "t": [float(v) for v in tt],
            "r2": (1.0 - float(u @ u) / ss) if ss > 0 else None, "n": int(n)}


def regress_nonoverlap(y, x, stride, lag=0, rf=0.0):
    """
    y = α + β·x，給**持有期重疊**的逐期序列用（例如每天進場、各持有 60 天的報酬）：
    每 stride 期取一個（彼此不重疊）再做 `ols_hac`，所有起始位移都做一次，
    回傳 α、β、α 的 t 各自的中位數與範圍，以及子樣本數與每組期數。
    直接把重疊序列丟進 `ols_hac`，t 會嚴重偏大（見那裡的說明）。
    rf：每一期的無風險報酬（與 y、x 同單位），兩邊先減掉再迴歸。
    ⚠️ α 的 t 沒有校準（不重疊、期數也不多，常態近似大致可用），不要拿它單獨下結論。
    """
    y = np.asarray(y, dtype=float) - rf
    x = np.asarray(x, dtype=float) - rf
    stride = max(int(round(float(stride))), 1)
    if len(y) != len(x):
        raise ValueError("y 與 x 的期數不同")
    alphas, betas, ts, ns = [], [], [], []
    for off in range(stride):
        r = ols_hac(y[off::stride], x[off::stride], lag)
        if r.get("alpha") is None or r["beta"][0] is None:
            continue
        alphas.append(r["alpha"])
        betas.append(r["beta"][0])
        ts.append(r["t"][0])
        ns.append(r["n"])
    if not alphas:
        return None

    def rng(v):
        return float(np.median(v)), float(min(v)), float(max(v))
    a, a_lo, a_hi = rng(alphas)
    b, b_lo, b_hi = rng(betas)
    t, t_lo, t_hi = rng(ts)
    return {"subsamples": len(alphas), "n": int(np.median(ns)),
            "alpha": a, "alpha_min": a_lo, "alpha_max": a_hi,
            "beta": b, "beta_min": b_lo, "beta_max": b_hi,
            "alpha_t": t, "alpha_t_min": t_lo, "alpha_t_max": t_hi}


def pit_universe(enriched, date, min_history, min_turnover, top_n, price=None, skip_halted=False,
                 gap_days=None):
    """
    **當日**的可投資範圍 —— 回傳 [(turnover, code, pos), ...]，已依成交金額排序。

    ⚠️ 這是用來取代 `sorted(snap, key=今天的turnover)[:N]` 的。那一行是直接與
    報酬相關的前視偏誤：2023 年冷門、後來才變熱門的股票會被放進池子，
    而「後來變熱門」常常就是因為它漲了很多。

    改成每個換股日各自用**當日**往前 20 日的平均成交金額（Vol_MA20 × 收盤價）
    排序取前 `top_n` 檔。下載的池子可以開到全部上市，反正這裡會再篩一次。

    `pos` 是該檔在自己 DataFrame 裡對應這一天的列號，呼叫端直接用，
    不必再 searchsorted 一次。

    price：{代號: 收盤 Series}（與 enriched 同一批列），給了就用它算成交金額。
    ⚠️ 研究用的 `Close` 是還原權值的，過去的值會被**之後才發的股利**往下調，
       所以用它排名次，等於用到了未來資訊（高股息股在發息前就被擠出前 N 名）。
       回測引擎的新設定會傳未還原的收盤進來；不傳就是舊做法（還原收盤）。

    skip_halted=True：當天成交量為 0 的股票不算（Yahoo 把停牌日補成量為 0 的平盤 K 棒，
    所以停牌不會觸發上面「超過 7 天」的規則；收盤時就看得到它今天沒有成交）。
    gap_days 裡的日子例外：那是 Yahoo 漏了一整批股票的資料，不是停牌（見 backtest_engine.ResearchData.gap_days）。
    """
    cand = []
    for code, d in enriched.items():
        pos = d.index.searchsorted(date, side="right") - 1
        if pos < min_history or pos >= len(d):
            continue
        # 超過 7 天代表這檔當時還沒上市／已停牌，不能算進當日範圍
        if abs((d.index[pos] - date).days) > 7:
            continue
        v20 = d["Vol_MA20"].iloc[pos] if "Vol_MA20" in d else None
        if v20 != v20 or not v20:
            continue
        if (skip_halted and "Volume" in d and float(d["Volume"].iloc[pos]) == 0
                and not (gap_days and d.index[pos] in gap_days)):
            continue
        px = d["Close"] if price is None else price[code]
        to = float(px.iloc[pos]) * float(v20)
        if to < min_turnover:
            continue
        cand.append((to, code, pos))
    cand.sort(reverse=True)
    return cand[:top_n] if top_n and top_n > 0 else cand


def listed_pool(pool=0):
    """
    今天的上市清單，依今天的成交金額排序。`pool<=0` ＝全部上市。

    ⚠️ 2026-10：研究腳本**不再直接呼叫它**，改用 `price_snapshot.Snapshot.pool()`
    —— 也就是建立價格快照那天存下來的這份清單，否則清單每天在變，結果無法重現。
    現在只有 `build_price_snapshot.py`（經由 `price_snapshot.build`）會用到它。

    ⚠️ 這一步仍然用今天的快照（拿不到歷史上市清單），所以**池子開越大、
    前視偏誤越小**；真正決定每期可投資範圍的是 `pit_universe()`。
    生存者偏誤修不掉——已下市的公司不在今天的快照裡，回測數字因此偏樂觀。
    """
    from services.universe import get_listed_snapshot
    snap = get_listed_snapshot()
    ranked = [c for c, _ in sorted(snap.items(),
                                   key=lambda kv: -(kv[1].get("turnover") or 0))]
    return ranked if pool <= 0 else ranked[:pool]
