"""
共用回測引擎 —— 研究腳本「準備資料、排換股日、取股票池、建當日訊號、算報酬、模擬持倉」的唯一實作。

## 為什麼要有

strategy_comparison 與 portfolio_sim 各寫一套迴圈，同一件事（股票池、趨勢分、報酬）寫了好幾份；
本專案吃過「複製一份就漂移」的虧（漲停定義、`_t`、股票池）。而且三個已知的回測問題就藏在這些迴圈裡：

  1. **缺價前視**：portfolio_sim 只拿「下一期仍在股票池裡的股票」的價格算報酬，
     跌出前 400 名的股票那段報酬直接丟掉 —— 等於用期末的成員資格篩選報酬。
     strategy_comparison 則要求每檔「未來 60 列都要存在」才放進當天的排名，
     連百分位的分母都用到了未來資訊。
  2. **只跑單一換股起始日**：換股日錯開一兩天，5 日換股的年化超額就能差十個百分點以上
     （數字見 CLAUDE.md「共用回測引擎」一節）。
  3. **在訊號日收盤成交**：收盤價要收盤後才知道，實際做不到；
     新買進的股票還有 11~13% 在訊號日收漲停，收盤根本買不到。
  4. **股票池用還原價排成交金額**：還原價的過去值會被之後才發的股利往下調，
     高股息股在發息前就被擠出前 N 名 —— 也是前視。

這裡把它們都做成選項。**舊設定逐位元重現既有腳本**。引擎函式的預設是新設定；研究腳本的命令列預設
在第 5 步也換成新設定（`add_research_args`），只有 portfolio_sim 到第 6 步才換。
⚠️ 相位例外：引擎一次只跑一個相位（`grid(phase=)` 預設 0），呼叫端要自己把 0 ~ every−1 都跑過，
或用 every=1（每個交易日都是進場點，等於所有相位一起算）。

## 元件

    data = ResearchData.load(snap, period="5y")     # 價格＋指標＋日曆（＋延遲載入的 EPS、產業分類、未還原收盤）
                                                    # 重現舊結果時 min_len=min_len_for("legacy", 舊門檻)
    data.grid(years, every, fwd_max, phase)         # 換股日（common 的索引）；phase＝換股起始日相位
    data.universe(date, top_n, min_turnover, mode)  # 當日股票池 —— backtest_stats.pit_universe
    data.rows(date, cand, ...)                      # 當日每檔的訊號 row（與 App 同一套函式）
    data.forward_returns(row, di, horizons, ...)    # 持有 h 日的報酬（%）
    data.exec_price(code, date, execution)          # 成交價：當日收盤／次日開盤／次日收盤（持有期報酬用）
    data.mark_at(code, j, execution)                # 換股日的 (記值價, 能否交易)（持倉模擬用）
    score_grid(...) → book                          # 每個網格點的股票池、選股、排序、分數
    benchmark(...) / simulate(...)                  # 等權基準與滾動持倉
    perf_summary(...)                               # 年化、波動、夏普、回檔、beta／alpha（HAC）

## 選項與舊設定（LEGACY）

| 選項 | 舊設定 | 新設定（預設） |
|---|---|---|
| universe（股票池） | "legacy"：還原收盤 × 20 日均量排名；載入時要求 320 列以上 | "pit"：未還原收盤 × 20 日均量；只要求當天已有 260 列歷史；當天停牌（成交量 0）的不算 |
| execution | "close"：訊號日收盤成交 | "next_open"：次日開盤（或 "next_close"）|
| calendar（forward_returns） | "own"：該股自己的第 h 列，且要求未來 h 列存在 | "market"：大盤日曆第 h 天 |
| missing（simulate） | "drop"：只用下一期仍在股票池的價格 | "own"：用該股自己的價格 |
| reweight（simulate） | "free"：每個網格點免費重設成等權 | "drift"：持有期間權重漂移，換股時依調整量收成本 |
| mark（simulate） | "grid"：只在網格點記淨值 | "daily"：逐日按市值記淨值（回檔才不會被低估）|

missing="drop" 是舊做法的一部分，只能配 execution="close"、reweight="free"、mark="grid"；
其他組合會用不同的規則處理同一筆缺價（例如 drift 會把缺價記成 0% 而不是丟掉），所以直接報錯。
換設定時先把 missing 換成 "own"，再換其他的。

停牌、零成交量與資料缺口（Yahoo 把停牌日、也把偶爾漏掉的交易日補成量為 0 的平盤 K 棒）：
  · 當天成交量 0 才算停牌；但同一天有 3% 以上、而且至少 20 檔股票零成交，就當作 Yahoo 漏了那天的資料
    （幾十檔同一天停牌不會發生），那天的零量不算停牌（`ResearchData.gap_days`）。
  · execution="close"：用訊號日（或之前最後一個交易日）的收盤，停牌中也照算 —— 舊做法的限制。
  · 持倉模擬與基準（missing="own"、次日成交）：換股日隔天停牌或沒有 K 棒的股票，**這次換股不能交易**。
    要賣的繼續抱著（用最後收盤記值，等之後能交易的換股日再賣），要買的這次不買
    （那份錢分給其他買得到的，都買不到就留現金）。所以用不到停牌之後才知道的價格。
  · 持有期報酬（forward_returns，次日成交）：每個觀測各自獨立，出場或進場遇到停牌就順延到之後
    第一個有成交的交易日（只能抱到能賣為止），之後再也沒有成交才用最後收盤。

下市（證交所官方快照才有；Yahoo 快照只有仍掛牌的公司）：
  · 終止上市日之後再也沒有 K 棒的持股，在下一個換股點以**最後收盤**出清（`ResearchData.liquidated`），
    不管出場規則是什麼；已下市的股票不能買。持有期報酬本來就用最後收盤出場。
    最後收盤當作出清價：併購下市大致是這個價，下市後一文不值的公司則偏樂觀。
  · 官方資料的零成交量就是沒有成交，沒有 Yahoo 那種整批漏掉的日子，所以不套資料缺口日的規則。
"""

import bisect
import math

import numpy as np
import pandas as pd

from services.backtest_stats import pit_universe, ols_hac
from services.limit_up import streaks_from_closes, MAX_DAYS_AGO, MIN_STREAK
from services.scoring import raw_factors, pct_rank_column, FACTOR_WEIGHTS, BUY_BAR
from services.technical import calculate_indicators, inv_vol_weights, VOL_LOOKBACK, VOL_MIN_OBS

MIN_HISTORY = 260
SELL_COST = 0.1425 + 0.3      # 手續費 + 證交稅（賣出才課），百分比
BUY_COST = 0.1425
ROUND_TRIP_COST = SELL_COST + BUY_COST
EXECUTIONS = ("close", "next_open", "next_close")

UNIVERSES = ("legacy", "pit")
MISSINGS = ("drop", "own")
REWEIGHTS = ("free", "drift")
MARKS = ("grid", "daily")
EXIT_MODES = ("rank", "buffer", "bar", "time")
# 持股比例（simulate）：equal＝等權；invvol＝依訊號日（含）以前 VOL_LOOKBACK 個交易日的
# 日報酬標準差取倒數（波動大的少買）。第 9 步為了回答「要不要提供波動調整」才加的，只配 reweight="drift"。
SIZINGS = ("equal", "invvol")
# VOL_LOOKBACK／VOL_MIN_OBS 定義在 services.technical（App 與引擎共用）
# 非官方快照的本益比（估值快照反推的 EPS 時間軸）：fixed＝第 7 步修過的；legacy＝之前的做法（重現舊結果用）
EPS_MODES = ("fixed", "legacy")
# 資料缺口日：同一天至少這個比例、而且至少這麼多檔股票零成交（見 ResearchData.gap_days）
GAP_DAY_SHARE = 0.03
GAP_DAY_MIN = 20

# 逐位元重現既有腳本的設定
LEGACY = {"universe": "legacy", "execution": "close", "calendar": "own", "missing": "drop",
          "reweight": "free", "mark": "grid"}
