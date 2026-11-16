"""
價格快照 —— 研究腳本的**唯一**資料來源。App 的即時掃描不走這裡。

## 為什麼要有

本專案量過「跨 run 的雜訊比模型差異還大」（同一模型三次執行全距 0.6~0.76%），
原因是每次即時下載拿到的都是另一份資料：
  · yfinance 每次下載成功的股票不同，連同一天連抓兩次，還原價也只有約八成逐位元相同；
  · 除權息會改寫整段還原價；
  · 上市清單、成交金額排序、產業分類每天都在變；
  · 融資與估值資料當天抓不抓得到，取決於證交所當下有沒有限流。
先前的對策是「只在同一次執行內比較」，那只是繞開問題。凍結資料才是解法：
同一份快照、同一組參數，結果逐位元相同，跨 run 比較才重新有意義。

## 怎麼用

    python3 build_price_snapshot.py                     # 建立（完整歷史，上市＋上櫃＋指數）
    python3 strategy_comparison.py                      # 研究腳本預設讀最新的一份
    python3 strategy_comparison.py --snapshot 20261021-1830   # 指定某一份

快照放在 `.pricesnap/<建立時間>/`（不進版控，約 150 MB）：

    manifest.json          建立時間、資料截止日、套件版本、各市場代號清單（依建立當日
                           成交金額排序）、每檔起訖日與上市日期、日曆檢查、
                           研究網格的資券命中率、各檔的 sha256 與大小、整份內容的雜湊
    prices_listed.parquet  長表：code, date, open, high, low, close, adj_close, volume
    prices_otc.parquet     （同上）
    bench.parquet          ^TWII、0050.TW、006208.TW：symbol, date, 其餘欄位同上
    industry.json          建立當日的產業分類（services.sector.get_industry_map 的輸出）
    histcache/             建立當時 `.histcache/` 頂層 *.json 的副本（估值、資券、財報快照；
                           讀取端也只讀這些）。建立時會先把研究網格要用的資券日期抓齊

`Snapshot.activate()`（`open_snapshot()` 預設會呼叫）把產業分類與 `.histcache` 都換成
快照裡的版本：研究腳本執行期間不連網、不寫檔，查不到的日期記在
`histdata.frozen_misses()`，由腳本寫進輸出。

## 與即時下載的關係

`Snapshot.history(codes, period="5y")` 與 `services.universe.download_history_bulk(codes, period="5y")`
**結構相同、數值相同到 Yahoo 本身的雜訊為止**：

  · 還原權值 OHLC 與 yfinance `auto_adjust=True` 同一個算法（原始價 × adj_close/close，
    Close 就是 adj_close，成交量不動），還原後丟掉 O/H/L/C/V 全為空值或 0 的列（同 yfinance）；
  · 各股自己的交易日、`dropna(how="all")`、少於 150 列的不回傳；
  · 依代號排序（快取路徑會先 `sorted(codes)`，百分位排名遇到同分時與順序有關）。

實測（2026-10-21，上市 1083 檔）：日期索引與成交量完全相同；OHLC 最大相對差 6.5e-7，
與即時路徑自己連抓兩次的差距同一量級（Yahoo 每次回傳的 adjclose 有 float32 等級的雜訊）。
成交量一律是 float64；即時路徑會依同批其他股票有無缺日，而在 int64 與 float64 之間變動，
實測不影響任何計算。

`period` 的起點以「建立日期」往回推，與建立當天即時下載同義；**建立當天的 K 棒不收**
（實測 16:43 建立時，Yahoo 之後還修正了當天的最低價），所以資料截止日是前一個交易日。

## ⚠️ 已知的資料限制（快照原樣保存，沒有修正）

  · **成交量單位**：Yahoo 有不少股票早年的成交量大了 1000 倍（2330 在 2006 年以前約
    10^10.7 股／日）。曾試過啟發式修正，與證交所官方成交量比對後召回率只有約一成、
    近五年還會誤判真實爆量，所以不提供。拉長到早年歷史時，流動性篩選要改用官方成交量。
  · **轉上市前的歷史**：從上櫃轉上市的股票，`.TW` 序列包含它在上櫃時期的資料。
    manifest 存了每檔的上市日期（`listing_date`），需要時自行排除。
  · **補值的假交易日**：Yahoo 早年在休市日補了收盤價不變、幾乎零成交的列。
    manifest 的 `calendar_extra_days` 列出不在 ^TWII 日曆裡的日期。
  · **生存者偏誤**：清單是建立當天仍掛牌的公司，期間內已下市者不在快照裡。
"""

import datetime as _dt
import hashlib
import json
import os
import platform
import shutil
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

SNAP_ROOT = Path(__file__).resolve().parent.parent / ".pricesnap"
SCHEMA_VERSION = 2

# 與 services.universe._do_download 相同的最低列數
MIN_ROWS = 150

PRICE_COLS = ["open", "high", "low", "close", "adj_close", "volume"]
_YF_COLS = {"Open": "open", "High": "high", "Low": "low", "Close": "close",
            "Adj Close": "adj_close", "Volume": "volume"}
SUFFIX = {"listed": ".TW", "otc": ".TWO"}
BENCH_SYMBOLS = ("^TWII", "0050.TW", "006208.TW")

# 下載不到的代號超過 max(5 檔, 0.5%) 就不建（除非 --allow-missing）——
# yfinance 會把個股的錯誤（包括限流）吞掉、download() 本身不拋例外，
# 不擋的話，半套快照會靜靜成為所有研究腳本的預設資料。
MISSING_MAX_N = 5
MISSING_MAX_SHARE = 0.005

_LISTING_API = {
    "listed": ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", "公司代號", "上市日期"),
    "otc": ("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
            "SecuritiesCompanyCode", "DateOfListing"),
}
_UA = {"User-Agent": "Mozilla/5.0"}
_TAIPEI = _dt.timezone(_dt.timedelta(hours=8))


class SnapshotMissing(FileNotFoundError):
    """找不到指定（或任何）價格快照，或快照裡沒有要的東西。訊息裡會講怎麼處理。"""


# ════════════════════════════════════════════════════════════════════════
# 讀取
# ════════════════════════════════════════════════════════════════════════

def available():
    """已建立的完整快照 id（由舊到新）。暫存中（點開頭）或沒有 manifest 的都不算。"""
    if not SNAP_ROOT.exists():
        return []
    return sorted(p.name for p in SNAP_ROOT.iterdir()
                  if p.is_dir() and not p.name.startswith(".")
                  and (p / "manifest.json").exists())


def default_snapshot_id(ids=None):
    """
    沒指定時用哪一份：**有證交所官方快照就用資料截止日最新的官方快照**，沒有才用最新的一份。
    官方快照含已下市公司；只按 id 排序的話，之後重建一份 Yahoo 快照就會悄悄變成預設，
    研究結果又回到只有存活公司的樣本；按截止日排，之後建一份 --asof 很早的官方快照也不會變成預設。
    """
    ids = available() if ids is None else ids
    official = []
    for i in ids:
        mf = SNAP_ROOT / i / "manifest.json"
        if mf.exists():
            m = json.loads(mf.read_text(encoding="utf-8"))
            if m.get("source_kind") == "twse":
                official.append((m.get("asof") or "", i))
    if official:
        return max(official)[1]           # 資料截止日最新的那份；同一天就取最後建的
    return ids[-1] if ids else None


