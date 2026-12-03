"""
產業族群（題材）分析 —— 以官方產業別分群，算各族群的動能排名。

為什麼要有這個：
  動能在**族群層級**也有效：以官方產業別分群、取 60 日報酬中位數排名，
  「前 5 強族群 + 個股趨勢分最高」是一個可用的選股濾網（策略 `sectorhot`）。

⚠️ 但兩件事沒有證據支持，不要重做：
  1. **補漲**：「強勢族群裡的落後股」在官方快照重跑後（backtest_results.json 的 main_3y）
     1 個月約 0%、3 個月小幅為負，都不顯著 —— 沒有證據會補漲。原本的 `find_laggards()`
     就是做這件事，已無呼叫端，已刪除。
  2. **族群濾網沒有加分**：同一次回測裡 `sectorhot` 的超額低於純趨勢分
     （見 strategy_comparison.json 與它的配對檢定）。這是本專案多次量到「多加一層過濾沒有更好」。
  數字一律讀實證檔（畫面在 app.py 的族群頁從實證檔生成），不要寫進這裡。

資料來源：證交所／櫃買中心公司基本資料的「產業別」代碼（官方分類，非自行猜測）。
"""

import statistics as stat

import requests
import streamlit as st

_TWSE_LIST = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
_TPEX_LIST = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
_HEADERS = {"User-Agent": "Mozilla/5.0"}

# 證交所「公開發行公司行業別」代碼 → 名稱。
# 已用已知個股交叉驗證：2330/2454→24半導體、3008→26光電、2603→15航運、
# 2882→17金融保險、1101→01水泥、2308→28電子零組件。
INDUSTRY_NAMES = {
    "01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織纖維",
    "05": "電機機械", "06": "電器電纜", "07": "化學生技醫療", "08": "玻璃陶瓷",
    "09": "造紙", "10": "鋼鐵", "11": "橡膠", "12": "汽車",
    "13": "電子工業", "14": "建材營造", "15": "航運", "16": "觀光餐旅",
    "17": "金融保險", "18": "貿易百貨", "19": "綜合", "20": "其他",
    "21": "化學工業", "22": "生技醫療", "23": "油電燃氣", "24": "半導體",
    "25": "電腦及週邊", "26": "光電", "27": "通信網路", "28": "電子零組件",
    "29": "電子通路", "30": "資訊服務", "31": "其他電子", "32": "文化創意",
    "33": "農業科技", "34": "電子商務", "35": "數位雲端", "36": "運動休閒",
    "37": "居家生活", "80": "管理股票",
}


def industry_name(code) -> str:
    c = str(code or "").strip().zfill(2)
    return INDUSTRY_NAMES.get(c, f"其他({c})")


@st.cache_data(ttl=86400, show_spinner=False)
def get_industry_map() -> dict:
    """{stock_id: {'code': '24', 'name': '半導體'}}（上市 + 上櫃）。"""
    out = {}
    try:
        for d in requests.get(_TWSE_LIST, timeout=30, headers=_HEADERS).json():
            code = str(d.get("公司代號", "")).strip()
            if code:
                ind = str(d.get("產業別", "")).strip()
                out[code] = {"code": ind, "name": industry_name(ind)}
    except Exception:
        pass
    try:
        for d in requests.get(_TPEX_LIST, timeout=30, headers=_HEADERS).json():
            code = str(d.get("SecuritiesCompanyCode", "")).strip()
            if code:
                ind = str(d.get("SecuritiesIndustryCode", "")).strip()
                out[code] = {"code": ind, "name": industry_name(ind)}
    except Exception:
        pass
    return out


# ── 凍結的產業分類（研究腳本用）──────────────────────────────────────────────
# 研究腳本要可重現，產業分類就不能每次即時下載：`price_snapshot.Snapshot.activate()`
# 會把快照裡的那一份設進來，之後本行程所有用到產業分類的地方（同業中位數、
# 強勢族群、單檔同業對照）都改用它。**App 從不呼叫 freeze_industry_map()**，
# 所以 App 的行為不變：`industry_map()` 就等於 `get_industry_map()`。
# ⚠️ 凍結的只有**分類**。`industry_pe()` 與 `industry_gross_margin()` 的中位數表
#    仍是今天的官方資料（而且有 st.cache_data），研究腳本不可以用它們；
#    回測要用 `pe_medians()` 餵當天的 point-in-time 數字。
_FROZEN_INDUSTRY = None


def freeze_industry_map(mapping):
    """固定本行程使用的產業分類；傳 None 解除。"""
    global _FROZEN_INDUSTRY
    _FROZEN_INDUSTRY = dict(mapping) if mapping is not None else None


def industry_map() -> dict:
    """目前生效的產業分類：有凍結版本就用它，否則即時抓（`get_industry_map`）。"""
    return _FROZEN_INDUSTRY if _FROZEN_INDUSTRY is not None else get_industry_map()


# 全市場（上市 1085 + 上櫃 891）約 1976 檔，批次財報約 1967 檔。
# 少於這個數字幾乎一定是某一邊的端點瞬斷，只拿到半套。
_MIN_FULL_MARKET = 1500