# 新程式的預設（相位不在這裡：要把 0 ~ every−1 都跑過）
REALISTIC = {"universe": "pit", "execution": "next_open", "calendar": "market", "missing": "own",
             "reweight": "drift", "mark": "daily"}


def min_len_for(universe, legacy_min_len):
    """
    載入時每檔至少要幾列。舊做法（legacy）沿用各腳本原本的門檻（例如 320 列）——
    那等於要求「上市滿 260 列之後還要再交易 60 列」才放進樣本，用到了未來；
    pit 只要求可能有一天滿 260 列歷史（股票池自己會檢查當天是否已滿 260 列）。
    """
    if universe not in UNIVERSES:
        raise ValueError(f"universe 只能是 {UNIVERSES}，收到 {universe!r}")
    return legacy_min_len if universe == "legacy" else MIN_HISTORY + 1


def check_modes(execution="next_open", missing="own", mark="daily", reweight=None):
    """模擬選項的合法組合（不合法直接報錯，不要默默換規則）。"""
    if execution not in EXECUTIONS:
        raise ValueError(f"execution 只能是 {EXECUTIONS}，收到 {execution!r}")
    if missing not in MISSINGS:
        raise ValueError(f"missing 只能是 {MISSINGS}，收到 {missing!r}")
    if mark not in MARKS:
        raise ValueError(f"mark 只能是 {MARKS}，收到 {mark!r}")
    if reweight is not None and reweight not in REWEIGHTS:
        raise ValueError(f"reweight 只能是 {REWEIGHTS}，收到 {reweight!r}")
    if missing == "drop" and (execution != "close" or mark != "grid"
                              or reweight not in (None, "free")):
        raise ValueError("missing='drop'（舊做法）只能配 execution='close'、reweight='free'、"
                         "mark='grid'；要換其他設定，先把 missing 換成 'own'")


def add_research_args(ap):
    """
    持有期報酬類研究腳本共用的引擎選項（strategy_comparison、trend_score_buckets、
    score_threshold_analysis、factor_model_research、backtest_research）。
    第 5 步起預設是**新設定**（pit／next_open／market）。要重現第 5 步以前的結果，加
    --universe legacy --execution close --forward legacy，並指定當時的 Yahoo 快照（--snapshot 20261022-1737）；
    會算本益比的腳本（strategy_comparison、factor_model_research）第 7 步起再加 --eps-timeline legacy：
    舊設定配官方快照會被 `official_guard` 擋下（它會把持有期間下市的股票事先剔除）。
    strategy_comparison 與 trend_score_buckets 的期間預設也改了（全部歷史、每天進場），
    重現時另加 --years 5 --every 5（strategy_comparison）／--years 3 --every 5（trend_score_buckets）。
    """
    ap.add_argument("--universe", choices=UNIVERSES, default=REALISTIC["universe"],
                    help="股票池：pit＝未還原收盤 × 20 日均量排名、排除停牌（預設）；"
                         "legacy＝還原收盤（舊；過去的值會被之後的股利調低）")
    ap.add_argument("--execution", choices=EXECUTIONS, default=REALISTIC["execution"],
                    help="成交時點：next_open＝次日開盤（預設）、next_close＝次日收盤、close＝訊號日收盤（舊）")
    ap.add_argument("--forward", choices=("legacy", "market"), default=REALISTIC["calendar"],
                    help="持有期報酬：market＝大盤日曆第 h 天、不看未來（預設；收盤成交時停牌沿用最後價；"
                         "次日成交時順延到之後第一個有成交的交易日；下市就用最後收盤）；legacy＝該股自己的"
                         "第 h 列，而且未來 h 列不存在的股票不放進當天的排名（舊；用到未來資訊）")
    ap.add_argument("--start", default=None,
                    help="第一個換股日不早於這一天（YYYY-MM-DD）；有給就讀完整歷史、不看 --years")
    ap.add_argument("--phase", type=int, default=0,
                    help="換股起始日相位（0 ~ every−1）。只跑一個相位等於只抽一條路徑")


def add_eps_arg(ap):
    """
    非官方快照的本益比要用哪一版 EPS 時間軸（strategy_comparison、factor_model_research、portfolio_sim；
    官方快照直接讀證交所每日本益比，這個選項沒有作用）。
    """
    ap.add_argument("--eps-timeline", choices=EPS_MODES, default="fixed",
                    help="非官方快照（Yahoo）的本益比由估值快照反推 EPS：fixed＝虧損不沿用舊的正 EPS、"
                         "過了下一個財報公告期限就失效、用未還原收盤（預設）；legacy＝第 7 步以前的做法"
                         "（重現舊結果用）。官方快照直接用證交所每日本益比，這個選項沒有作用")


def eps_note(data):
    """寫進輸出的 EPS 時間軸版本 —— 只有真的用到它（非官方快照）才寫，官方快照的輸出不變。"""
    return {"eps_timeline": data.eps_mode} if data.pe_source == "eps_timeline" else {}


def ledger_drop(data, uses_pe=True):
    """
    試驗紀錄簿的設定要拿掉哪些參數（`trial_ledger.config_of(args, drop=…)`）：快照一律拿掉；
    `--eps-timeline` 沒有作用時（官方快照、或這次沒算本益比）也拿掉 —— 否則同一個試驗會因為多了一個
    無作用的參數被算成另一個。
    """
    return ("snapshot",) if (uses_pe and data.pe_source == "eps_timeline") else ("snapshot", "eps_timeline")


def check_research_args(ap, args):
    """`add_research_args` 的組合檢查（要有 --every）。"""
    if args.forward == "legacy" and args.execution != "close":
        ap.error("--forward legacy 只支援 --execution close（舊做法）；其他成交時點請用 --forward market")
    if not 0 <= args.phase < args.every:
        ap.error(f"--phase 要在 0 ~ {args.every - 1}（--every {args.every}）")


def official_guard(snap, forward=None, missing=None):
    """
    官方快照含已下市的公司，兩個舊做法會把它們悄悄丟掉、等於把生存者偏誤帶回來：
      · forward="legacy"：持有期報酬要求「未來 h 列都存在」，持有期間下市的股票被事先剔除；
      · missing="drop"：持倉模擬只用下一期仍在股票池裡的價格，下市那段報酬直接丟掉。
    遇到這兩種組合就停下來（回傳錯誤訊息；沒問題回 None）。
    """
    if not getattr(snap, "official", False):
        return None
    if forward == "legacy":
        return (f"{snap.id} 是官方快照（含已下市公司），--forward legacy 會把持有期間下市的股票"
                "事先剔除。請加 --forward market（並搭配 --execution next_open 或 next_close）")
    if missing == "drop":
        return (f"{snap.id} 是官方快照（含已下市公司），--missing drop 會丟掉下市那段報酬。"
                "請加 --missing own")
    return None


def engine_note(args):
    """寫進研究輸出的引擎設定。"""
    return {"universe": args.universe, "execution": args.execution, "forward": args.forward,
            "phase": args.phase}


def survivorship_free(snap, loaded):
    """
    這次的樣本有沒有生存者偏誤：官方快照、而且實際載入的股票裡有已下市的公司才算沒有。
    官方快照的代號清單把已下市的排在最後，`--pool N` 開小了就一檔都不會載入 —— 那還是只有存活公司。
    """
    if not getattr(snap, "official", False):
        return False
    return bool(set(loaded) & set(snap.delisted("listed")))


def survivorship_note(snap, yahoo_text, loaded=None):
    """
    輸出 caveats 的生存者偏誤說明。官方快照：看實際載入了幾檔已下市的公司（loaded＝這次載入的代號）；
    Yahoo 快照沿用各腳本原本的那句（舊設定的輸出才會逐位元相同）。
    """
    if getattr(snap, "official", False):
        gone = set(snap.delisted("listed"))
        n = len(gone & set(loaded)) if loaded is not None else len(gone)
        if n == 0:
            return ("股票池只載入了快照建立時仍在上市的公司（--pool 開得比仍掛牌的公司數少），"
                    "期間內已下市者不在樣本中，數字偏樂觀")
        return (f"股票池含期間內已下市的公司（證交所官方行情，這次載入 {n} 檔在資料截止日前下市；"
                "持有期間下市就用最後收盤出場）—— 沒有生存者偏誤")
    return yahoo_text