def open_snapshot(snapshot_id=None, activate=True):
    """
    開啟一份快照（預設：最新的官方快照，沒有官方快照才用最新的一份，見 `default_snapshot_id`）。

    activate=True 會把產業分類與 `.histcache`（估值、資券）都換成快照裡的版本，
    研究腳本執行期間就不會再即時下載任何東西。
    """
    ids = available()
    if not ids:
        raise SnapshotMissing(
            "找不到價格快照。研究腳本不再即時下載資料，請先建立一份：\n"
            "    python3 build_price_snapshot.py")
    sid = snapshot_id or default_snapshot_id(ids)
    if sid not in ids:
        raise SnapshotMissing(f"沒有 {sid} 這份價格快照；現有：{', '.join(ids)}")
    snap = Snapshot(SNAP_ROOT / sid)
    problems = verify_files(snap, deep=False)      # 檔案集合與大小：快速，每次開啟都查
    if problems:
        print(f"⚠️ 價格快照 {sid} 和它的 manifest 對不上（{'；'.join(problems[:5])}），"
              f"研究結果不能當成這份快照的結果。用 build_price_snapshot.py --check 細查。",
              file=sys.stderr)
    gaps = {m: len(v.get("missing") or []) for m, v in snap.manifest["markets"].items()}
    if any(gaps.values()):
        print(f"⚠️ 價格快照 {sid} 有下載不到的代號："
              + "、".join(f"{m} {n} 檔" for m, n in gaps.items() if n)
              + "（清單見 manifest.json）", file=sys.stderr)
    if activate:
        snap.activate()
    return snap


def add_cli_arg(parser):
    """研究腳本共用的 `--snapshot` 參數。"""
    parser.add_argument(
        "--snapshot", default=None,
        help="價格快照 id（.pricesnap/ 底下的資料夾名；預設用最新的證交所官方快照，沒有才用最新的一份）")


def _period_start(ref_date, period):
    """
    yfinance 的 period 字串 → 起始日（含）。

    只支援研究腳本用得到的形式：'Ny'、'Nmo'、'max'。
    yfinance 的 'Nd' 是交易日而不是日曆日，這裡刻意不支援，免得語意被誤用。
    """
    if period is None or period == "max":
        return None
    p = str(period).strip().lower()
    try:
        if p.endswith("mo"):
            return ref_date - pd.DateOffset(months=int(p[:-2]))
        if p.endswith("y"):
            return ref_date - pd.DateOffset(years=int(p[:-1]))
    except ValueError:
        pass
    raise ValueError(f"不支援的 period：{period!r}（可用 'Ny'、'Nmo'、'max'）")


def _to_yf_frame(g, with_raw=False):
    """
    長表的一檔 → 與 yfinance `auto_adjust=True` 下載結果同構的 DataFrame。

    還原算法照 yfinance.utils.auto_adjust：ratio = Adj Close / Close，
    Open/High/Low 乘上 ratio，Close 換成 Adj Close，Volume 不動；
    之後照 yfinance.scrapers.history 丟掉 O/H/L/C/V 全為空值或 0 的列，
    再照 services.universe._do_download 做 dropna(how="all")。

    with_raw=True 時另外回傳**未還原**的收盤（與 DataFrame 同一批列）。
    ⚠️ 還原價的過去值會被「之後才發的股利」往下調，所以「收盤 × 成交量」這種
       看絕對金額的量（股票池排序）要用未還原的收盤，否則會用到未來資訊。
    """
    close = g["close"].to_numpy(dtype=float)
    adj = g["adj_close"].to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = adj / close
    d = pd.DataFrame(
        {"Open": g["open"].to_numpy(dtype=float) * ratio,
         "High": g["high"].to_numpy(dtype=float) * ratio,
         "Low": g["low"].to_numpy(dtype=float) * ratio,
         "Close": adj,
         "Volume": g["volume"].to_numpy(dtype=float)},
        index=pd.DatetimeIndex(g["date"].to_numpy(), name="Date"))
    d.columns.name = "Price"
    raw = close
    vals = d.to_numpy()
    empty = (np.isnan(vals) | (vals == 0)).all(axis=1)
    if empty.any():
        d = d[~empty]
        raw = raw[~empty]
    out = d.dropna(how="all")
    if not with_raw:
        return out
    keep = d.notna().any(axis=1).to_numpy()
    return out, pd.Series(raw[keep], index=out.index, name="RawClose")