def _require_full_market(d, who):
    """
    半套快照**不可以**拿來算同業中位數 —— 寧可整個不算。

    ⚠️ 這兩個函式都被 `@st.cache_data(ttl=43200/10800)` 包著，
       所以一旦用半套資料算出中位數，那組錯的數字會被快取好幾個小時，
       而畫面上完全看不出異常。實際撞到過：上櫃那半邊沒回來時，
       電子零組件的同業中位數從 28.5 變成 30.7（＝只算上市的值），
       而 `lowpe` 策略的篩選與排序整個吃這個中位數。

    刻意用 raise 而不是回 {}：`st.cache_data` **不會快取例外**，
    所以下一次 rerun 會重試；回 {} 反而會把「算不出來」也快取起來。
    呼叫端（`attach_peer_metrics` / `ui.peer_pe_line`）都會接住，
    結果是同業那一行不顯示、`lowpe` 明講「算不出相對同業」，
    而不是拿一組偏掉的中位數去選股。
    """
    if len(d) < _MIN_FULL_MARKET:
        raise RuntimeError(
            f"{who}: 只拿到 {len(d)} 檔（預期 ≥{_MIN_FULL_MARKET}），"
            "資料來源可能瞬斷，不以半套資料計算同業中位數")


# 同業本益比至少要幾檔才顯示。桶子太小，中位數就是一兩檔說了算——
# 實測玻璃陶瓷全市場只有 5 檔，中位數 49.9 完全由極端值決定。
PEER_MIN_N = 10


def _median_by_industry(value_by_code, min_n=None) -> dict:
    """
    {產業: {median, n}} —— 產業分組取中位數的**唯一實作**。

    一律用中位數而非平均：單一極端值（聯發科 73 倍本益比）就能把平均拉歪。
    檔數不足 `min_n` 的產業直接不回傳，寧可不顯示也不要給一個由一兩檔
    決定的「同業水準」。
    """
    min_n = PEER_MIN_N if min_n is None else min_n
    ind = industry_map()
    buckets = {}
    for code, v in value_by_code.items():
        meta = ind.get(code)
        if not meta or meta["code"] in ("", "80") or v is None:   # 排除管理股票
            continue
        buckets.setdefault(meta["name"], []).append(v)
    return {n: {"median": stat.median(x), "n": len(x)}
            for n, x in buckets.items() if len(x) >= min_n}


def _peer_of(stock_id, value, table, mode) -> dict:
    """
    單檔對照的共用骨架。取不到分類、或同業檔數不足就回 {}。

    mode 決定「相對」怎麼表示，兩種單位不能混：
      "rel_pct" —— 相對**比例**（%）。用在本益比：27.6 vs 中位 27.0 ＝ +2%。
      "rel_pp"  —— 相對**百分點**。用在毛利率等本身就是比率的指標：
                   低毛利產業 8.3% → 12% 是 +45%，但實質只差 3.7 個百分點，
                   用比例會把低基期產業的差距誇大。
    """
    if not stock_id:
        return {}
    meta = industry_map().get(str(stock_id))
    if not meta:
        return {}
    row = table.get(meta["name"])
    if not row:
        return {}
    out = {"industry": meta["name"], "median": row["median"], "n": row["n"]}
    if value is not None:
        med = row["median"]
        if mode == "rel_pct":
            out["rel_pct"] = (value / med - 1) * 100 if med else None
        else:
            out["rel_pp"] = (value - med) * 100
    return out


@st.cache_data(ttl=43200, show_spinner=False)   # 12h —— 跟著財報走
def industry_gross_margin() -> dict:
    """
    各產業的毛利率中位數 —— {產業: {median(分數), n}}。

    為什麼一定要相對同業：毛利率**極度吃產業**。實測產業中位數
    生技醫療 41.0% vs 電子通路 8.3%，差 33 個百分點；個股層級
    台積電 67.0% vs 鴻海 6.2%。直接套全市場級距等於系統性地給
    半導體／生技加分、給通路組裝扣分——正是本專案量過四次的
    「多加一層濾網反而更差」。
    """
    from services.financials import get_bulk_fundamentals
    bulk = get_bulk_fundamentals()
    _require_full_market(bulk, "industry_gross_margin")
    return _median_by_industry(
        {c: v.get("gross_margin") for c, v in bulk.items()})


def peer_gross_margin(stock_id, gross_margin=None) -> dict:
    """
    這一檔的毛利率相對同業 —— {"industry", "median", "n", "rel_pp"}。

    `rel_pp` 的單位是**百分點**（percentage point）：毛利率 12% 而同業中位
    8.3% ＝ +3.7pp。用百分點而不是相對比例，是因為低毛利產業的比例變化會
    被放大（8.3% → 12% 是 +45%，但實質差距只有 3.7 個百分點）。

    金融業沒有毛利率，回 {}。
    """
    return _peer_of(stock_id, gross_margin, industry_gross_margin(), "rel_pp")