def pct_n(close, n):
    """近 n 日報酬（%）：C[-1]/C[-n-1] − 1。資料不足回 None（與 strategy_comparison 舊的 _pct 相同）。"""
    if len(close) <= n:
        return None
    p = float(close.iloc[-n - 1])
    return ((float(close.iloc[-1]) / p - 1) * 100) if p else None


def limit_up_at(d, pos):
    """
    當日往前看的連日漲停指標 —— 直接呼叫 App 的唯一實作 `limit_up.streaks_from_closes`。
    （回測曾自己寫一份：往回看 10 日、沒有 recency 條件，選到的根本不是同一批股票。）
    """
    return streaks_from_closes(d["Close"].iloc[:pos + 1])


# ════════════════════════════════════════════════════════════════════════
# 資料
# ════════════════════════════════════════════════════════════════════════

class ResearchData:
    """一份研究用資料：各股 DataFrame（含指標）＋聯集日曆。用 `ResearchData.load()` 建。"""

    def __init__(self, enriched, snap=None, min_history=MIN_HISTORY, raw_close=None,
                 period="5y", market="listed", eps_mode="fixed"):
        if eps_mode not in EPS_MODES:
            raise ValueError(f"eps_mode 只能是 {EPS_MODES}，收到 {eps_mode!r}")
        self.eps_mode = eps_mode
        self.enriched = enriched
        self.snap = snap
        self.min_history = min_history
        self.period, self.market = period, market
        self._raw = raw_close
        self._vol = {}
        self._vol_series = {}          # trailing_vol 用：代號 → 滾動日報酬標準差
        self._gap = None
        common = None
        for d in enriched.values():
            common = d.index if common is None else common.union(d.index)
        self.common = common.sort_values() if common is not None else pd.DatetimeIndex([])
        self._eps = None
        self._eps_dates = None
        self._val_dates = None
        self._close_wide = None
        self._close_np = None
        self._delisted = None
        self._official_pe = None
        self._frozen_industries = None

    @classmethod
    def from_frames(cls, frames, snap=None, min_len=MIN_HISTORY + 1, min_history=MIN_HISTORY,
                    raw_close=None, period="5y", market="listed", eps_mode="fixed"):
        """
        {code: OHLCV} → 算指標（與 services.technical 同一個函式），太短或算不出來的略過。
        min_len 預設是新設定（當天滿 260 列就可能進股票池）；重現舊結果用 min_len_for("legacy", …)。
        raw_close：{code: 未還原收盤}（不給就從快照讀；沒有快照就當作沒有還原，直接用 Close）。
        eps_mode：非官方快照的 EPS 時間軸要用哪一版（`EPS_MODES`；見 `timeline_pe`）。
        """
        enriched = {}
        for c, d in frames.items():
            if len(d) >= min_len:
                try:
                    enriched[c] = calculate_indicators(d)
                except Exception:
                    pass
        if raw_close is not None:
            raw_close = {c: raw_close[c] for c in enriched}
        return cls(enriched, snap=snap, min_history=min_history, raw_close=raw_close,
                   period=period, market=market, eps_mode=eps_mode)

    @classmethod
    def load(cls, snap, period="5y", min_len=MIN_HISTORY + 1, pool=0, codes=None, eps_mode="fixed"):
        """從價格快照建立（研究腳本一律走這裡，不要自己下載）。"""
        codes = list(codes) if codes is not None else snap.pool(pool)
        return cls.from_frames(snap.history(codes, period=period), snap=snap, min_len=min_len,
                               period=period, eps_mode=eps_mode)

    # ── 換股日與股票池 ──────────────────────────────────────────────────────
    def grid(self, years, every, fwd_max=0, phase=0, start=None):
        """
        換股日（common 的索引）：range(max(MIN_HISTORY, n − years×252) + phase, n − fwd_max − 1, every)。
        start（日期）有給時改從那一天開始，years 不用；兩個都沒給（years=None）就用全部歷史。
        phase＝換股起始日相位（0 ~ every−1）。只跑一個相位等於只抽一條路徑，
        實測錯開一兩天就能讓 5 日換股的年化超額差十個百分點以上 —— 要跑全部相位再看分布；
        every=1（每個交易日都當進場點）就等於把所有相位一起算。
        """
        every, phase = int(every), int(phase)
        if every < 1 or not 0 <= phase < every:
            raise ValueError(f"phase 要在 0 ~ every−1（every={every}），收到 {phase}")
        n = len(self.common)
        if start is not None:
            first = int(self.common.searchsorted(pd.Timestamp(start)))
            start_i = max(self.min_history, first) + phase
        elif years is None:                     # 全部歷史：第一個滿 MIN_HISTORY 列的日子起
            start_i = self.min_history + phase
        else:
            start_i = max(self.min_history, n - int(years * 252)) + phase
        end_i = n - int(fwd_max) - 1
        return list(range(start_i, end_i, every))

    def raw_close(self):
        """
        {code: 未還原收盤}（與 enriched 同一批列）—— 股票池排成交金額用。
        沒有快照（合成資料）就當作沒有還原，直接用 Close。
        """
        if self._raw is None:
            if self.snap is None:
                self._raw = {c: d["Close"] for c, d in self.enriched.items()}
            else:
                raw = self.snap.raw_closes(list(self.enriched), period=self.period,
                                           market=self.market)
                self._raw = {c: raw[c] for c in self.enriched}
            for c, d in self.enriched.items():
                if not self._raw[c].index.equals(d.index):
                    raise ValueError(f"{c} 的未還原收盤與價格的日期對不上")
        return self._raw

    def universe(self, date, top_n=400, min_turnover=1e7, mode="pit"):
        """
        當日股票池 —— `backtest_stats.pit_universe`，[(成交金額, 代號, 列號), ...]。
        mode="pit"：成交金額用未還原收盤，當天停牌（成交量 0）的股票不算；
        "legacy"：用還原收盤（舊做法，過去的值會被之後的股利調低），停牌的也算。
        兩種都不收**當天已經下市**的股票（官方快照才有下市日；pit_universe 的「最後一根在 7 天內」
        會讓剛下市的股票多留幾天，而之後再也買不到）。
        """
        if mode not in UNIVERSES:
            raise ValueError(f"universe 只能是 {UNIVERSES}，收到 {mode!r}")
        pit = mode == "pit"
        dl = self.delisted
        pool = self.enriched if not dl else {c: d for c, d in self.enriched.items()
                                              if not (c in dl and dl[c] <= date)}
        return pit_universe(pool, date, self.min_history, min_turnover, top_n,
                            price=self.raw_close() if pit else None, skip_halted=pit,
                            gap_days=self.gap_days if pit else None)

    def gone_on(self, code, date):
        """這檔在 date 當天（含）以前已經下市（官方快照才有下市日；Yahoo 快照一律 False）。"""
        dl = self.delisted.get(code)
        return dl is not None and dl <= date

    # ── 非價格資料（延遲載入）──────────────────────────────────────────────
    def close_on(self, code, ds):
        """
        某檔在某日（YYYYMMDD）或之前最後一個交易日的**還原**收盤 —— 第 7 步以前的 EPS 時間軸用它反推
        （`eps_mode="legacy"`）；新做法用 `raw_close_on`。
        """
        df = self.enriched.get(code)
        if df is None or df.empty:
            return None
        sub = df.loc[:pd.Timestamp(f"{ds[:4]}-{ds[4:6]}-{ds[6:]}")]
        return float(sub["Close"].iloc[-1]) if len(sub) else None

    def raw_close_on(self, code, ds):
        """某檔在某日（YYYYMMDD）或之前最後一個交易日的**未還原**收盤 —— EPS 時間軸反推用。"""
        s = self.raw_close().get(code)
        if s is None or s.empty:
            return None
        i = int(s.index.searchsorted(pd.Timestamp(f"{ds[:4]}-{ds[4:6]}-{ds[6:]}"), side="right")) - 1
        if i < 0:
            return None
        v = float(s.iloc[i])
        return v if v == v and v > 0 else None

    @property
    def val_dates(self):
        if self._val_dates is None:
            from services.histdata import cached_dates
            self._val_dates = cached_dates("val")
        return self._val_dates

    @property
    def eps_timeline(self):
        """
        估值快照反推的 EPS 時間軸（非官方快照的本益比來源）。fixed：用未還原收盤反推、虧損記成沒有 EPS；
        legacy：用還原收盤反推、虧損跳過（沿用轉虧前的正 EPS）。
        """
        if self._eps is None:
            from services.histdata import build_eps_timeline
            if self.eps_mode == "legacy":
                self._eps = build_eps_timeline(self.val_dates, self.close_on, record_losses=False)
            else:
                self._eps = build_eps_timeline(self.val_dates, self.raw_close_on)
        return self._eps

    def eps_codes(self):
        """EPS 時間軸裡有過正 EPS 的檔數（新做法會為虧損與沒載入的代號記「沒有 EPS」，不能直接數長度）。"""
        return sum(1 for v in self.eps_timeline.values() if any(e for _d, e in v))

    def timeline_covers(self, ds):
        """
        ds（YYYYMMDD）這天 EPS 時間軸有沒有可用的估值快照（只看日期，不看個股）：
        fixed＝ds 以前最近一份有資料的快照還沒過它之後的第一個財報公告期限；legacy＝ds 以前有任何一份。
        研究腳本拿它算「換股日有本益比的比例」，不足門檻就不跑純本益比的模型（同資券的做法）。
        """
        from services.histdata import eps_valid_through
        if self._eps_dates is None:
            self._eps_dates = sorted({d for v in self.eps_timeline.values() for d, _e in v})
        i = bisect.bisect_right(self._eps_dates, ds) - 1
        if i < 0:
            return False
        return self.eps_mode == "legacy" or ds <= eps_valid_through(self._eps_dates[i])

    def timeline_pe(self, code, pos, ds):
        """
        EPS 時間軸在第 pos 列（日期 ds＝YYYYMMDD）的 point-in-time 本益比；算不出來回 None。
        fixed（預設）：未還原收盤 ÷ EPS，最近一次是虧損或已過下一個財報公告期限就回 None；
        legacy：還原收盤 ÷ EPS、沒有期限（第 7 步以前）。
        拿證交所每日本益比當真值量過（2022-09 ~ 2026-10，每天的 pit 股票池）：虧損股被給了本益比的股票日
        從 79.5% 降到 1.2%，本益比的平均誤差從 16.2% 降到 3.6%（見 CLAUDE.md「🧾 EPS 時間軸修正」）。
        """
        from services.histdata import pe_from_timeline
        if self.eps_mode == "legacy":
            price = float(self.enriched[code]["Close"].iloc[pos])
            return pe_from_timeline(self.eps_timeline, code, ds, price, expire=False)
        price = float(self.raw_close()[code].iloc[pos])
        if not price > 0:                    # 未還原收盤缺值（NaN）或非正：沒有本益比，不要回 NaN
            return None
        return pe_from_timeline(self.eps_timeline, code, ds, price)

    @property
    def pe_source(self):
        """本益比的來源：官方快照用證交所每日本益比，其他用 EPS 時間軸（估值快照反推）。"""
        return "twse_daily" if getattr(self.snap, "official", False) else "eps_timeline"

    def official_pe(self):
        """{code: 證交所每日本益比}（與 enriched 同一批列；官方快照才有）。"""
        if self._official_pe is None:
            pe = {}
            if self.pe_source == "twse_daily":
                pe = self.snap.official_pe(list(self.enriched), period=self.period, market=self.market)
                for c, d in self.enriched.items():
                    if c not in pe or not pe[c].index.equals(d.index):
                        raise ValueError(f"{c} 的官方本益比與價格的日期對不上")
            self._official_pe = pe
        return self._official_pe

    def industry_map(self, date=None):
        """
        產業分類。有快照時依日期取（2007-07-02 拆分類以前用當年的總類，見 `Snapshot.industry_map`），
        沒有快照（合成資料、App）就是目前凍結或即時的那份。
        """
        if self.snap is not None:
            try:
                return self.snap.industry_map(date)
            except TypeError:              # 測試用的假快照沒有 date 參數
                return self.snap.industry_map()
        from services.sector import industry_map
        return industry_map()

    def _use_industries(self, date):
        """
        把當天該用的分類凍結成全域那份（`sector.freeze_industry_map`），策略的族群排名
        （`strategies.prepare_ctx` → `sector.analyse_sectors`）讀的就是它。只在分類真的換了才重凍結。
        """
        if self.snap is None:
            return
        imap = self.industry_map(date)
        if imap is not self._frozen_industries:
            from services.sector import freeze_industry_map
            freeze_industry_map(imap)
            self._frozen_industries = imap

    # ── 當日訊號 ────────────────────────────────────────────────────────────
    def rows(self, date, cand, potential=False, pe=False, limitup=False, require_future=0):
        """
        當日每檔的訊號 row（與 App 的掃描同一套函式）。順序跟 cand 一樣（依成交金額）。

        每個 row 有 stock_id、trend_score、above_ma120、mom250、mom60、total_score，
        以及引擎用的 `_pos`（該股自己的列號）與 `_close`（當日收盤）。
        potential／pe／limitup 為 True 時才算那些欄位（潛力分最花時間）。
        pe=True 的本益比：官方快照用證交所當天公布的本益比（與 App 讀的官方本益比是同一個數字，
        虧損是空值）；Yahoo 快照退回 EPS 時間軸（估值快照反推，2022-09 以前沒有；`timeline_pe`）。
        見 `pe_source`。

        ⚠️ require_future＝N 時，未來 N 列不存在的股票不放進當天的排名 —— 這是**舊做法**，
           用到了未來資訊（之後停牌、下市的股票會被事先剔除，百分位的分母也跟著變）。
           只為了重現舊結果而保留；新程式用 0。
        """
        from services.potential import calculate_potential_score
        ds = date.strftime("%Y%m%d")
        self._use_industries(date)          # 2007-07-02 以前用當年的總類（族群排名與同業本益比都看它）
        official = self.official_pe() if pe and self.pe_source == "twse_daily" else None
        out, facts = [], []
        for _to, code, pos in cand:
            d = self.enriched[code]
            if require_future and pos + int(require_future) >= len(d):
                continue
            sl = d.iloc[:pos + 1]
            close = float(sl["Close"].iloc[-1])
            pot = {}
            if potential:
                try:
                    pot = calculate_potential_score(
                        sl, {}, {}, 50, {"positive": [], "negative": []}, None)
                except Exception:
                    continue
            if not pe:
                pe_ratio = None
            elif official is not None:
                v = float(official[code].iloc[pos])
                pe_ratio = v if v == v else None
            else:
                pe_ratio = self.timeline_pe(code, pos, ds)
            row = {"stock_id": code, "_pos": pos, "_close": close,
                   "pe_ratio": pe_ratio,
                   "potential": pot, "is_limit_up": False, "max_streak": 0}
            if limitup:
                lu = limit_up_at(d, pos)
                # 判定條件與 App 逐字相同（universe.scan_universe 也是這兩行）
                row["is_limit_up"] = (lu["max_streak"] >= MIN_STREAK
                                      and lu["last_days_ago"] <= MAX_DAYS_AGO)
                row["max_streak"] = lu["max_streak"]
            row["mom250"] = pct_n(sl["Close"], 250)
            row["mom60"] = pct_n(sl["Close"], 60)
            row["total_score"] = 50     # 綜合評分無法還原（含新聞／基本面），給中性值
            out.append(row)
            facts.append(raw_factors(sl))
        if not out:
            return out
        # 連續趨勢分：與 App 完全同一套（當日橫斷面百分位）
        ranks = {f: pct_rank_column([x.get(f) for x in facts]) for f in FACTOR_WEIGHTS}
        tw = sum(FACTOR_WEIGHTS.values())
        for i, r in enumerate(out):
            r["trend_score"] = sum(ranks[f][i] * w for f, w in FACTOR_WEIGHTS.items()) / tw
            r["above_ma120"] = facts[i].get("dist_ma120")
        if pe:
            # 相對同業的本益比 —— 同一天的 point-in-time 本益比算同業中位數
            # （與 App 同一個實作 `sector.pe_medians`）
            from services.sector import pe_medians, rel_pe_pct
            imap = self.industry_map(date)
            med = pe_medians({r["stock_id"]: r["pe_ratio"] for r in out})
            for r in out:
                ind = (imap.get(r["stock_id"]) or {}).get("name")
                row_med = med.get(ind) or {}
                r["pe_peer"] = ({"industry": ind, **row_med} if row_med else {})
                r["pe_rel_pct"] = rel_pe_pct(r["pe_ratio"], row_med.get("median"))
        return out

    # ── 價格 ────────────────────────────────────────────────────────────────
    def _volume(self, code):
        v = self._vol.get(code)
        if v is None:
            d = self.enriched[code]
            v = d["Volume"].to_numpy(dtype=float) if "Volume" in d.columns else None
            self._vol[code] = v
        return v

    @property
    def gap_days(self):
        """
        資料缺口日：同一天有 GAP_DAY_SHARE 以上、而且至少 GAP_DAY_MIN 檔股票零成交。
        那是 Yahoo 漏了那天的資料（補成量為 0 的平盤 K 棒），不是幾十檔同時停牌；
        5 年樣本裡的例子是 2024-01-15（112 檔零量，^TWII 的量也是 0）。只用當天的橫斷面，不看未來。
        有價格快照時看**全市場**（`Snapshot.zero_volume_counts`），與這次載入幾檔無關；
        沒有快照（合成資料）才用手上這幾檔。
        門檻是經驗值：3% 以下、但也有二十多檔零量的日子（例如 2024-03-18、03-25、03-26）仍當成停牌。
        """
        if self._gap is None and getattr(self.snap, "official", False):
            self._gap = frozenset()          # 官方資料：零量就是沒有成交，沒有資料缺口
        if self._gap is None:
            counts = None
            if self.snap is not None and hasattr(self.snap, "zero_volume_counts"):
                counts = self.snap.zero_volume_counts(period=self.period, market=self.market)
            else:
                vol = pd.DataFrame({c: d["Volume"] for c, d in self.enriched.items()
                                    if "Volume" in d.columns})
                if not vol.empty:
                    counts = pd.DataFrame({"has": vol.notna().sum(axis=1), "zero": (vol == 0).sum(axis=1)})
            if counts is None or counts.empty:
                self._gap = frozenset()
            else:
                share = counts["zero"] / counts["has"].where(counts["has"] > 0)
                self._gap = frozenset(counts.index[(share >= GAP_DAY_SHARE)
                                                   & (counts["zero"] >= GAP_DAY_MIN)])
        return self._gap

    @property
    def delisted(self):
        """{代號: 終止上市日}。只有官方快照有；Yahoo 快照與合成資料是空的。"""
        if self._delisted is None:
            dl = {}
            if self.snap is not None and hasattr(self.snap, "delisted"):
                dl = {c: pd.Timestamp(d) for c, d in self.snap.delisted(self.market).items()}
            self._delisted = dl
        return self._delisted

    def liquidated(self, code, j):
        """
        大盤日曆第 j 天時這檔已經下市（終止上市日 ≤ 那天）而且之後再也沒有 K 棒：
        持有者以最後收盤出清。只用在「賣」—— 已下市的股票不能買（`mark_at` 照樣回不能交易）。
        """
        dl = self.delisted.get(code)
        if dl is None:
            return False
        date = self.common[j]
        d = self.enriched.get(code)
        return date >= dl and (d is None or d.empty or d.index[-1] < date)

    def halted(self, code, pos):
        """該股第 pos 列是不是停牌：成交量 0，而且那天不是資料缺口日。"""
        vol = self._volume(code)
        if vol is None or not (vol[pos] == 0):
            return False
        return self.enriched[code].index[pos] not in self.gap_days

    def mark_at(self, code, j, execution="next_open"):
        """
        持倉模擬用：大盤日曆第 j 天（換股的成交日）這檔的 (價格, 能不能交易)。
          close：第 j 天（或之前最後一個交易日）的收盤，一律當作能交易（舊做法）。
          next_open／next_close：第 j 天有成交就是那天的開盤／收盤；那天停牌或沒有 K 棒，
          就回 (最後收盤, False) —— 這個價只能拿來記值，不能拿來成交。
        """
        d = self.enriched.get(code)
        if d is None or d.empty:
            return None, False
        date = self.common[j]
        idx = d.index
        if execution == "close":
            pos = idx.searchsorted(date, side="right") - 1
            return (float(d["Close"].iloc[pos]), True) if pos >= 0 else (None, False)
        if execution not in EXECUTIONS:
            raise ValueError(f"execution 只能是 {EXECUTIONS}，收到 {execution!r}")
        pos = idx.searchsorted(date, side="left")
        if pos < len(d) and idx[pos] == date:
            if self.halted(code, pos):
                return float(d["Close"].iloc[pos]), False
            v = float(d["Open" if execution == "next_open" else "Close"].iloc[pos])
            if not (v == v) or v <= 0:          # 開盤缺值（Yahoo 偶爾給 0）就用那天的收盤
                v = float(d["Close"].iloc[pos])
            return v, True
        # 那天沒有 K 棒：停牌、還沒上市或資料已經結束
        return (float(d["Close"].iloc[pos - 1]), False) if pos > 0 else (None, False)

    def exec_fill(self, code, date, execution="next_open"):
        """
        在 `date` 收盤後依訊號成交：回傳 (價格, 實際成交那根 K 棒的日期)；沒有價格回 (None, None)。
          close       → 當日（或之前最後一個交易日）的收盤（舊做法；停牌中也照這個價）
          next_open   → date 之後第一個**沒有停牌**的交易日的開盤（停牌就順延；見 `halted`）
          next_close  → 同上，那天的收盤
        之後再也沒有成交就用最後收盤（日期記最後一根）—— 不丟掉、也不假設還能成交在別的價。
        持有期報酬（forward_returns）用它；持倉模擬改用 `mark_at`（停牌就這次不交易，不順延）。
        """
        d = self.enriched.get(code)
        if d is None or d.empty:
            return None, None
        idx = d.index
        if execution == "close":
            pos = idx.searchsorted(date, side="right") - 1
            return (float(d["Close"].iloc[pos]), idx[pos]) if pos >= 0 else (None, None)
        if execution not in EXECUTIONS:
            raise ValueError(f"execution 只能是 {EXECUTIONS}，收到 {execution!r}")
        if date < idx[0]:
            # 那天這檔還沒有任何 K 棒（還沒上市；0050 這類基準的序列比股票晚開始）：沒有價格可成交，
            # 不能順延到第一根 K 棒 —— 那會讓進場與出場都落在同一根，報酬變成假的 0%
            return None, None
        pos = idx.searchsorted(date, side="right")
        # Yahoo 把停牌日補成量為 0 的平盤 K 棒：那幾天其實買賣不到（資料缺口日除外）
        while pos < len(d) and self.halted(code, pos):
            pos += 1
        if pos >= len(d):
            return float(d["Close"].iloc[-1]), idx[-1]
        v = float(d["Open" if execution == "next_open" else "Close"].iloc[pos])
        if not (v == v) or v <= 0:          # 開盤缺值（Yahoo 偶爾給 0）就用那天的收盤
            v = float(d["Close"].iloc[pos])
        return v, idx[pos]

    def exec_price(self, code, date, execution="next_open"):
        """`exec_fill` 的價格（見那裡的規則）。"""
        return self.exec_fill(code, date, execution)[0]

    def trailing_vol(self, code, di):
        """
        `code` 在聯集日曆第 di 天（含）以前、自己最後 VOL_LOOKBACK 個交易日的日報酬標準差。
        只用到 di 當天收盤為止的價格（訊號日收盤就知道），報酬用還原收盤（除權息不算漲跌）。
        停牌補的平盤 K 棒報酬是 0，照算（那段期間真的沒有波動）。少於 VOL_MIN_OBS 個報酬回 None。
        """
        ser = self._vol_series.get(code)
        if ser is None:
            d = self.enriched.get(code)
            if d is None:
                return None
            ser = (d["Close"].pct_change()
                   .rolling(VOL_LOOKBACK, min_periods=VOL_MIN_OBS).std(ddof=1))
            self._vol_series[code] = ser
        pos = ser.index.searchsorted(self.common[di], side="right") - 1
        if pos < 0:
            return None
        v = ser.iloc[pos]
        return float(v) if np.isfinite(v) and v > 0 else None

    def close_wide(self):
        """聯集日曆上的收盤表（各股停牌時沿用最後收盤）—— 逐日記淨值用。"""
        if self._close_wide is None:
            self._close_wide = (pd.DataFrame({c: d["Close"] for c, d in self.enriched.items()})
                                .reindex(self.common).ffill())
        return self._close_wide

    def close_matrix(self):
        """
        `close_wide` 的 numpy 陣列與 {代號: 欄位}。逐日記淨值每一段都要切一次，用 pandas 依代號選欄
        太慢（每天評分、上百條基準路徑時佔掉三成時間）；值完全相同。
        """
        if self._close_np is None:
            cw = self.close_wide()
            self._close_np = (cw.to_numpy(dtype=float), {c: i for i, c in enumerate(cw.columns)})
        return self._close_np

    def forward_returns(self, row, di, horizons, execution="next_open", calendar="market"):
        """
        持有 h 日的報酬（%），{h: 報酬}；算不出來回 None。

        calendar="own"（舊做法，只配 execution="close"）：該股自己的第 h 列收盤 ÷ 當日收盤。
          停牌的股票「第 h 列」可能是好幾週後；未來不足 h 列就算不出來（呼叫端會剔除）。
        calendar="market"：大盤日曆第 h 天，兩端都用 exec_price —— close 時停牌沿用最後收盤，
          next_open／next_close 時遇到停牌就順延到之後第一個有成交的交易日（出場可能晚於第 h 天）。
        """
        code = row["stock_id"]
        if calendar == "own":
            if execution != "close":
                raise ValueError("calendar='own' 只支援 execution='close'（舊做法）")
            d = self.enriched[code]
            pos, close = row["_pos"], row["_close"]
            out = {}
            for h in horizons:
                if pos + h >= len(d):
                    return None
                out[h] = (float(d["Close"].iloc[pos + h]) / close - 1) * 100
            return out
        if calendar != "market":
            raise ValueError(f"calendar 只能是 'own' 或 'market'，收到 {calendar!r}")
        p0 = self.exec_price(code, self.common[di], execution)
        if not p0:
            return None
        out = {}
        for h in horizons:
            j = di + h
            if j >= len(self.common):
                return None
            p1 = self.exec_price(code, self.common[j], execution)
            if not p1:
                return None
            out[h] = (p1 / p0 - 1) * 100
        return out

    def bench_series(self, symbol="^TWII"):
        """指數／ETF 的日線（還原權值）—— 從價格快照讀，例如 '0050'。"""
        if self.snap is None:
            raise ValueError("這份 ResearchData 沒有價格快照，拿不到指數")
        return self.snap.index(symbol, period="max")