class Snapshot:
    """一份凍結的價格快照。用 `open_snapshot()` 取得。"""

    def __init__(self, path):
        self.path = Path(path)
        mf = self.path / "manifest.json"
        if not mf.exists():
            raise SnapshotMissing(f"{self.path} 不是完整的價格快照（缺 manifest.json）")
        self.manifest = json.loads(mf.read_text(encoding="utf-8"))
        self.id = self.manifest["id"]
        self.built_date = pd.Timestamp(self.manifest["built_date"])
        self.asof = pd.Timestamp(self.manifest["asof"])
        self._bench = None
        self._industry = None
        self._industry_pre = None

    def markets(self):
        return list(self.manifest["markets"])

    def _market(self, market):
        if market not in self.manifest["markets"]:
            raise SnapshotMissing(f"快照 {self.id} 沒有 {market!r} 市場；"
                                  f"現有：{', '.join(self.markets())}")
        return self.manifest["markets"][market]

    def pool(self, n=0, market="listed"):
        """
        下載池 —— 取代 `backtest_stats.listed_pool()`：建立當日的代號清單，
        依建立當日的成交金額排序。`n<=0` 回傳全部。

        ⚠️ 與 `listed_pool` 一樣是「建立當天」的清單，所以池子開越大、前視偏誤越小；
        真正決定每期可投資範圍的是 `pit_universe()`。
        """
        ranked = self._market(market)["codes_ranked"]
        return list(ranked) if not n or n <= 0 else list(ranked[:n])

    def history(self, codes, period="5y", market="listed", min_rows=MIN_ROWS):
        """
        {code: DataFrame[Open, High, Low, Close, Volume]}，與
        `download_history_bulk(codes, period)` 同構（見模組說明）。

        只讀需要的列（parquet 依代號與日期過濾），不把整份 25 年的長表留在記憶體。
        """
        self._market(market)
        want = sorted({str(c) for c in codes})
        if not want:
            return {}
        filters = [("code", "in", want)]
        start = _period_start(self.built_date, period)
        if start is not None:
            filters.append(("date", ">=", start))
        t = pd.read_parquet(self.path / f"prices_{market}.parquet", filters=filters)
        got = {}
        for code, g in t.groupby("code", sort=True):
            d = _to_yf_frame(g)
            if len(d) >= min_rows and d["Close"].notna().sum() >= min_rows:
                got[str(code)] = d
        return got

    def raw_closes(self, codes, period="5y", market="listed", min_rows=MIN_ROWS):
        """
        {code: 未還原收盤 Series}，與 `history()` 同一批代號、同一批列（索引相同）。

        研究用的價格是還原權值的（股利、分割都調整過），算報酬沒問題；
        但「收盤 × 成交量」這種絕對金額，過去的值會被之後才發的股利往下調，
        用它排股票池就是前視。股票池的成交金額要用這裡的未還原收盤。
        """
        self._market(market)
        want = sorted({str(c) for c in codes})
        if not want:
            return {}
        filters = [("code", "in", want)]
        start = _period_start(self.built_date, period)
        if start is not None:
            filters.append(("date", ">=", start))
        t = pd.read_parquet(self.path / f"prices_{market}.parquet", filters=filters)
        got = {}
        for code, g in t.groupby("code", sort=True):
            d, raw = _to_yf_frame(g, with_raw=True)
            if len(d) >= min_rows and d["Close"].notna().sum() >= min_rows:
                got[str(code)] = raw
        return got

    def official_pe(self, codes, period="5y", market="listed", min_rows=MIN_ROWS):
        """
        {code: 證交所每日本益比 Series}，與 `history()` 同一批代號、同一批列（索引相同）。
        只有官方快照有（每日收盤行情的「本益比」欄，與 BWIBBU 逐筆相同）；虧損或沒有成交是 nan。
        Yahoo 快照回空 dict —— 呼叫端退回 EPS 時間軸。
        """
        if not self.official:
            return {}
        self._market(market)
        want = sorted({str(c) for c in codes})
        if not want:
            return {}
        filters = [("code", "in", want)]
        start = _period_start(self.built_date, period)
        if start is not None:
            filters.append(("date", ">=", start))
        t = pd.read_parquet(self.path / f"prices_{market}.parquet", filters=filters)
        got = {}
        for code, g in t.groupby("code", sort=True):
            d = _to_yf_frame(g)
            if len(d) >= min_rows and d["Close"].notna().sum() >= min_rows:
                pe = g.set_index("date")["pe"].astype(float)
                pe.index = pd.DatetimeIndex(pe.index)
                got[str(code)] = pe.where(pe > 0).reindex(d.index)
        return got

    def zero_volume_counts(self, period="5y", market="listed"):
        """
        每個交易日：快照裡**全部**代號中有 K 棒的檔數（has）與其中成交量為 0 的檔數（zero）。
        回測引擎用它判斷 Yahoo 的資料缺口日 —— 要看全市場，不能只看這次載入的那幾檔，
        否則用 --pool 只載入少數股票時，缺口日會因為檔數不夠而被誤當成停牌。
        （與 history() 同一個空列規則：O/H/L/C/V 全為空值或 0 的列不算。）
        """
        self._market(market)
        filters = []
        start = _period_start(self.built_date, period)
        if start is not None:
            filters.append(("date", ">=", start))
        t = pd.read_parquet(self.path / f"prices_{market}.parquet",
                            columns=["code", "date", "open", "high", "low", "close", "volume"],
                            filters=filters or None)
        vals = t[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
        t = t[~(np.isnan(vals) | (vals == 0)).all(axis=1)]
        g = t.groupby("date")["volume"]
        out = pd.DataFrame({"has": g.size(), "zero": g.apply(lambda v: int((v == 0).sum()))})
        out.index = pd.DatetimeIndex(out.index)
        return out.sort_index()

    def index(self, symbol="^TWII", period="5y"):
        """指數／ETF 的日線（還原權值），格式同 `history()` 的單檔。'0050' 與 '0050.TW' 都可以。"""
        if self._bench is None:
            self._bench = pd.read_parquet(self.path / "bench.parquet")
        t = self._bench
        names = [symbol] if (symbol.startswith("^") or "." in symbol) else [symbol, symbol + ".TW"]
        for s in names:
            g = t[t["symbol"] == s]
            if len(g):
                break
        else:
            raise KeyError(f"快照 {self.id} 裡沒有 {symbol}；有：{', '.join(BENCH_SYMBOLS)}")
        start = _period_start(self.built_date, period)
        if start is not None:
            g = g[g["date"] >= start]
        return _to_yf_frame(g)

    def industry_map(self, date=None):
        """
        產業分類 {stock_id: {'code', 'name'}}。date 有給、而且早於 2007-07-02 證交所拆分類那天時，
        回傳拆分以前的分類：21～22 併回 07 化學生技醫療、24～31 併回 13 電子工業（`PRE_SPLIT_PARENT`）。
        那時候只有這些總類，族群動能與同業本益比用當年存在的分類算才是 point-in-time；
        用現在的細分類會讓「其他電子」在 2005～2006 年有一半成員是之後下市的公司（用未來資訊分組）。
        """
        if self._industry is None:
            self._industry = json.loads(
                (self.path / "industry.json").read_text(encoding="utf-8"))
        if date is None or pd.Timestamp(date) >= pd.Timestamp(INDUSTRY_SPLIT_DATE):
            return self._industry
        if self._industry_pre is None:
            self._industry_pre = {c: ({"code": PRE_SPLIT_PARENT[v["code"]],
                                       "name": PRE_SPLIT_NAMES[PRE_SPLIT_PARENT[v["code"]]]}
                                      if v.get("code") in PRE_SPLIT_PARENT else v)
                                  for c, v in self._industry.items()}
        return self._industry_pre

    @property
    def official(self):
        """證交所官方行情建的快照（含已下市公司；零成交量就是沒有成交，沒有 Yahoo 的資料缺口）。"""
        return self.manifest.get("source_kind") == "twse"

    def delisted(self, market="listed"):
        """{code: 'YYYY-MM-DD'} 終止上市日期。只有官方快照有；Yahoo 快照只有仍掛牌的公司，回空 dict。"""
        return dict(self._market(market).get("delisted") or {})

    def listing_dates(self, market="listed"):
        """{code: 'YYYY-MM-DD'} 建立當日官方清單上的上市（上櫃）日期；抓不到時是空 dict。"""
        return dict(self._market(market).get("listing_date") or {})

    def activate(self):
        """把產業分類與 `.histcache` 換成快照版本（只影響本行程；App 不會呼叫）。"""
        from services.sector import freeze_industry_map
        from services import histdata
        freeze_industry_map(self.industry_map())
        histdata.freeze_cache(self.path / "histcache")
        return self

    def describe(self):
        """寫進研究輸出 JSON 的資料版本說明 —— 有了它，數字才知道是哪份資料算的。"""
        m = self.manifest
        return {
            "id": self.id,
            "source_kind": m.get("source_kind", "yahoo"),
            "built_at": m["built_at"],
            "asof": m["asof"],
            "content_sha256": m.get("content_sha256"),
            "yfinance": m["packages"].get("yfinance"),
            "codes": {k: {"requested": v["n_requested"], "with_data": v["n_with_data"],
                          "missing": len(v.get("missing") or []),
                          "only_after_cutoff": len(v.get("only_after_cutoff") or [])}
                      for k, v in m["markets"].items()},
        }


def frozen_inputs_note():
    """
    研究輸出用：凍結模式下查不到的估值／資券日期。空 dict 代表沒有缺。

    缺的日期會讓相關模型改用較少的資料 —— 一定要寫進輸出，
    不能讓「資料不足」偽裝成「因子無效」。
    """
    from services import histdata
    return {k: {"n": len(v), "dates": v[:50]} for k, v in histdata.frozen_misses().items() if v}


# ════════════════════════════════════════════════════════════════════════
# 研究網格：建立快照時預抓這些日期的資券，研究腳本開跑時再檢查一次命中率
# ════════════════════════════════════════════════════════════════════════

# 各研究腳本的預設網格（MIN_HISTORY=260、最長持有 60 日、下載窗 5 年，與腳本相同）。
# 只列會用到資券的那幾支：backtest_research 的預設與 3 年版（App 的 main_3y），
# factor_model_research 的預設（與 3 年版是同一組日期）。
RESEARCH_GRIDS = (
    ("backtest_research 預設（2 年、每 10 日）", 2.0, 10),
    ("backtest_research --years 3 --every 5／factor_model_research 預設", 3.0, 5),
)
GRID_MIN_HISTORY = 260
GRID_MAX_FWD = 60
GRID_PERIOD = "5y"

# 換股日的資券（或估值）命中率低於這個值，研究腳本就不輸出依賴它的模型
INPUT_MIN_COVERAGE = 0.9


def grid_calendar(long, built_date, period=GRID_PERIOD, min_rows=MIN_ROWS,
                  min_len=GRID_MIN_HISTORY + GRID_MAX_FWD):
    """
    研究腳本實際用的日期軸：下載窗內、通過 ≥150 列與 ≥ MIN_HISTORY+最長持有 列的
    個股，其交易日的聯集（＝腳本裡的 `common`）。不能用 ^TWII 的日曆 —— 兩者有時差一天。
    """
    start = _period_start(pd.Timestamp(built_date), period)
    sub = long if start is None else long[long["date"] >= start]
    days = set()
    for _, g in sub.groupby("code", sort=False):
        d = _to_yf_frame(g)
        if (len(d) >= min_rows and d["Close"].notna().sum() >= min_rows
                and len(d) >= min_len):
            days.update(d.index)
    return pd.DatetimeIndex(sorted(days))


def grid_dates(common, years, every, min_history=GRID_MIN_HISTORY, max_fwd=GRID_MAX_FWD):
    """與研究腳本相同的換股日：range(max(MIN_HISTORY, len−years×252), len−最長持有−1, every)。"""
    start_i = max(min_history, len(common) - int(years * 252))
    end_i = len(common) - max_fwd - 1
    return [common[i] for i in range(start_i, end_i, every)]


# ════════════════════════════════════════════════════════════════════════
# 建立
# ════════════════════════════════════════════════════════════════════════

def _ranked_codes(market):
    """建立當日的代號清單，依當日成交金額排序（與 listed_pool 同一個排序法）。"""
    if market == "listed":
        from services.backtest_stats import listed_pool
        ranked = listed_pool(0)
    else:
        from services.universe import get_otc_snapshot
        snap = get_otc_snapshot()
        ranked = [c for c, _ in sorted(snap.items(),
                                       key=lambda kv: -(kv[1].get("turnover") or 0))]
    if not ranked:
        # 官方清單抓不到時寧可整個失敗 —— 半套清單建出來的快照會靜靜少掉一大塊市場
        raise RuntimeError(f"{market} 的官方代號清單是空的（API 失敗？），停止建立")
    return ranked


def _industry_map_checked(log, tries=3):
    from services.sector import get_industry_map
    for attempt in range(tries):
        imap = get_industry_map()
        if len(imap) >= 1500:          # 上市＋上櫃約 1990 檔；少很多幾乎一定是某一邊瞬斷
            return imap
        get_industry_map.clear()       # st.cache_data 會把半套結果快取起來
        log(f"    產業分類只有 {len(imap)} 筆，{5 * (attempt + 1)} 秒後重抓")
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("產業分類一直只拿到半套，停止建立")


def _listing_dates(market, log, tries=3):
    """官方公司基本資料裡的上市（上櫃）日期。抓不到不擋建立，只是 manifest 留空。"""
    import requests
    url, kcode, kdate = _LISTING_API[market]
    for attempt in range(tries):
        try:
            rows = requests.get(url, timeout=40, headers=_UA).json()
            out = {}
            for r in rows:
                code = str(r.get(kcode, "")).strip()
                d = str(r.get(kdate, "")).strip()
                if code and len(d) == 8 and d.isdigit():
                    out[code] = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            if out:
                return out
        except Exception:
            pass
        time.sleep(3 * (attempt + 1))
    log(f"    ⚠️ {market} 上市日期抓不到，manifest 留空（不影響價格）")
    return {}


def _yf_fetch(tickers, log, tries=3):
    import yfinance as yf
    for attempt in range(tries):
        try:
            return yf.download(tickers, period="max", auto_adjust=False,
                               actions=False, group_by="ticker", threads=True,
                               progress=False)
        except Exception as e:                      # 網路層級的錯誤才會拋到這裡
            wait = 10 * (attempt + 1)
            log(f"    下載失敗（{type(e).__name__}），{wait} 秒後重試")
            time.sleep(wait)
    return None


def _yf_errors():
    """yfinance 最近一次 download() 的個股錯誤。⚠️ 每次 download() 開頭都會被清空。"""
    try:
        import yfinance.shared as yfs
        return dict(getattr(yfs, "_ERRORS", {}) or {})
    except Exception:
        return {}


def _split_download(data, tickers):
    """yf.download 的結果 → {ticker: 原始欄位 DataFrame}（各自 dropna(how='all')）。"""
    out = {}
    if data is None or data.empty:
        return out
    multi = isinstance(data.columns, pd.MultiIndex)
    lvl0 = set(data.columns.get_level_values(0)) if multi else set()
    for tk in tickers:
        if multi:
            if tk not in lvl0:
                continue
            d = data[tk]
        elif len(tickers) == 1:
            d = data
        else:
            continue
        if not set(_YF_COLS).issubset(d.columns):
            continue
        d = d.rename(columns=_YF_COLS)[PRICE_COLS].dropna(how="all")
        if len(d):
            out[tk] = d
    return out


def _download(tickers, chunk, log):
    """
    全部歷史。漏掉的用更小的批次、更長的間隔再補兩輪（yfinance 遇到限流
    不會拋例外，只會讓那幾檔是空的）。回傳 (frames, 仍缺的 tickers, 錯誤訊息)。

    錯誤訊息每批都要立刻收：yfinance 每次 download() 開頭都會清空它。
    """
    got, errs = {}, {}

    def fetch(part):
        got.update(_split_download(_yf_fetch(part, log), part))
        for tk, msg in _yf_errors().items():
            errs[tk] = str(msg)[:160]

    for i in range(0, len(tickers), chunk):
        fetch(tickers[i:i + chunk])
        log(f"    {min(i + chunk, len(tickers))}/{len(tickers)}，已取得 {len(got)} 檔")
    for size, pause in ((20, 15), (5, 60)):
        miss = [t for t in tickers if t not in got]
        if not miss:
            break
        log(f"    補抓 {len(miss)} 檔（每批 {size}，先等 {pause} 秒）")
        time.sleep(pause)
        for i in range(0, len(miss), size):
            fetch(miss[i:i + size])
    miss = [t for t in tickers if t not in got]
    return got, miss, {t: errs[t] for t in miss if t in errs}


def _to_long(frames, key_name, strip, cutoff):
    """{ticker: 原始欄位} → 依 (key, date) 排序的長表；cutoff 當天（含）以後的列不收。"""
    rows = []
    for tk, d in frames.items():
        idx = d.index
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_convert("Asia/Taipei").tz_localize(None)
        x = d.copy()
        x.index = pd.DatetimeIndex(idx, name="date").normalize()
        x = x[x.index < cutoff]
        if not len(x):
            continue
        x = x.reset_index()
        x.insert(0, key_name, tk[:-len(strip)] if strip and tk.endswith(strip) else tk)
        rows.append(x[[key_name, "date"] + PRICE_COLS])
    if not rows:
        return pd.DataFrame({c: [] for c in [key_name, "date"] + PRICE_COLS})
    out = pd.concat(rows, ignore_index=True)
    out[key_name] = out[key_name].astype(str)
    out["date"] = pd.to_datetime(out["date"])
    for c in PRICE_COLS:
        out[c] = out[c].astype(float)
    return out.sort_values([key_name, "date"], kind="mergesort").reset_index(drop=True)


def _prefetch_margin(days, log, pause=1.0):
    """
    把指定交易日的證交所資券快照抓進專案的 `.histcache/`（之後一起凍結進快照）。
    已快取的日期跳過；每次請求後都停一下，失敗的日期最後用更長的間隔再補一輪。
    回傳 {"days", "fetched", "failed", "failed_dates"}。
    """
    from services import histdata
    todo = [d for d in days if histdata._load("mgn", d) is None]
    log(f"    資券：{len(days)} 個交易日，其中 {len(todo)} 個要抓")
    failed = []
    for k, d in enumerate(todo, 1):
        if not histdata.margin_snapshot(d):
            failed.append(d)
        time.sleep(pause)
        if k % 50 == 0:
            log(f"    資券 {k}/{len(todo)}，失敗 {len(failed)}")
    if failed:
        log(f"    資券補抓 {len(failed)} 個（先等 30 秒，之後每次間隔 {pause * 3:.0f} 秒）")
        time.sleep(30)
        still = []
        for d in failed:
            if not histdata.margin_snapshot(d):
                still.append(d)
            time.sleep(pause * 3)
        failed = still
    return {"days": len(days), "fetched": len(todo) - len(failed),
            "failed": len(failed), "failed_dates": failed[:100]}


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _packages():
    out = {"python": platform.python_version()}
    for mod in ("yfinance", "pandas", "numpy", "pyarrow"):
        try:
            out[mod] = __import__(mod).__version__
        except Exception:
            out[mod] = None
    return out


def _content_hash(manifest):
    """
    整份快照的內容雜湊：檔案清單（各檔 sha256 與大小）＋ manifest 裡會影響結果的欄位
    （代號清單與排序、上市日期…）。研究輸出記的就是它，兩次執行雜湊相同才可比。
    """
    # 名稱與建立時刻不影響內容；建立「日期」會影響（5 年窗的起點錨在它上面），要算進去
    core = {k: v for k, v in manifest.items() if k not in ("content_sha256", "built_at", "id")}
    return hashlib.sha256(json.dumps(core, sort_keys=True, ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


def _clean_stale_partials(log, max_age_hours=24):
    """之前失敗留下、超過一天的暫存資料夾（點開頭、.partial 結尾）清掉。"""
    if not SNAP_ROOT.exists():
        return
    now = time.time()
    for p in SNAP_ROOT.iterdir():
        if p.is_dir() and p.name.startswith(".") and p.name.endswith(".partial"):
            if now - p.stat().st_mtime > max_age_hours * 3600:
                shutil.rmtree(p, ignore_errors=True)
                log(f"    清掉舊的暫存資料夾 {p.name}")


def build(markets=("listed", "otc"), chunk=100, allow_missing=False,
          margin_years=0.0, skip_margin=False, log=print):
    """
    下載完整歷史、寫成一份新快照，回傳 `Snapshot`。

    · id ＝建立時間（台北時間 YYYYMMDD-HHMM），不會覆蓋任何既有快照；
    · 建立當天的 K 棒不收（盤後數小時內 Yahoo 仍可能修正）；
    · 先抓會快速失敗的東西（代號清單、產業分類、上市日期、指數），再做長時間下載；
    · 下載不到的代號超過容許值就整個停止，除非 allow_missing；
    · 預設會把研究腳本預設網格要用的資券日期抓齊（`RESEARCH_GRIDS`，約一兩百次請求，
      已快取的跳過）；margin_years>0 則抓近 N 年的每個交易日；skip_margin 全部不抓；
    · 先寫進點開頭的暫存資料夾（名稱含行程編號），全部成功才改名；
      失敗時刪掉暫存資料夾 —— 不會留下可被讀到的半套快照，也不會留垃圾。
    """
    bad = [m for m in markets if m not in SUFFIX]
    if bad or not markets:
        raise ValueError(f"不認得的市場：{bad or markets}；可用 {', '.join(SUFFIX)}")
    now = _dt.datetime.now(_TAIPEI)
    sid = now.strftime("%Y%m%d-%H%M")
    out_dir = SNAP_ROOT / sid
    if out_dir.exists():
        raise FileExistsError(f"{out_dir} 已存在（同一分鐘內重建？）；稍候再試")
    SNAP_ROOT.mkdir(parents=True, exist_ok=True)
    _clean_stale_partials(log)
    tmp = SNAP_ROOT / f".{sid}.{os.getpid()}.partial"
    (tmp / "histcache").mkdir(parents=True)
    try:
        snap = _build_into(tmp, out_dir, sid, now, markets, chunk, allow_missing,
                           margin_years, skip_margin, log)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return snap


def _build_into(tmp, out_dir, sid, now, markets, chunk, allow_missing,
                margin_years, skip_margin, log):
    cutoff = pd.Timestamp(now.date())
    manifest = {
        "schema": SCHEMA_VERSION,
        "id": sid,
        "built_at": now.isoformat(timespec="seconds"),
        "built_date": now.date().isoformat(),
        "cutoff": f"不收 {now.date().isoformat()}（建立當天）及以後的 K 棒",
        "packages": _packages(),
        "source": "yfinance download(period='max', auto_adjust=False, actions=False)",
        "markets": {},
    }

    log("① 代號清單、產業分類、上市日期、指數")
    ranked = {m: _ranked_codes(m) for m in markets}
    imap = _industry_map_checked(log)
    listing = {m: _listing_dates(m, log) for m in markets}
    bframes, bmissing, berrs = _download(list(BENCH_SYMBOLS), len(BENCH_SYMBOLS), log)
    if bmissing:
        raise RuntimeError(f"指數／ETF 下載失敗：{bmissing} {berrs}")
    bench = _to_long(bframes, "symbol", None, cutoff)
    twii_days = pd.DatetimeIndex(sorted(bench.loc[bench["symbol"] == "^TWII", "date"].unique()))

    longs = {}
    for m in markets:
        sfx = SUFFIX[m]
        log(f"② {m}：下載 {len(ranked[m])} 檔完整歷史")
        frames, missing, errs = _download([c + sfx for c in ranked[m]], chunk, log)
        long = _to_long(frames, "code", sfx, cutoff)
        if long.empty:
            raise RuntimeError(f"{m} 一檔資料都沒拿到，停止建立")
        tol = max(MISSING_MAX_N, int(len(ranked[m]) * MISSING_MAX_SHARE))
        if len(missing) > tol and not allow_missing:
            raise RuntimeError(
                f"{m} 有 {len(missing)} 檔下載不到（容許 {tol}）：{missing[:15]}…\n"
                f"多半是 Yahoo 限流，過一陣子再建；確定要建半套請加 --allow-missing")
        long.to_parquet(tmp / f"prices_{m}.parquet", index=False, compression="zstd")
        longs[m] = long
        have = set(long["code"].unique())
        cut_only = sorted(tk[:-len(sfx)] for tk in frames if tk[:-len(sfx)] not in have)
        g = long.groupby("code")["date"]
        first, last = g.min(), g.max()
        days = pd.DatetimeIndex(sorted(long["date"].unique()))
        # 只在 ^TWII 有資料的期間比對（Yahoo 的 ^TWII 從 1997 年才開始，更早的日子無從判斷）
        covered = days[days >= twii_days.min()] if len(twii_days) else days[:0]
        extra = covered.difference(twii_days)
        manifest["markets"][m] = {
            "codes_ranked": ranked[m],
            "n_requested": len(ranked[m]),
            "n_with_data": len(have),
            "missing": [t[:-len(sfx)] for t in missing],
            "missing_errors": errs,
            "only_after_cutoff": cut_only,
            "rows": int(len(long)),
            "first_last": {c: [first[c].date().isoformat(), last[c].date().isoformat()]
                           for c in first.index},
            "listing_date": listing[m],
            "calendar_extra_days": {
                "note": ("^TWII 有資料的期間內、卻不在 ^TWII 日曆裡的日期"
                         "（多半是 Yahoo 在休市日補的假列）"),
                "checked_from": (twii_days.min().date().isoformat() if len(twii_days) else None),
                "n": int(len(extra)),
                "dates": [d.date().isoformat() for d in extra[:300]],
            },
        }
        log(f"   {m}：{len(have)}/{len(ranked[m])} 檔有資料，下載不到 {len(missing)} 檔，"
            f"{len(long):,} 列，不在大盤日曆的日期 {len(extra)} 個")

    asof = max(l["date"].max() for l in longs.values())
    manifest["asof"] = asof.date().isoformat()
    for m, long in longs.items():
        last = long.groupby("code")["date"].max()
        lag = last[last < asof]
        manifest["markets"][m]["behind_asof"] = {
            "note": "最後一筆早於資料截止日的代號（停牌、下市中或 Yahoo 還沒更新）",
            "n": int(len(lag)),
            "codes": {c: d.date().isoformat() for c, d in list(lag.items())[:100]},
        }
    blast = bench.groupby("symbol")["date"].max()
    manifest["bench"] = {s: [bench.loc[bench["symbol"] == s, "date"].min().date().isoformat(),
                             blast[s].date().isoformat()] for s in BENCH_SYMBOLS}
    manifest["bench_behind_asof"] = [s for s in BENCH_SYMBOLS if blast[s] < asof]
    if manifest["bench_behind_asof"]:
        log(f"   ⚠️ 指數／ETF 的最後一筆早於 {asof.date()}：{manifest['bench_behind_asof']}")

    # ── 資券：研究網格要用的日期先抓齊，之後連同 .histcache 一起凍結 ─────────────
    common = None
    if "listed" in longs:
        common = grid_calendar(longs["listed"], now.date())
    if skip_margin or common is None:
        manifest["margin_prefetch"] = {"skipped": True}
    else:
        days = set()
        for _label, years, every in RESEARCH_GRIDS:
            days.update(d.strftime("%Y%m%d") for d in grid_dates(common, years, every))
        if margin_years and margin_years > 0:
            start = cutoff - pd.DateOffset(days=int(round(365.25 * margin_years)))
            days.update(d.strftime("%Y%m%d") for d in common if d >= start)
        log(f"③ 資券：研究網格{'＋近 %g 年每個交易日' % margin_years if margin_years else ''}")
        manifest["margin_prefetch"] = _prefetch_margin(sorted(days), log)
        manifest["margin_prefetch"]["years_all_days"] = margin_years or 0

    log("④ 產業分類、指數、估值／資券快取")
    bench.to_parquet(tmp / "bench.parquet", index=False, compression="zstd")
    (tmp / "industry.json").write_text(json.dumps(imap, ensure_ascii=False, sort_keys=True),
                                       encoding="utf-8")
    manifest["industry"] = {"n": len(imap)}
    from services.histdata import CACHE_DIR
    # 只複製頂層的 *.json：histdata 與 fin_history 寫、讀的都只有這些
    hc = sorted(CACHE_DIR.glob("*.json"))
    for f in hc:
        shutil.copy2(f, tmp / "histcache" / f.name)
    kinds = {}
    for f in hc:
        kinds.setdefault(f.stem.split("_", 1)[0], []).append(f.stem.split("_", 1)[-1])
    manifest["histcache"] = {k: {"n": len(v), "first": min(v), "last": max(v)}
                             for k, v in kinds.items()}
    if common is not None:
        have = {k: set(v) for k, v in kinds.items()}
        cov = []
        for label, years, every in RESEARCH_GRIDS:
            ds = [d.strftime("%Y%m%d") for d in grid_dates(common, years, every)]
            cov.append({"grid": label, "years": years, "every": every, "dates": len(ds),
                        "mgn_hits": sum(1 for d in ds if d in have.get("mgn", ())),
                        "val_hits": sum(1 for d in ds if d in have.get("val", ()))})
        manifest["research_grid_coverage"] = cov

    files = {}
    for p in sorted(tmp.rglob("*")):
        if p.is_file():
            files[p.relative_to(tmp).as_posix()] = {"sha256": _sha256(p),
                                                    "size": p.stat().st_size}
    manifest["files"] = files
    manifest["content_sha256"] = _content_hash(manifest)
    (tmp / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
    tmp.rename(out_dir)
    log(f"完成：{out_dir}（資料截止 {manifest['asof']}）")
    return Snapshot(out_dir)


# ════════════════════════════════════════════════════════════════════════
# 建立：證交所官方資料（含期間內已下市的公司）
# ════════════════════════════════════════════════════════════════════════

OFFICIAL_ETFS = {"0050.TW": "0050", "006208.TW": "006208"}

# 證交所 2007-07-02 拆分類：13 電子工業 → 24~31，07 化學生技醫療 → 21～22，油電燃氣（23）從其他（20）分出。
# 那天以前的研究日期用拆分前的總類（Snapshot.industry_map(date)）。
# ⚠️ 2007 年以後的新分類（33 農業科技、35～38 數位雲端／運動休閒／居家生活／其他）仍是用現在的分類回套，
#    沒有逐年的歷史分類可用；那些分類人數少，對族群動能影響有限。
INDUSTRY_SPLIT_DATE = "2007-07-02"
PRE_SPLIT_PARENT = {"21": "07", "22": "07", "23": "20",
                    **{f"{i:02d}": "13" for i in range(24, 32)}}
PRE_SPLIT_NAMES = {"07": "化學生技醫療", "13": "電子工業", "20": "其他"}

# 產業別抽樣查不到的已下市公司：用上市代號的前兩碼（當年依產業別編的）對到現行產業別代碼。
# 證交所「按產業別查行情」查舊日期時套的是**現在**的分類，早就從公司資料裡消失的下市公司一律查不到
# （2005 年的半導體類就已經有 2330，但半導體類 2007-07 才設立）。電子類一律歸「其他電子」：
# 當年只有「電子工業」一個總類，細分類是之後才有的。
CODE_PREFIX_INDUSTRY = {
    "11": "01", "12": "02", "13": "03", "14": "04", "15": "05", "16": "06", "17": "21", "18": "08",
    "19": "09", "20": "10", "21": "11", "22": "12", "25": "14", "26": "15", "27": "16", "28": "17",
    "29": "18", "91": "91", "99": "20",
    **{p: "31" for p in ("23", "24", "30", "31", "32", "33", "34", "35", "36", "37", "38", "49",
                         "52", "53", "54", "60", "61", "62", "80", "81", "82")},
}


def latest_yahoo_snapshot():
    """最新一份 Yahoo 快照的 id（官方快照沿用它的產業分類與上市日期）。"""
    for sid in reversed(available()):
        if not Snapshot(SNAP_ROOT / sid).official:
            return sid
    raise SnapshotMissing("找不到 Yahoo 價格快照；先跑 python3 build_price_snapshot.py")


def build_official(asof=None, template=None, cache=None, skip_margin=False, histcache=None,
                   margin_years=0.0, log=print):
    """
    用證交所官方行情（`services.twse_history` 的快取，先跑 fetch_twse_history.py）建一份快照，回傳 `Snapshot`。

    格式與 Yahoo 快照相同（研究腳本加 --snapshot <id> 就能讀），差別：
      · 只有上市；含 2004-02-11 以後下市的公司，manifest 的 `delisted` 有終止上市日。
        下市前的停止買賣期間、截止日當時仍在停牌的，都是量為 0 的平盤 K 棒；
      · 價格是證交所的原始成交價，還原權值用證交所的參考價（`twse_history.adjust`）；
        成交量是官方成交股數，另有成交金額（value）與證交所每日本益比（pe）兩欄；
      · bench：^TWII 是證交所的加權指數收盤（開高低＝收盤）；0050、006208 是官方行情＋配息與分割；
      · 產業分類沿用 template（一份 Yahoo 快照）的版本；已下市公司的產業別取自 `twse_history` 的
        產業別抽樣，查不到的列在 manifest。上市日期也沿用 template。
      · histcache（估值、資券）：和 Yahoo 快照一樣，先把**這份快照自己**的研究網格要用的資券日期抓齊
        （`RESEARCH_GRIDS`；5 年視窗錨在建立日，換股日和 Yahoo 快照的不一定相同），再複製 `.histcache/`。
    asof：資料截止日（含），預設是快取裡最後一個有行情的交易日；截止日以前缺任何一天、月份或公司行動檔
    只可信到一半（月中抓的，見 `twse_history.incomplete_for`）、或減資表還有截止日以前的佔位列，就不建。
    cache：`twse_history` 的快取位置（預設 .twsecache/）。skip_margin：不預抓資券（離線或測試）。
    histcache：要複製的 histcache 資料夾（預設專案的 .histcache/；測試用）。
    margin_years：除了研究網格，再把截止日前 N 年每個交易日的資券抓進來（同 build 的 --with-margin）。
    ⚠️ 期間視窗（period="5y" 等）錨在**截止日的隔天**（manifest 的 built_date），不是建立那天：
       同一份資料不管哪天建，網格與內容雜湊都相同；建立時間另記在 built_at。
    """
    import re
    from services import twse_history as th
    cache = Path(cache) if cache else th.CACHE

    template = template or latest_yahoo_snapshot()
    tpl = Snapshot(SNAP_ROOT / template)
    if tpl.official:
        raise ValueError(f"template 要是 Yahoo 快照，{template} 是官方快照")
    now = _dt.datetime.now(_TAIPEI)
    sid = now.strftime("%Y%m%d-%H%M") + "-twse"
    out_dir = SNAP_ROOT / sid
    if out_dir.exists():
        raise FileExistsError(f"{out_dir} 已存在（同一分鐘內重建？）；稍候再試")

    if asof:
        end = _dt.date.fromisoformat(str(asof))
    else:                                  # 預設：快取裡最後一個有行情的交易日
        newest = sorted((Path(cache) / "daily").glob("*/*.json.gz"))
        if not newest:
            raise RuntimeError("快取裡沒有任何逐日行情；先跑 fetch_twse_history.py")
        end = _dt.date.fromisoformat(newest[-1].name[:4] + "-" + newest[-1].name[4:6] + "-" + newest[-1].name[6:8])
    days, missing_months = th.trading_days(th.FIRST_DAY, end, cache)
    if missing_months:
        raise RuntimeError(f"交易日曆缺 {len(missing_months)} 個月：{missing_months[:6]}；先跑 fetch_twse_history.py")
    incomplete = th.incomplete_for(end, cache)
    if incomplete:
        raise RuntimeError(f"{end} 以前有 {len(incomplete)} 個月份／公司行動檔只可信到一半（期間還沒結束就抓的）："
                           f"{incomplete[:5]}…；先跑 fetch_twse_history.py --end {end}")
    days = [d for d in days if d <= end]
    absent = [d for d in days if not th.daily_path(d, cache).exists()]
    if absent:
        raise RuntimeError(f"{end} 以前有 {len(absent)} 個交易日的行情還沒抓到（{absent[:5]}…）；"
                           f"先跑 fetch_twse_history.py --end {end}")

    log(f"① 解析 {len(days)} 個交易日的官方行情（{days[0]} ~ {end}）")
    want = re.compile(r"[1-9]\d{3}|" + "|".join(OFFICIAL_ETFS.values()))
    quotes, _ = th.load_quotes(th.FIRST_DAY, end, cache, code_re=want, log=log)
    is_stock = quotes["code"].astype(str).str.fullmatch(th.STOCK_CODE.pattern)
    stocks, etfs = quotes[is_stock.to_numpy()], quotes[~is_stock.to_numpy()]
    calendar = pd.DatetimeIndex([pd.Timestamp(d) for d in days])
    asof_ts = calendar[-1]

    log("② 公司行動與下市清單")
    actions = th.load_actions(cache)
    pend = th.pending_actions(actions)
    pend = pend[pend["date"] <= asof_ts]
    if len(pend):
        raise RuntimeError(f"減資表有 {len(pend)} 筆截止日以前的案子還沒有價格（佔位列）：{pend.to_dict('records')[:5]}；"
                           f"先跑 fetch_twse_history.py 更新")
    actions = actions[actions["date"] <= asof_ts].copy()
    dl_path = th.delisted_path(cache)
    dl_rows = th.read_json(dl_path)["rows"] if dl_path.exists() else []
    if not dl_rows:
        raise RuntimeError("沒有終止上市清單；先跑 fetch_twse_history.py")
    stocks = stocks.assign(code=stocks["code"].astype(str))

    def traded_span():
        return stocks[stocks["close"].notna()].groupby("code")["date"].agg(["min", "max"])

    traded = traded_span()
    delisted, reused, split = {}, {}, {}
    for r in dl_rows:
        c, d = r["code"], pd.Timestamp(r["date"])
        if c not in traded.index or d > asof_ts:
            continue
        if traded.loc[c, "max"] >= d:
            # 下市日之後還有成交：代號被另一家公司重新使用。兩家都在資料裡就拆開 ——
            # 舊公司改名「代號-終止上市日」並記為下市，新公司沿用代號（與 Yahoo、產業分類對得上）。
            # 否則兩家會接成同一條序列，中間補十幾年的平盤（2432：2008 下市、2023 另一家掛牌）。
            reused[c] = r["date"]
            if traded.loc[c, "min"] < d:
                old = f"{c}-{d:%Y%m%d}"
                stocks.loc[(stocks["code"] == c) & (stocks["date"] < d), "code"] = old
                actions.loc[(actions["code"] == c) & (actions["date"] < d), "code"] = old
                delisted[old] = r["date"]
                split[old] = c
            continue
        if traded.loc[c, "min"] < d:
            delisted[c] = r["date"]
    if split:
        traded = traded_span()
    until = {}
    for c in traded.index:
        if c in delisted:
            before = calendar[calendar < pd.Timestamp(delisted[c])]
            until[c] = before[-1]
        else:
            until[c] = asof_ts

    log("③ 還原權值、找沒有紀錄的跳動")
    long, applied, jumps = th.adjust(stocks, actions, calendar, until=until)
    etf_long, etf_applied, etf_jumps = th.adjust(etfs, actions, calendar,
                                                 until={c: asof_ts for c in OFFICIAL_ETFS.values()})
    log(f"   {long['code'].nunique()} 檔、{len(long):,} 列；套用公司行動 {len(applied)} 筆，"
        f"其中沒有官方紀錄、用跳動估計的 {len(jumps)} 筆；下市 {len(delisted)} 檔")

    # ── 指數：證交所加權指數收盤 ───────────────────────────────────────────
    idx_rows = []
    for ym in th.months(th.FIRST_DAY, end):
        rec = th.read_json(th.month_path(ym, cache))
        f = rec.get("fields") or []
        ci, vi = f.index("發行量加權股價指數"), f.index("成交股數")
        for row in rec.get("data") or []:
            d = pd.Timestamp(th.roc_date(row[0]))
            if d <= asof_ts:
                v = th._num(row[ci])
                idx_rows.append({"symbol": "^TWII", "date": d, "open": v, "high": v, "low": v,
                                 "close": v, "adj_close": v, "volume": th._num(row[vi])})
    bench = pd.DataFrame(idx_rows)
    for sym, code in OFFICIAL_ETFS.items():
        e = etf_long[etf_long["code"] == code]
        if e.empty:
            raise RuntimeError(f"官方行情裡沒有 {code}")
        bench = pd.concat([bench, e.drop(columns=["code", "value", "pe"]).assign(symbol=sym)],
                          ignore_index=True)
    bench = bench[["symbol", "date", "open", "high", "low", "close", "adj_close", "volume"]]

    # ── 代號清單：截止日仍掛牌的依最近 20 日成交金額，已下市的依下市前 20 日，接在後面 ──
    long = long.sort_values(["code", "date"]).reset_index(drop=True)
    long["code"] = long["code"].astype(str)
    last20 = long[long["volume"] > 0].groupby("code").tail(20).groupby("code")["value"].mean()
    listed_now = sorted((c for c in last20.index if c not in delisted), key=lambda c: -last20[c])
    gone = sorted((c for c in last20.index if c in delisted), key=lambda c: -last20[c])
    ranked = listed_now + gone
    names = (stocks.assign(code=stocks["code"].astype(str), name=stocks["name"].astype(str))
             .sort_values("date").groupby("code")["name"].last().to_dict())

    # 產業別：仍掛牌的沿用 template；已下市的用證交所產業別抽樣裡最後一次的分類。
    # 2007-07 以前就下市的只有舊總類（13 電子工業、07 化學生技醫療），歸進同一家族的「其他」類 ——
    # 不能讓它們自成一個族群：那個族群的成員全是「日後會下市的公司」，是用未來資訊決定的。
    imap = dict(tpl.industry_map())
    names_by_code = {v["code"]: v["name"] for v in imap.values() if v.get("code")}
    ind_hist = th.industry_history(cache, names=names_by_code)
    for old, c in split.items():                 # 拆出來的舊公司：用它下市以前的分類
        meta = th.industry_history(cache, names=names_by_code,
                                   before=pd.Timestamp(delisted[old]).date()).get(c)
        if meta:
            ind_hist[old] = meta
        else:
            ind_hist.pop(old, None)
    old_to_new = {"13": "31", "07": "21"}
    no_industry, remapped, by_prefix = [], {}, {}
    for c in ranked:
        if c in imap:
            continue
        if c not in ind_hist:
            code_ = CODE_PREFIX_INDUSTRY.get(c[:2]) if c in delisted else None
            if code_ and code_ in names_by_code:
                imap[c] = {"code": code_, "name": names_by_code[code_]}
                by_prefix[c] = code_
            else:
                no_industry.append(c)
            continue
        meta = dict(ind_hist[c])
        if meta["code"] in old_to_new:
            new_code = old_to_new[meta["code"]]
            remapped[c] = f"{meta['code']}→{new_code}"
            meta = {"code": new_code, "name": names_by_code.get(new_code, new_code)}
        imap[c] = meta

    tmp = SNAP_ROOT / f".{sid}.{os.getpid()}.partial"
    (tmp / "histcache").mkdir(parents=True)
    try:
        log("④ 寫檔")
        long.to_parquet(tmp / "prices_listed.parquet", index=False, compression="zstd")
        bench.to_parquet(tmp / "bench.parquet", index=False, compression="zstd")
        (tmp / "industry.json").write_text(json.dumps(imap, ensure_ascii=False, sort_keys=True),
                                           encoding="utf-8")
        from services.histdata import CACHE_DIR
        anchor = (asof_ts + pd.Timedelta(days=1)).date()      # 期間視窗錨在截止日的隔天，不是建立那天
        common = grid_calendar(long, anchor)
        if skip_margin:
            margin = {"skipped": True}
        else:
            days_m = set()
            for _label, years, every in RESEARCH_GRIDS:
                days_m.update(d.strftime("%Y%m%d") for d in grid_dates(common, years, every))
            if margin_years and margin_years > 0:
                start_m = asof_ts - pd.DateOffset(days=int(round(365.25 * margin_years)))
                days_m.update(d.strftime("%Y%m%d") for d in common if d >= start_m)
            log(f"⑤ 資券：研究網格{'＋近 %g 年每個交易日' % margin_years if margin_years else ''}")
            margin = _prefetch_margin(sorted(days_m), log)
            margin["years_all_days"] = margin_years or 0
        # 只複製頂層的 *.json：histdata 與 fin_history 寫、讀的都只有這些
        for f in sorted(Path(histcache or CACHE_DIR).glob("*.json")):
            shutil.copy2(f, tmp / "histcache" / f.name)
        g = long.groupby("code")["date"]
        first, last = g.min(), g.max()
        tpl_listing = tpl.listing_dates("listed")
        listing = {c: tpl_listing.get(c) or (first[c].date().isoformat()
                                              if first[c] > pd.Timestamp(th.FIRST_DAY) else None)
                   for c in ranked}
        lag = last[last < asof_ts]
        by_kind = applied["kinds"].value_counts().to_dict() if len(applied) else {}
        manifest = {
            "schema": SCHEMA_VERSION,
            "id": sid,
            "built_at": now.isoformat(timespec="seconds"),
            "built_date": anchor.isoformat(),
            "built_date_note": "期間視窗（period）的錨點＝資料截止日的隔天，與建立時間無關；建立時間見 built_at",
            "cutoff": f"資料截止 {asof_ts.date().isoformat()}（含）",
            "packages": _packages(),
            "source": ("證交所 MI_INDEX（每日收盤行情）、FMTQIK（市場成交資訊）、TWT49U（除權息）、"
                       "TWTAUU（減資）、TWTB8U（變更面額）、TWTCAU（ETF 分割）、終止上市公司清單"),
            "source_kind": "twse",
            "template": {"id": tpl.id, "content_sha256": tpl.manifest.get("content_sha256"),
                         "uses": "產業分類、上市日期"},
            "asof": asof_ts.date().isoformat(),
            "markets": {"listed": {
                "codes_ranked": ranked,
                "n_requested": len(ranked),
                "n_with_data": len(ranked),
                "missing": [],
                "missing_errors": {},
                "only_after_cutoff": [],
                "rows": int(len(long)),
                "first_last": {c: [first[c].date().isoformat(), last[c].date().isoformat()]
                               for c in ranked},
                "listing_date": {c: v for c, v in listing.items() if v},
                "delisted": delisted,
                "code_reused_after_delisting": reused,
                "code_split": {"note": "代號被重新使用：舊公司改名，新公司沿用代號", "renamed": split},
                "names": {c: names.get(c) for c in ranked},
                "calendar_extra_days": {"note": "官方交易日曆，沒有補值的假交易日", "n": 0, "dates": []},
                "behind_asof": {"note": "最後一筆早於資料截止日的代號（已下市）", "n": int(len(lag)),
                                "codes": {c: d.date().isoformat() for c, d in list(lag.items())[:300]}},
                "adjustments": {
                    "by_kind": {str(k): int(v) for k, v in by_kind.items()},
                    "estimated": [{"code": r.code, "date": r.date.date().isoformat(),
                                   "prev_date": r.prev_date.date().isoformat(),
                                   "prev_close": r.prev_close, "open": r.open, "gap": round(r.gap, 6),
                                   "halt_days": r.halt_days, "quoted_days": r.quoted_days, "sign": r.sign,
                                   "method": r.method}
                                  for r in jumps.itertuples()] if len(jumps) else [],
                    "estimated_by_method": (jumps["method"].value_counts().to_dict() if len(jumps) else {}),
                },
                "industry_missing": no_industry,
                "industry_missing_delisted": [c for c in no_industry if c in delisted],
            }},
            "bench": {s_: [bench.loc[bench["symbol"] == s_, "date"].min().date().isoformat(),
                           bench.loc[bench["symbol"] == s_, "date"].max().date().isoformat()]
                      for s_ in BENCH_SYMBOLS},
            "bench_adjustments": {"applied": len(etf_applied), "estimated": len(etf_jumps)},
            "margin_prefetch": margin,
            "industry": {"n": len(imap), "from": tpl.id,
                         "delisted_from_history": sum(1 for c in delisted if c in ind_hist),
                         "old_category_remapped": remapped, "by_code_prefix": by_prefix,
                         "missing": len(no_industry)},
        }
        manifest["bench_behind_asof"] = [s_ for s_, (_a, b) in manifest["bench"].items()
                                         if pd.Timestamp(b) < asof_ts]
        kinds = {}
        for f in sorted((tmp / "histcache").glob("*.json")):
            kinds.setdefault(f.stem.split("_", 1)[0], []).append(f.stem.split("_", 1)[-1])
        manifest["histcache"] = {k: {"n": len(v), "first": min(v), "last": max(v)}
                                 for k, v in kinds.items()}
        have = {k: set(v) for k, v in kinds.items()}
        cov = []
        for label, years, every in RESEARCH_GRIDS:
            ds = [d.strftime("%Y%m%d") for d in grid_dates(common, years, every)]
            cov.append({"grid": label, "years": years, "every": every, "dates": len(ds),
                        "mgn_hits": sum(1 for d in ds if d in have.get("mgn", ())),
                        "val_hits": sum(1 for d in ds if d in have.get("val", ()))})
        manifest["research_grid_coverage"] = cov
        files = {}
        for f in sorted(tmp.rglob("*")):
            if f.is_file():
                files[f.relative_to(tmp).as_posix()] = {"sha256": _sha256(f), "size": f.stat().st_size}
        manifest["files"] = files
        manifest["content_sha256"] = _content_hash(manifest)
        (tmp / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
        tmp.rename(out_dir)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    log(f"完成：{out_dir}（資料截止 {manifest['asof']}）")
    return Snapshot(out_dir)


def verify_files(snap, deep=True):
    """
    檢查快照有沒有被改過或寫壞，回傳問題清單（空清單＝完整）：
    檔案集合必須與 manifest 完全一致（多出或缺少都算）、大小相符；deep=True 再比對 sha256，
    並重算整份內容雜湊。histcache 多一個檔案就會改變研究結果，所以「多出來」也要抓。
    """
    want = snap.manifest.get("files", {})
    have = {p.relative_to(snap.path).as_posix() for p in snap.path.rglob("*")
            if p.is_file() and p.name != "manifest.json"}
    bad = [f"多出 {n}" for n in sorted(have - set(want))]
    bad += [f"缺少 {n}" for n in sorted(set(want) - have)]
    for name, meta in want.items():
        p = snap.path / name
        if name not in have:
            continue
        if p.stat().st_size != meta["size"]:
            bad.append(f"大小不符 {name}")
        elif deep and _sha256(p) != meta["sha256"]:
            bad.append(f"雜湊不符 {name}")
    if deep and _content_hash(snap.manifest) != snap.manifest.get("content_sha256"):
        bad.append("manifest 內容雜湊不符")
    return bad


if __name__ == "__main__":
    sys.exit("請改用 build_price_snapshot.py")