# 本益比超過這個倍數多半是獲利趨近於零的極端值，取中位數前先排掉。
_PE_CAP = 200


def pe_medians(pe_by_code, min_n=None) -> dict:
    """
    {產業: {median, n}} —— 由「一批本益比」算各產業中位數。

    **即時與回測共用這一個實作**：`industry_pe()` 餵今天的官方快照，
    回測引擎（`backtest_engine.ResearchData.rows`）餵每個換股日的 point-in-time 本益比。
    兩邊因此用同一套清理規則（排除非正值與 >_PE_CAP 倍）與同一個 `PEER_MIN_N`。

    ⚠️ 不要在回測裡自己再寫一份 —— 漲停的定義就是這樣漂移掉的
    （回測曾自己寫一份漲停判斷，見第五輪稽核；現在走 `backtest_engine.limit_up_at`）。
    """
    return _median_by_industry(
        {c: (p if (p is not None and 0 < p <= _PE_CAP) else None)
         for c, p in pe_by_code.items()}, min_n=min_n)


def rel_pe_pct(pe, median):
    """
    本益比相對同業中位數的百分比 —— **唯一實作**，便宜是負值
    （−40 ＝ 比同業便宜四成）。

    用相對比例而不是百分點（毛利率走的是百分點），因為本益比沒有上限、
    量級跨產業差很多：半導體中位 28 倍與金融 13.5 倍，差 5 倍與差 5 個「點」
    完全是兩回事。
    """
    if pe is None or pe <= 0 or not median:
        return None
    return (pe / median - 1) * 100


@st.cache_data(ttl=10800, show_spinner=False)
def industry_pe() -> dict:
    """
    各產業的本益比中位數 —— {產業名稱: {"median": float, "n": int}}。

    資料**全部來自已經在抓的兩份快照**（證交所／櫃買的官方本益比 +
    公開資訊觀測站的官方產業別），不新增任何請求。
    實測：1494 檔有本益比且可分類，落在 33 個產業。

    ⚠️ 一律用**中位數**，不要用平均：聯發科 73 倍一檔就能把半導體拉歪
    （160 檔的中位數是 26.6）。

    ⚠️ **只能顯示，不准進任何分數。** 本專案量過純低本益比持有 3 個月
    超額 −4.57%、t=−3.96，2026-09-15 才把估值移出體質分。「相對同業」這個
    版本從未回測過，讓它進計分等於把剛修掉的錯再犯一次。
    """
    from services.universe import get_full_market_snapshot
    snap = get_full_market_snapshot()
    _require_full_market(snap, "industry_pe")
    return pe_medians({c: v.get("pe") for c, v in snap.items()})


def peer_pe(stock_id, pe=None) -> dict:
    """
    這一檔的同業對照 —— {"industry", "median", "n", "rel_pct"}，取不到就回 {}。

    `pe` 由呼叫端傳入（它手上那個已經是官方來源的本益比），
    這裡不自己再查一次，免得同一檔在不同地方用到兩個本益比。

    同業檔數不足 PEER_MIN_N 時**寧可不顯示**，不要給一個由一兩檔決定的
    「同業水準」讓使用者誤以為有代表性。
    """
    return _peer_of(stock_id, pe if (pe is not None and pe > 0) else None,
                    industry_pe(), "rel_pct")


def analyse_sectors(rows, min_members=4):
    """
    以掃描結果（rows，須含 stock_id 與 potential.r60 等）計算族群動能。

    回傳 list，每個族群一筆：
      name / n / mom（族群中位數 60 日報酬）/ mom_20 / breadth（上漲比率）
      / median_trend（族群趨勢結構分中位數）/ members（成員 rows）
    依 mom 由高到低排序 —— 越前面代表族群越強勢。
    """
    ind = industry_map()
    buckets = {}
    for r in rows:
        meta = ind.get(r.get("stock_id"))
        if not meta or meta["code"] in ("", "80"):     # 排除管理股票
            continue
        buckets.setdefault(meta["name"], []).append(r)

    out = []
    for name, members in buckets.items():
        if len(members) < min_members:
            continue
        r60 = [(m.get("potential") or {}).get("r60") for m in members]
        r60 = [x for x in r60 if x is not None]
        r20 = [(m.get("potential") or {}).get("r20") for m in members]
        r20 = [x for x in r20 if x is not None]
        # ⚠️ 用趨勢結構分，不要用 `horizon["long"]`（舊的離散長線分）：
        #    深度分析過的 row 已經沒有那個鍵，會被整批濾掉，
        #    於是這個「中位數」實際上只算了沒被深度分析的那些股票。
        trends = [m.get("trend_score") for m in members]
        trends = [x for x in trends if x is not None]
        if not r60:
            continue
        out.append({
            "name": name,
            "n": len(members),
            "mom": stat.median(r60),
            "mom_20": stat.median(r20) if r20 else None,
            "breadth": sum(1 for x in r60 if x > 0) / len(r60) * 100,
            "median_trend": stat.median(trends) if trends else None,
            "members": members,
        })
    out.sort(key=lambda s: -s["mom"])
    return out