# ════════════════════════════════════════════════════════════════════════
# 持倉模擬
# ════════════════════════════════════════════════════════════════════════

def score_grid(data, grid, sdef, ctx, topn=10, stocks=400, min_turnover=1e7,
               rows_kw=None, progress=None, universe="pit"):
    """
    每個網格點算一次：股票池、選中名單（前 topn）、完整排序、分數、當日收盤。
    算一次就能給所有換股頻率與出場規則共用。少於 50 檔的網格點記 None。
    rows_kw：傳給 `ResearchData.rows`（潛力分、本益比、漲停 —— 只有用得到的策略才要算）。
    """
    from services.strategies import select
    rows_kw = rows_kw or {}
    book = []
    for k, di in enumerate(grid):
        date = data.common[di]
        if progress and k % 20 == 0:
            progress(k, len(grid), date)
        cand = data.universe(date, stocks, min_turnover, mode=universe)
        rows = data.rows(date, cand, **rows_kw)
        if len(rows) < 50:
            book.append(None)
            continue
        try:
            sel = select(sdef, rows, ctx)[:topn]
        except Exception:
            sel = []
        # 出場規則要用到「這一天的完整排序與分數」，不是只有前 N 名
        ordered = sorted(rows, key=lambda r: -r.get("trend_score", 0))
        book.append({
            "date": date, "di": di,
            "picks": [r["stock_id"] for r in sel],
            "universe": [r["stock_id"] for r in rows],
            "close": {r["stock_id"]: r["_close"] for r in rows},
            "rank": {r["stock_id"]: i for i, r in enumerate(ordered)},
            "score": {r["stock_id"]: r.get("trend_score", 0) for r in rows},
        })
    return book


class _Prices:
    """
    網格點上的價格。
      舊做法（missing="drop"）：只有當期股票池的收盤。
      新做法：各股自己的價格（`ResearchData.mark_at`）—— 收盤成交用訊號日收盤；次日成交用隔天的
      開盤／收盤，隔天停牌或沒有 K 棒就記最後收盤，並標成這次不能交易（`tradable`）。
    """

    def __init__(self, data, grid, book, execution, missing):
        self.data, self.grid, self.book = data, grid, book
        self.execution, self.missing = execution, missing
        self._cache = {}

    def _mark(self, k, code):
        key = (k, code)
        if key not in self._cache:
            j = self.grid[k] if self.execution == "close" else self.grid[k] + 1
            self._cache[key] = self.data.mark_at(code, j, self.execution)
        return self._cache[key]

    def at(self, k, code):
        if self.missing == "drop":
            if self.execution != "close":
                raise ValueError("missing='drop'（舊做法）只支援 execution='close'")
            return (self.book[k] or {}).get("close", {}).get(code)
        return self._mark(k, code)[0]

    def tradable(self, k, code):
        """第 k 個網格點這檔能不能成交。舊做法與收盤成交一律可以。"""
        if self.missing == "drop" or self.execution == "close":
            return True
        return self._mark(k, code)[1]

    def liquidated(self, k, code):
        """第 k 個網格點這檔已下市、要以最後收盤出清（舊做法 missing="drop" 不處理）。"""
        if self.missing == "drop":
            return False
        j = self.grid[k] if self.execution == "close" else self.grid[k] + 1
        return self.data.liquidated(code, j)

    def sellable(self, k, code):
        """能賣：當天能成交，或已下市（以最後收盤出清）。"""
        return self.tradable(k, code) or self.liquidated(k, code)


def grid_prices(data, grid, book, execution="next_open", missing="own"):
    """
    網格點價格的快取（`_Prices`）。同一組 grid／book／成交時點／缺價規則跑很多條路徑時
    （portfolio_sim 每天評分、每條起始位移各跑一次策略與基準），傳給 `simulate`／`benchmark` 的
    `prices` 共用，查過的價就不再查 —— 結果不變，只是不重算。
    """
    check_modes(execution, missing, mark="grid")      # 只檢查成交時點與缺價規則的組合
    return _Prices(data, grid, book, execution, missing)


def _prices_for(data, grid, book, execution, missing, prices):
    if prices is None:
        return _Prices(data, grid, book, execution, missing)
    if (prices.data is not data or prices.grid is not grid or prices.book is not book
            or prices.execution != execution or prices.missing != missing):
        raise ValueError("prices 是別的網格、名單或成交設定的價格快取，不能共用")
    return prices


def _period_return(codes, k, px, weights=None):
    """
    k → k+1 這段持有 codes 的報酬。
    weights=None：等權平均，價格缺的略過（舊做法）；有 weights：加權，價格缺的當作 0 報酬。
    回傳 (組合報酬, {代號: 個股報酬})。
    """
    rs = {}
    for c in codes:
        p0, p1 = px.at(k, c), px.at(k + 1, c)
        if p0 and p1:
            rs[c] = p1 / p0 - 1
    if weights is None:
        return (float(np.mean(list(rs.values()))) if rs else 0.0), rs
    return float(sum(w * rs.get(c, 0.0) for c, w in weights.items())), rs


def _daily_path(data, px, k, codes, weights, cash=0.0):
    """
    k → k+1 之間每個收盤的相對淨值（以 k 的成交價為 1），不含兩端的成交點。

    持有區間跟著成交時點走：
      close       → 第 k 個換股日收盤買、第 k+1 個換股日收盤賣，中間的收盤是 di0+1 … di1−1
      next_open   → 隔天開盤買、第 k+1 個換股日的隔天開盤賣，所以 **di1 當天收盤也還持有**，
                    中間的收盤是 di0+1 … di1
      next_close  → 隔天收盤買、第 k+1 個換股日的隔天收盤賣，中間的收盤是 di0+2 … di1
    持有中停牌的股票，收盤表沿用最後收盤，所以停牌期間不計漲跌、復牌那天才反映。
    weights 有給時另加現金（換股時買不到的那份）。
    """
    if not codes:
        return []
    di0, di1 = px.grid[k], px.grid[k + 1]
    if px.execution == "close":
        lo, hi = di0 + 1, di1
    elif px.execution == "next_open":
        lo, hi = di0 + 1, di1 + 1
    else:
        lo, hi = di0 + 2, di1 + 1
    hi = min(hi, len(data.common))
    if hi <= lo:
        return []
    arr, col = data.close_matrix()
    cols = [c for c in codes if c in col]
    if not cols:
        return []
    block = arr[lo:hi][:, [col[c] for c in cols]]
    p0 = np.array([px.at(k, c) or np.nan for c in cols], dtype=float)
    rel = block / p0[None, :]
    rel = np.where(np.isfinite(rel), rel, 1.0)        # 缺價沿用成交價（相對 1）
    if weights is None:
        w = np.full(len(cols), 1.0 / len(cols))
        return list(rel @ w)
    w = np.array([weights.get(c, 0.0) for c in cols], dtype=float)
    return list(rel @ w + cash)


def benchmark(data, grid, book, execution="next_open", missing="own", mark="daily",
              step=1, offset=0, prices=None):
    """
    基準：同一批可投資股票等權、**不收成本**（刻意對策略不利）。
      step=1：每個網格點重設成等權（原本的做法）。
      step>1：跟 `simulate` 一樣只在第 offset、offset+step、… 個網格點換股，持有期間權重漂移，
              第一次換股前是現金 —— 與某一條策略路徑「同一批換股日」的基準（portfolio_sim 的
              `--bench path`）。step>1 或 offset>0 只支援 missing="own"（offset>0 一律是第 offset 個
              網格點以前都拿現金，不論成交時點）。
    次日成交（missing="own"）時，換股日隔天停牌的股票賣不掉也買不到：持有中的留著（權重不動），
    其餘的錢平分給這次買得到的成份股。
    prices：同一組 grid／book／成交設定的 `grid_prices` 快取（多次呼叫共用，省掉重複查價）。
    回傳 {eq, curve（網格點）, curve_daily, rets（每段報酬）, dates（每段的結束日）}。
    """
    check_modes(execution, missing, mark)
    if step < 1 or offset < 0:
        raise ValueError(f"step 要 ≥ 1、offset 要 ≥ 0，收到 step={step}、offset={offset}")
    if (step > 1 or offset > 0) and missing != "own":
        raise ValueError("step>1（持有期間權重漂移）或 offset>0 只支援 missing='own'")
    px = _prices_for(data, grid, book, execution, missing, prices)
    halts = missing == "own" and execution != "close"
    weighted = halts or step > 1 or offset > 0
    eq, curve, curve_d, rets, dates = 1.0, [1.0], [1.0], [], []
    weights, cash = {}, 0.0
    for k in range(len(grid) - 1):
        if book[k] is None or book[k + 1] is None:
            continue
        if not weighted:
            # 收盤成交一律當作能交易，但已下市的（之後再也沒有 K 棒）不能買 —— 股票池本來就不會給，這裡再擋一次
            uni = [c for c in (book[k]["universe"] or []) if not px.liquidated(k, c)]
            r, _ = _period_return(uni, k, px)
            path = _daily_path(data, px, k, uni, None) if mark == "daily" else []
        else:
            if k >= offset and (k - offset) % step == 0:
                uni = book[k]["universe"] or []
                fixed = {c: w for c, w in weights.items() if not px.sellable(k, c)}
                buy = [c for c in uni if c not in fixed and px.tradable(k, c) and not px.liquidated(k, c)]
                rem = 1.0 - sum(fixed.values())
                weights = dict(fixed)
                if buy:
                    weights.update({c: rem / len(buy) for c in buy})
                    cash = 0.0
                else:
                    cash = rem
            names = list(weights)
            path = _daily_path(data, px, k, names, weights, cash) if mark == "daily" else []
            r, rs = _period_return(names, k, px, weights)
            if 1 + r != 0:
                weights = {c: w * (1 + rs.get(c, 0.0)) / (1 + r) for c, w in weights.items()}
                cash = cash / (1 + r)
        curve_d.extend(eq * v for v in path)
        eq *= (1 + r)
        curve.append(eq)
        curve_d.append(eq)
        rets.append(r)
        dates.append(data.common[grid[k + 1]])
    return {"eq": eq, "curve": curve, "curve_daily": curve_d if mark == "daily" else curve,
            "rets": rets, "dates": dates}


def size_weights(data, di, codes, total=1.0, sizing="equal"):
    """
    把 total 分給 codes。equal＝平均分；invvol＝依 `trailing_vol(c, di)` 取倒數成比例。
    算不出波動的（上市不到 VOL_MIN_OBS 天）給其他股票倒數的中位數 —— 不能丟掉，它是選股選進來的；
    一檔都算不出就退回等權。
    """
    if not codes:
        return {}
    if sizing == "equal":
        return {c: total / len(codes) for c in codes}
    return inv_vol_weights({c: data.trailing_vol(c, di) for c in codes}, total)


def simulate(data, grid, book, step=1, offset=0, exit_mode="rank", hold_days=None,
             buf_mult=2, topn=10, grid_days=5, buy_bar=BUY_BAR,
             execution="next_open", missing="own", reweight="drift", mark="daily", prices=None,
             sizing="equal"):
    """
    跑一條淨值曲線（每 step 個網格點換一次股，從第 offset 個網格點開始）。

    exit_mode：rank（只持有當期前 N 名）／buffer（掉出前 buf_mult×N 才賣）／
               bar（分數跌破 buy_bar 才賣）／time（持滿 hold_days 個交易日就賣，當期不補回同一檔）。

    舊設定（execution=close、missing=drop、reweight=free、mark=grid）逐行重現 portfolio_sim 的
    `_simulate`：成本只算換掉的「檔數比例」，每個網格點免費重設成等權，缺價就略過那一檔。
    新設定：用各股自己的價格（`mark_at`）、持有期間權重漂移、
    換股時依權重調整量收成本（賣出含證交稅；開倉只付買進成本）、逐日記淨值。
    次日成交時，換股日隔天停牌（或沒有 K 棒）的股票這次不能交易：要賣的繼續抱著、權重不動，
    要買的這次不買（錢分給其他買得到的，都買不到就留現金）。reweight="free" 仍會把它們的權重免費重設，
    那是 free 本身的近似。
    prices：同一組 grid／book／成交設定的 `grid_prices` 快取（多條路徑共用，省掉重複查價）。
    sizing：equal（等權）或 invvol（波動倒數，見 `size_weights`；只配 reweight="drift"）。
      每次換股把能動的持股調到目標權重 —— 留著的股票也會依新的波動重新分配，調整量照收成本。

    回傳 {eq, cost, curve, curve_daily, rets（每段淨報酬，已扣成本）, dates, lives,
          turnover, rebalances, open_at_end}。
    """
    if reweight not in REWEIGHTS:
        raise ValueError(f"reweight 只能是 {REWEIGHTS}，收到 {reweight!r}")
    check_modes(execution, missing, mark, reweight)
    if sizing not in SIZINGS:
        raise ValueError(f"sizing 只能是 {SIZINGS}，收到 {sizing!r}")
    if sizing != "equal" and reweight != "drift":
        raise ValueError("sizing='invvol' 只能配 reweight='drift'（free 每個網格點都免費重設成等權）")
    if exit_mode not in EXIT_MODES:
        raise ValueError(f"exit_mode 只能是 {EXIT_MODES}，收到 {exit_mode!r}")
    if exit_mode == "time" and not hold_days:
        raise ValueError("exit_mode='time' 要給 hold_days")
    px = _prices_for(data, grid, book, execution, missing, prices)
    halts = missing == "own" and execution != "close"
    held, eq, cost_sum = [], 1.0, 0.0
    weights, cash = {}, 0.0
    sold_f, bought_f = [], []
    entered, curve, lives = {}, [1.0], []
    curve_d, rets, dates = [1.0], [], []

    for k in range(len(grid) - 1):
        if book[k] is None or book[k + 1] is None:
            continue
        eq_start = eq
        if k >= offset and (k - offset) % step == 0 and book[k]["picks"]:
            top = book[k]["picks"]
            # 換股日隔天停牌（或沒有 K 棒）的持股：賣不掉、也調不了權重，只能繼續抱著；
            # 已下市的不管出場規則一律以最後收盤出清
            frozen = [c for c in held if halts and not px.sellable(k, c)]
            gone = {c for c in held if px.liquidated(k, c)}
            expired = set()
            if exit_mode == "rank":
                keep = [c for c in held if c in top]
            elif exit_mode == "buffer":
                lim = topn * buf_mult
                keep = [c for c in held if (book[k]["rank"] or {}).get(c, 10**9) < lim]
            elif exit_mode == "bar":
                keep = [c for c in held if (book[k]["score"] or {}).get(c, 0) >= buy_bar]
            elif exit_mode == "time":
                keep, expired = [], set()
                for c in held:
                    if (k - entered.get(c, k)) * grid_days >= hold_days:
                        expired.add(c)          # 到期：真的賣掉
                    else:
                        keep.append(c)
            else:
                keep = []
            keep = [c for c in keep if c not in gone] + [c for c in frozen if c not in keep]
            # 到期的這一期不補回來，否則等於原地換手只付稅；隔天停牌買不到的這次也不買
            fill = [c for c in top if c not in keep and c not in expired
                    and (not halts or px.tradable(k, c)) and not px.liquidated(k, c)]
            new_set = keep + fill[:max(0, topn - len(keep))]
            sold = [c for c in held if c not in new_set]
            bought = [c for c in new_set if c not in held]
            if reweight == "free":
                n = max(len(new_set), 1)
                sf, bf = len(sold) / n, len(bought) / n
            else:
                fixed = {c: weights.get(c, 0.0) for c in frozen}
                movable = [c for c in new_set if c not in fixed]
                rem = 1.0 - sum(fixed.values())
                target = dict(fixed)
                if movable:
                    target.update(size_weights(data, grid[k], movable, rem, sizing))
                    new_cash = 0.0
                else:
                    new_cash = rem
                names = set(weights) | set(target)
                sf = sum(max(weights.get(c, 0.0) - target.get(c, 0.0), 0.0) for c in names)
                bf = sum(max(target.get(c, 0.0) - weights.get(c, 0.0), 0.0) for c in names)
                weights, cash = target, new_cash
            sold_f.append(sf)
            bought_f.append(bf)
            # 開倉那一次只有買進成本：證交稅是賣出才課的
            cost = (sf * SELL_COST + bf * BUY_COST) / 100
            eq *= (1 - cost)
            cost_sum += cost
            for c in sold:
                lives.append((k - entered.pop(c, k)) * grid_days)
            for c in new_set:
                entered.setdefault(c, k)
            held = new_set
        if held:
            if reweight == "free":
                r, _ = _period_return(held, k, px)
                path = _daily_path(data, px, k, held, None) if mark == "daily" else []
            else:
                path = _daily_path(data, px, k, held, weights, cash) if mark == "daily" else []
                r, rs = _period_return(held, k, px, weights)
                if 1 + r != 0:
                    weights = {c: w * (1 + rs.get(c, 0.0)) / (1 + r) for c, w in weights.items()}
                    cash = cash / (1 + r)
            curve_d.extend(eq * v for v in path)
            eq *= (1 + r)
        curve.append(eq)
        curve_d.append(eq)
        rets.append(eq / eq_start - 1)
        dates.append(data.common[grid[k + 1]])

    # ⚠️ 右設限：模擬結束時還開著的部位必然是活最久的那些（中位持有天數因此偏低）
    return {"eq": eq, "cost": cost_sum, "curve": curve,
            "curve_daily": curve_d if mark == "daily" else curve,
            "rets": rets, "dates": dates, "lives": lives,
            "turnover": float(np.mean([(s + b) / 2 for s, b in zip(sold_f, bought_f)]))
            if sold_f else 0.0,
            "rebalances": len(sold_f), "open_at_end": len(entered)}


# ════════════════════════════════════════════════════════════════════════
# 績效
# ════════════════════════════════════════════════════════════════════════

def max_drawdown(curve):
    """最大回檔（%）。"""
    peak, mdd = curve[0], 0.0
    for v in curve:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    return mdd * 100


def perf_summary(rets, bench_rets, years, curve=None, bench_curve=None,
                 rf_annual=0.016, hac_lag=4):
    """
    逐期報酬（**不重疊**，例如每 5 個交易日一段）→ 年化報酬、波動、夏普、Sortino、最大回檔、
    對基準的 beta 與年化 alpha（HAC t）、追蹤誤差、資訊比率、上下行捕獲率。

    「超額報酬」只是策略減基準；beta>1 時多頭裡的超額有一大部分只是槓桿 ——
    看 alpha 與夏普才知道選股本身有沒有用。
    """
    rs = np.asarray(rets, dtype=float)
    rb = np.asarray(bench_rets, dtype=float)
    if len(rs) != len(rb) or len(rs) < 5 or not years or years <= 0:
        return {}
    P = len(rs) / years
    rf = (1 + rf_annual) ** (1 / P) - 1
    ex_s, ex_b = rs - rf, rb - rf
    reg = ols_hac(ex_s, ex_b, hac_lag)
    vol_s = float(rs.std(ddof=1) * math.sqrt(P))
    vol_b = float(rb.std(ddof=1) * math.sqrt(P))
    act = rs - rb
    te = float(act.std(ddof=1) * math.sqrt(P))
    down = np.minimum(ex_s, 0.0)
    dd = math.sqrt(float((down ** 2).mean()) * P)
    up, dn = rb > 0, rb < 0

    def cagr(x):
        return float(np.prod(1 + x) ** (1 / years) - 1)
    out = {
        "periods": int(len(rs)), "periods_per_year": round(P, 2), "years": round(years, 2),
        "cagr": cagr(rs), "bench_cagr": cagr(rb),
        "vol": vol_s, "bench_vol": vol_b,
        "sharpe": float(ex_s.mean() * P / vol_s) if vol_s else None,
        "bench_sharpe": float(ex_b.mean() * P / vol_b) if vol_b else None,
        "sortino": float(ex_s.mean() * P / dd) if dd else None,
        "beta": reg["beta"][0] if reg.get("beta") else None,
        "alpha_annual": (reg["alpha"] * P) if reg.get("alpha") is not None else None,
        "alpha_t": reg["t"][0] if reg.get("t") and reg["t"][0] is not None else None,
        "r2": reg.get("r2"),
        "tracking_error": te,
        "info_ratio": float(act.mean() * P / te) if te else None,
        "up_capture": float(rs[up].mean() / rb[up].mean()) if up.any() and rb[up].mean() else None,
        "down_capture": float(rs[dn].mean() / rb[dn].mean()) if dn.any() and rb[dn].mean() else None,
    }
    if curve is not None:
        out["mdd"] = max_drawdown(curve)
    if bench_curve is not None:
        out["bench_mdd"] = max_drawdown(bench_curve)
    return out
