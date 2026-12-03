"""
多期滾動回測研究 — 找出最有效的選股模型。

用法:
    python3 backtest_research.py [--stocks N] [--every N] [--years N] [--topn N]

方法論（誠實性優先）:
  · 只用「可還原到當日」的價量訊號（技術／量價／低基期／ATR風報比／大盤環境）。
    基本面與新聞沒有歷史快照，納入會造成前視偏誤，因此本回測**完全排除**它們。
  · 指標具因果性（rolling/ewm 只看過去），故先對完整歷史算一次指標，再取當日該列，
    等同「當天只用當天以前的資料」，且速度快數十倍。
  · 每個換股日對全市場排名，取前 N 名，計算未來 5/20/60 交易日報酬。
  · 基準 = 同一天所有合格股票的等權平均報酬（等於「隨便買」）。
    真正有意義的是 **超額報酬 = 策略平均 − 基準**，而非絕對報酬（多頭時什麼都賺）。
"""

import argparse
import datetime
import json
import os
import statistics as stat
import sys

sys.path.insert(0, ".")

from services import trial_ledger as ledger
from services.technical import (
    calculate_technical_score, calculate_horizon_scores, analyze_volume_price, calculate_risk_plan,
)
from services.potential import calculate_potential_score
from services.price_snapshot import (
    open_snapshot, add_cli_arg as add_snapshot_arg, frozen_inputs_note,
    INPUT_MIN_COVERAGE,
)
from services.backtest_stats import (
    t_newey_west, t_stat, nonoverlap, significance, excess_persistence,
)
from services.backtest_engine import (
    ResearchData, min_len_for, add_research_args, check_research_args, engine_note, official_guard, survivorship_note,
)

# App 讀的實證檔。先前這支腳本只印不存，於是這個檔案沒有任何程式能重現。
_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "backtest_results.json")

FWD = (5, 20, 60)          # 交易日：約 1週 / 1個月 / 3個月
MIN_HISTORY = 260          # 評分所需最少歷史長度

# ── 可還原到歷史日期的「非價量」資料 ─────────────────────────────────────────
# 先前結論說「基本面無法回測」只對了一半：ROE／營收成長確實沒有歷史快照，
# 但**估值面（本益比／殖利率／股價淨值比）證交所有逐日資料**（BWIBBU_d），
# 融資籌碼也有（MI_MARGN）。
# 2026-10 起兩者都改走 services/histdata：研究時讀價格快照裡凍結的副本，不連網。
_val_cache, _mgn_cache = {}, {}
_val_fetch_failures = []


def get_hist_valuation(date_str):
    """
    {code: {pe, dy, pb}} 於指定日期（YYYYMMDD）。

    2026-10 起改走 `services.histdata.valuation_snapshot`：研究時讀價格快照裡凍結的副本，
    不連網。先前這裡每次執行都即時打 BWIBBU_d，限流狀況一變，結果就跟著變。
    查不到的日期照舊記進 `_val_fetch_failures`，報表會示警 ——
    「資料抓不到」不能偽裝成「因子無效」。0 一律當成缺值（與先前自己解析時的規則相同）。
    """
    if date_str in _val_cache:
        return _val_cache[date_str]
    from services.histdata import valuation_snapshot
    snap = valuation_snapshot(date_str)
    if snap is None:
        _val_fetch_failures.append(date_str)
        snap = {}
    out = {code: {k: (rec.get(k) or None) for k in ("pe", "dy", "pb")}
           for code, rec in snap.items()}
    _val_cache[date_str] = out
    return out


def get_hist_margin(date_str):
    """
    {code: {usage_pct, change_pct}} 於指定日期。

    2026-10 起改走 `services.histdata.margin_snapshot`（研究時讀凍結副本、不連網）。
    先前這裡每次都直接打證交所 MI_MARGN、沒有磁碟快取：同一份資料重跑，
    融資類模型會因當下限流與否得到不同數字（實測「長線+融資減少」+1.69% 與 −0.40%）。
    """
    if date_str in _mgn_cache:
        return _mgn_cache[date_str]
    from services.histdata import margin_snapshot
    tbl = margin_snapshot(date_str) or {}
    out = {code: {"usage_pct": rec.get("usage_pct"), "change_pct": rec.get("change_pct")}
           for code, rec in tbl.items()}
    _mgn_cache[date_str] = out
    return out

# 台股來回交易成本：手續費 0.1425%×2（買賣各一次）+ 賣出證交稅 0.3% ≈ 0.585%
# 不扣成本的回測會嚴重高估短週期策略（週轉越快越失真）
ROUND_TRIP_COST = 0.585


# ── 模型定義 ──────────────────────────────────────────────────────────────────
# 每個模型 = (名稱, 排序函式, 過濾函式)。sig 是當日算好的訊號字典。
def _m(name, key, filt=None, desc="", needs=()):
    """needs：這個模型依賴的非價量資料（"mgn" 資券、"val" 估值）。
    當天沒有那份資料就跳過這一期；整體命中不足 INPUT_MIN_COVERAGE 就整個不輸出 ——
    否則濾網裡的「缺值就放行」會讓它悄悄變成沒加濾網的基礎模型。"""
    return {"name": name, "key": key, "filter": filt, "desc": desc, "needs": tuple(needs)}


MODELS = [
    _m("綜合強勢(技術)", lambda s: s["tech"], None,
       "純技術評分排序"),
    _m("極短線", lambda s: s["h_ultra"], None, "1-3天動能"),
    _m("短線", lambda s: s["h_short"], None, "1週波段"),
    _m("中線", lambda s: s["h_medium"], None, "1個月趨勢"),
    _m("長線", lambda s: s["h_long"], None, "半年結構"),
    _m("潛力潛伏", lambda s: s["pot"], None,
       "低基期為主（話題/前瞻中性）"),
    _m("低基期純粹", lambda s: s["low_base"], None,
       "只看『還沒漲』"),
    _m("攻守兼備", lambda s: (max(s["tech"], 0) * max(s["pot"], 0)) ** 0.5,
       lambda s: s["tech"] >= 48 and s["low_base"] >= 45 and (s["rr"] or 0) >= 1.5,
       "技術×潛力幾何平均 + R:R≥1.5"),
    _m("攻守兼備(無RR)", lambda s: (max(s["tech"], 0) * max(s["pot"], 0)) ** 0.5,
       lambda s: s["tech"] >= 48 and s["low_base"] >= 45,
       "同上但不濾風報比"),
    _m("低基期+技術轉強", lambda s: 0.5 * s["low_base"] + 0.5 * s["tech"],
       lambda s: s["low_base"] >= 55 and s["tech"] >= 55,
       "低檔且技術已轉強"),
    _m("高風報比", lambda s: (s["rr"] or 0), lambda s: (s["rr"] or 0) >= 1.0,
       "純粹依 ATR 風報比排序"),
    _m("短線+高RR", lambda s: s["h_short"],
       lambda s: (s["rr"] or 0) >= 2.0, "短線分排序，只取 R:R≥2"),
    _m("反向(買最弱)", lambda s: -s["tech"], None,
       "對照組：買技術最差的"),

    # ── 新增：原始動能因子（檢驗複合分數是否真的比單純動能好）──────────────
    _m("純動能60日", lambda s: (s["r60"] or -999), lambda s: s["r60"] is not None,
       "只看近60日漲幅"),
    _m("純動能120日", lambda s: (s["r120"] or -999), lambda s: s["r120"] is not None,
       "只看近120日漲幅"),
    _m("純動能250日", lambda s: (s["r250"] or -999), lambda s: s["r250"] is not None,
       "只看近250日漲幅"),
    _m("動能12-1", lambda s: (s["mom_12_1"] or -999),
       lambda s: s["mom_12_1"] is not None, "年動能扣掉最近1個月(學術標準)"),

    # ── 新增：長線分 + 各種輔助過濾（能否再提升）──────────────────────────
    _m("長線+低波動", lambda s: s["h_long"],
       lambda s: (s["atr_pct"] or 99) <= 3.5, "長線分但排除高波動股"),
    _m("長線+量能確認", lambda s: s["h_long"], lambda s: s["vol_adj"] >= 0,
       "長線分且量價未轉弱"),
    _m("長線+不追高", lambda s: s["h_long"], lambda s: s["pos"] <= 85,
       "長線分但排除已逼近52週高點"),
    _m("長線×動能", lambda s: s["h_long"] * (1 + (s["r120"] or 0) / 100),
       lambda s: s["r120"] is not None, "長線分乘上120日動能"),

    # ── 週期分數的組合（檢驗中/短/極短線是否能為長線加值）──────────────────
    _m("長線+中線雙確認", lambda s: s["h_long"], lambda s: s["h_medium"] >= 60,
       "長線分排序，且中線分≥60"),
    _m("長線+短線確認", lambda s: s["h_long"], lambda s: s["h_short"] >= 60,
       "長線分排序，且短線分≥60"),
    _m("長線+極短線確認", lambda s: s["h_long"], lambda s: s["h_ultra"] >= 60,
       "長線分排序，且極短線分≥60"),
    _m("長線+中線平均", lambda s: 0.5 * s["h_long"] + 0.5 * s["h_medium"], None,
       "長線與中線各半加權"),

    # ── 長線分「平手」處理：156/566 檔並列 94 分（滿分），取前10名等於亂數挑。
    # 分數本身是 50 + 幾個離散跳點（±14/±12/±8/+10）疊出來，最高就是 94。
    # 測試：同分時再用連續指標排序，能不能把「碰運氣」變成「有依據」。
    _m("長線分(現行,平手不處理)", lambda s: s["h_long"], None, "對照組：與現行完全相同"),
    _m("長線分+動能破平手", lambda s: (s["h_long"], s["r120"] or -999), None,
       "同分時比 120 日報酬"),
    _m("長線分+距季線破平手", lambda s: (s["h_long"], s["above_ma120"] or -999), None,
       "同分時比高出季線幾 %"),
    _m("長線分+技術分破平手", lambda s: (s["h_long"], s["tech"]), None,
       "同分時比綜合技術分"),
    _m("長線分+量價破平手", lambda s: (s["h_long"], s["vol_adj"]), None,
       "同分時比量價分"),

    # ── 題材/族群輪動：強勢族群裡的落後股（補漲）是否真的有效？────────────
    # 注意：這與「個股低基期」是不同的假設——族群動能(順勢) + 個股落後(逆勢)。
    _m("強勢族群龍頭", lambda s: s["sec_mom"] if s["sec_mom"] is not None else -999,
       lambda s: s["sec_mom"] is not None and s["sec_rank"] <= 5 and s["pos"] >= 70,
       "前5強族群中、自己也強勢的"),
    _m("強勢族群落後股", lambda s: (s["sec_gap"] if s["sec_gap"] is not None else -999),
       lambda s: (s["sec_gap"] is not None and s["sec_rank"] <= 5
                  and s["pos"] <= 60 and s["h_long"] >= 55),
       "前5強族群中、自己還沒跟上的（補漲）"),
    _m("強勢族群+長線分", lambda s: s["h_long"],
       lambda s: s["sec_rank"] is not None and s["sec_rank"] <= 5,
       "只在前5強族群裡挑長線分最高"),
    _m("弱勢族群落後股(對照)", lambda s: (s["sec_gap"] or -999),
       lambda s: (s["sec_gap"] is not None and s["sec_rank"] is not None
                  and s["sec_rank"] >= 20 and s["pos"] <= 60),
       "對照組：弱勢族群裡的落後股"),

    # ── 多重確認：疊加過濾條件會不會因候選太少而反效果？──────────────────
    _m("長線+量能+融資", lambda s: s["h_long"],
       lambda s: s["vol_adj"] >= 0 and ((s["mgn_chg"] is None) or s["mgn_chg"] <= 0),
       "長線分 + 量價未轉弱 + 融資未增", needs=("mgn",)),
    _m("長線+量能+中線", lambda s: s["h_long"],
       lambda s: s["vol_adj"] >= 0 and s["h_medium"] >= 60,
       "長線分 + 量價未轉弱 + 中線≥60"),
    _m("長線+四重確認", lambda s: s["h_long"],
       lambda s: (s["vol_adj"] >= 0 and s["h_medium"] >= 60
                  and ((s["mgn_chg"] is None) or s["mgn_chg"] <= 0)),
       "長線分 + 量價 + 中線 + 融資 全部要過", needs=("mgn",)),

    # ── 估值面（歷史可還原：證交所 BWIBBU_d）──────────────────────────────
    _m("低本益比(價值)", lambda s: -(s["pe"] or 9999),
       lambda s: s["pe"] is not None and 0 < s["pe"] < 100, "純價值：本益比越低越前面", needs=("val",)),
    _m("高殖利率", lambda s: (s["dy"] or -1),
       lambda s: s["dy"] is not None and s["dy"] > 0, "純殖利率排序", needs=("val",)),
    _m("低股價淨值比", lambda s: -(s["pb"] or 9999),
       lambda s: s["pb"] is not None and 0 < s["pb"] < 20, "純 P/B 排序", needs=("val",)),
    _m("長線+合理估值", lambda s: s["h_long"],
       lambda s: s["pe"] is not None and 0 < s["pe"] < 30,
       "長線分但排除本益比>30", needs=("val",)),
    _m("長線+高殖利率", lambda s: s["h_long"],
       lambda s: (s["dy"] or 0) >= 3, "長線分且殖利率≥3%", needs=("val",)),

    # ── 融資籌碼（歷史可還原：證交所 MI_MARGN）────────────────────────────
    _m("長線+融資健康", lambda s: s["h_long"],
       lambda s: (s["mgn_usage"] is None) or s["mgn_usage"] < 15,
       "長線分且融資使用率<15%", needs=("mgn",)),
    _m("長線+融資減少", lambda s: s["h_long"],
       lambda s: (s["mgn_chg"] is None) or s["mgn_chg"] <= 0,
       "長線分且融資餘額未增加", needs=("mgn",)),
    _m("融資使用率高(反向)", lambda s: (s["mgn_usage"] or -1),
       lambda s: s["mgn_usage"] is not None, "對照：專買散戶槓桿最重的", needs=("mgn",)),
]

# 需要「大盤翻空就空手」的模型（單獨處理，因為要記錄 0% 而非略過）
CASH_WHEN_BEAR = "長線+多頭才進場"


def _ret(close, n):
    """n 個交易日報酬 %，資料不足回 None。"""
    if len(close) <= n:
        return None
    past = float(close.iloc[-n - 1])
    return ((float(close.iloc[-1]) / past - 1) * 100) if past else None


def build_signals(df_slice):
    """由『截至當日』的資料算出所有可還原訊號。"""
    tech, _ = calculate_technical_score(df_slice)
    hz = calculate_horizon_scores(df_slice)
    vol = analyze_volume_price(df_slice)
    # 話題/前瞻/空間給中性值 → 不影響同日彼此排名
    pot = calculate_potential_score(
        df_slice, {}, {}, 50, {"positive": [], "negative": []}, None
    )
    risk = calculate_risk_plan(df_slice) or {}
    c = df_slice["Close"]
    r250, r20 = _ret(c, 250), _ret(c, 20)
    return {
        "tech": tech,
        "h_ultra": hz["ultra_short"]["score"],
        "h_short": hz["short"]["score"],
        "h_medium": hz["medium"]["score"],
        "h_long": hz["long"]["score"],
        "pot": pot["total"],
        "low_base": pot["low_base"],
        "pos": pot["position_pct"],
        "rr": risk.get("rr"),
        "stop": risk.get("stop"),
        "atr_pct": risk.get("atr_pct"),
        "vol_adj": vol.get("score_adj", 0),
        # 原始動能因子（學術標準）：用來檢驗我們的複合分數是否真的優於單純動能
        "r60": _ret(c, 60),
        "r120": _ret(c, 120),
        "r250": r250,
        # 12-1 動能：跳過最近一個月，避開短期反轉效應
        "mom_12_1": (r250 - r20) if (r250 is not None and r20 is not None) else None,
        # 距季線幅度（連續值，用來打破長線分的平手）
        "above_ma120": (
            (float(c.iloc[-1]) / float(df_slice["MA120"].iloc[-1]) - 1) * 100
            if "MA120" in df_slice.columns and df_slice["MA120"].iloc[-1] == df_slice["MA120"].iloc[-1]
            else None),
        # 族群欄位在掃描迴圈中回填（此處給預設值避免 KeyError）
        "sec_rank": None, "sec_mom": None, "sec_gap": None,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-key", default=None,
                    help="寫進 backtest_results.json 的哪一個 run（預設依 --years 判斷）")
    ap.add_argument("--pool", type=int, default=0,
                    help="用價格快照清單的前幾檔（0 ＝全部上市）。可投資範圍由當日流動性決定")
    ap.add_argument("--stocks", type=int, default=400,
                    help="每個換股日的可投資範圍（依當日流動性取前 N 檔）")
    ap.add_argument("--every", type=int, default=10, help="每隔幾個交易日換股一次")
    ap.add_argument("--years", type=float, default=2.0, help="回測涵蓋幾年")
    ap.add_argument("--topn", type=int, default=10, help="每次選前幾名")
    ap.add_argument("--valuation", action="store_true",
                    help="使用歷史估值(本益比/殖利率/PB)，讀價格快照裡凍結的資料。"
                         "快照通常只有每月一份，命中不足九成時估值類模型不輸出")
    # 共用引擎的選項（services/backtest_engine.add_research_args）：第 5 步起預設是新設定。重現舊結果加
    # --snapshot 20261022-1737 --universe legacy --execution close --forward legacy（官方快照不准配舊的持有期報酬）
    add_research_args(ap)
    add_snapshot_arg(ap)
    args = ap.parse_args()
    check_research_args(ap, args)

    print(f"設定: 前{args.stocks}檔流動股 / 每{args.every}交易日換股 / "
          f"近{args.years}年 / 每次選前{args.topn}名\n")

    models_out = {}
    print("① 取得上市清單與歷史資料…")
    # ⚠️ 池子用今天的成交金額排序取前 N 檔＝前視偏誤（後來才變熱門的股票
    #    多半是因為漲了很多）。改成下載全部上市，實際可投資範圍由迴圈裡
    #    「近 20 日平均成交金額 ≥ 2000 萬」這條**當日**條件決定。
    # 價格、上市清單、產業分類一律來自凍結的價格快照（services/price_snapshot），
    # 不再即時下載 —— 同一份快照重跑，結果逐位元相同。
    snap = open_snapshot(args.snapshot)
    bad = official_guard(snap, forward=args.forward)
    if bad:
        sys.exit("❌ " + bad)
    print(f"價格快照 {snap.id}（資料截止 {snap.asof.date()}）")
    codes = snap.pool(args.pool)
    period = "max" if args.start else "5y"
    frames = snap.history(codes, period=period)
    print(f"   取得 {len(frames)} 檔歷史資料")

    print("② 預先計算指標（一次算完，之後切片即為當日狀態）…")
    data = ResearchData.from_frames(frames, snap=snap, period=period,
                                    min_len=min_len_for(args.universe, MIN_HISTORY + max(FWD)))
    enriched, common = data.enriched, data.common
    print(f"   {len(enriched)} 檔可用")
    if not enriched:
        print("無足夠資料，結束。")
        return

    rebal = data.grid(args.years, args.every, fwd_max=max(FWD), phase=args.phase, start=args.start)
    if not rebal:
        sys.exit("沒有任何換股日（資料太短，或 --start 太晚）")
    print(f"③ 換股日 {len(rebal)} 個（{common[rebal[0]].date()} ~ "
          f"{common[len(common) - max(FWD) - 1].date()}）")

    # 大盤環境序列：用來檢驗「多頭時有效的模型，空頭是否失效」
    print("④ 判讀各換股日的大盤環境（加權指數）…")
    regime_at = {}
    try:
        tw = snap.index("^TWII", period=period)
        twc = tw["Close"]
        if hasattr(twc, "columns"):
            twc = twc.iloc[:, 0]
        ma60 = twc.rolling(60).mean()
        for i in rebal:
            date = common[i]
            past = twc.loc[:date]
            if len(past) < 70:
                regime_at[date] = "unknown"
                continue
            c = float(past.iloc[-1])
            m = float(ma60.loc[:date].iloc[-1])
            m_prev = float(ma60.loc[:date].iloc[-6])
            if c > m and m >= m_prev:
                regime_at[date] = "多頭"
            elif c < m and m < m_prev:
                regime_at[date] = "空頭"
            else:
                regime_at[date] = "震盪"
    except Exception as e:
        print(f"   （大盤資料取得失敗：{e!r}，略過分環境分析）")
    if regime_at:
        from collections import Counter
        cnt = Counter(regime_at.values())
        print("   " + "、".join(f"{k} {v} 期" for k, v in cnt.most_common()))
    print()

    industry = snap.industry_map()
    print(f"⑤ 產業別對照載入 {len(industry)} 檔\n")

    # 累積結果: model -> horizon -> list of (ret, bench)
    results = {m["name"]: {h: [] for h in FWD} for m in MODELS}
    bench_all = {h: [] for h in FWD}
    coverage = {m["name"]: 0 for m in MODELS}
    inputs_days, processed = {"mgn": 0, "val": 0}, 0      # 有資券／估值表的換股日數

    for n, i in enumerate(rebal, 1):
        date = common[i]
        industry = data.industry_map(date)      # 2007-07-02 拆分類以前用當年的總類
        # 該日的估值與融資快照（讀價格快照裡凍結的副本，不連網）
        dstr = date.strftime("%Y%m%d")
        val_map = get_hist_valuation(dstr) if args.valuation else {}
        mgn_map = get_hist_margin(dstr)
        day_inputs = {"mgn": bool(mgn_map), "val": bool(val_map)}
        # ① 先決定當日的可投資範圍：近20日均額 ≥2000萬，再取**前 --stocks 檔**。
        #
        # ⚠️ 兩件事要一起做才對得起「可比」：
        #    (a) 池子不能用今天的成交金額回頭挑（前視偏誤，已改成下載全上市）；
        #    (b) 但也不能因此把範圍從 400 檔放大到上千檔——那等於同時改了
        #        「有沒有前視」與「投資範圍多寬」兩個變因，結果歸因不了。
        #        實際撞到過：只改 (a) 時「長線」模型從 +8.49% 翻成 −2.01%，
        #        分不清是修掉偏誤還是換了池子。
        if args.universe == "pit":
            # 共用引擎的股票池：當日未還原成交金額（20 日均量）前 --stocks 檔、排除停牌與過期資料
            allowed = {code: pos for _to, code, pos in
                       data.universe(date, args.stocks if args.stocks > 0 else 10 ** 9, 2e7, mode="pit")}
        else:
            _liq = []
            for code, d in enriched.items():
                # 已經下市的不算（官方快照才有下市日）：否則它最後 20 根一直留著，每天都以 0% 報酬佔一個名額
                if data.gone_on(code, date):
                    continue
                sl = d.loc[:date]
                if len(sl) < MIN_HISTORY:
                    continue
                dv = float((sl["Close"] * sl["Volume"]).tail(20).mean())
                if dv >= 2e7:
                    _liq.append((dv, code))
            _liq.sort(reverse=True)
            allowed = {c: None for _, c in (_liq[:args.stocks] if args.stocks > 0 else _liq)}

        day_sigs = []
        for code, d in enriched.items():
            if code not in allowed:
                continue
            try:
                pos_full = allowed[code]
                if pos_full is None:
                    sl = d.loc[:date]
                    if len(sl) < MIN_HISTORY:
                        continue
                    pos_full = d.index.get_indexer([date], method="ffill")[0]
                else:
                    sl = d.iloc[:pos_full + 1]
                base = float(sl["Close"].iloc[-1])
                if base <= 0:
                    continue
                # 未來報酬。舊做法（--forward legacy）：該股自己的第 h 列，未來不足 h 列就剔除
                fwd = data.forward_returns({"stock_id": code, "_pos": pos_full, "_close": base}, i, FWD,
                                           execution=args.execution,
                                           calendar="own" if args.forward == "legacy" else "market")
                if fwd is None:
                    continue
                s = build_signals(sl)
                s["fwd"] = fwd
                s["code"] = code
                v = val_map.get(code) or {}
                s["pe"], s["dy"], s["pb"] = v.get("pe"), v.get("dy"), v.get("pb")
                mg = mgn_map.get(code) or {}
                s["mgn_usage"] = mg.get("usage_pct")
                s["mgn_chg"] = mg.get("change_pct")

                # 停損模擬：持有期間任一日最低價跌破停損價 → 以停損價出場
                # （假設能在停損價成交；實際可能跳空跌破，故略為樂觀）
                # --forward market：持有窗跟著實際成交走（與 fwd 同一個進出場），報酬相對實際成交價：
                #   next_open  進場那天開盤之後 ~ 出場那天開盤之前；開盤就在停損價之下 → 當場出場（0%）
                #   next_close 進場收盤之後 ~ 出場那天收盤；收盤就在停損價之下 → 同上
                #   close      訊號日之後 ~ 第 h 天
                stop = s.get("stop")
                fwd_sl = {}
                if args.forward == "legacy":
                    entry, edate = base, None
                else:
                    entry, edate = data.exec_fill(code, date, args.execution)
                for h in FWD:
                    if not (stop and stop > 0 and entry):
                        fwd_sl[h] = fwd[h]
                        continue
                    if args.forward == "legacy":
                        lows = d["Low"].iloc[pos_full + 1: pos_full + h + 1]
                        hit = len(lows) and float(lows.min()) <= stop
                        fwd_sl[h] = (stop / base - 1) * 100 if hit else fwd[h]
                        continue
                    _xp, xdate = data.exec_fill(code, common[i + h], args.execution)
                    if edate is None or xdate is None:
                        fwd_sl[h] = fwd[h]
                        continue
                    if args.execution != "close" and entry <= stop:
                        fwd_sl[h] = 0.0
                        continue
                    if args.execution == "next_open":
                        win = (d.index >= edate) & (d.index < xdate)
                    elif args.execution == "next_close":
                        win = (d.index > edate) & (d.index <= xdate)
                    else:
                        win = (d.index > date) & (d.index <= common[i + h])
                    lows = d["Low"].loc[win]
                    hit = len(lows) and float(lows.min()) <= stop
                    fwd_sl[h] = (stop / entry - 1) * 100 if hit else fwd[h]
                s["fwd_sl"] = fwd_sl
                day_sigs.append(s)
            except Exception:
                continue

        # 族群動能：以當日各族群成員的 60 日報酬中位數排名（只用當日以前資料）
        if day_sigs:
            byind = {}
            for x in day_sigs:
                meta = industry.get(x["code"])
                if meta and meta["code"] not in ("", "80"):
                    byind.setdefault(meta["name"], []).append(x)
            sec_stats = []
            for nm, mem in byind.items():
                rs = [m["r60"] for m in mem if m["r60"] is not None]
                if len(mem) >= 4 and rs:
                    sec_stats.append((stat.median(rs), nm))
            sec_stats.sort(reverse=True)
            rank_of = {nm: i + 1 for i, (_, nm) in enumerate(sec_stats)}
            mom_of = {nm: mv for mv, nm in sec_stats}
            for x in day_sigs:
                meta = industry.get(x["code"])
                nm = meta["name"] if meta else None
                x["sec_rank"] = rank_of.get(nm)
                x["sec_mom"] = mom_of.get(nm)
                x["sec_gap"] = ((mom_of[nm] - x["r60"])
                                if (nm in mom_of and x["r60"] is not None) else None)

        if len(day_sigs) < 30:
            continue
        processed += 1
        for k in inputs_days:
            inputs_days[k] += day_inputs[k]
        for h in FWD:
            bench_all[h].append(stat.mean(x["fwd"][h] for x in day_sigs))

        for m in MODELS:
            if any(not day_inputs[n] for n in m["needs"]):
                continue        # 當天沒有這份資料：跳過這一期，不要讓濾網全部放行
            pool = [x for x in day_sigs if (m["filter"](x) if m["filter"] else True)]
            if not pool:
                continue
            top = sorted(pool, key=m["key"], reverse=True)[:args.topn]
            coverage[m["name"]] += 1
            for h in FWD:
                bench = stat.mean(x["fwd"][h] for x in day_sigs)
                # 每個換股日聚合成「一個觀測」：等權買進前N名的組合報酬。
                # 若逐檔記錄，60日窗在5日換股下會重疊12倍，樣本數被灌水、
                # 統計顯著性嚴重高估（偽重複 pseudo-replication）。
                port = stat.mean(t["fwd"][h] for t in top)
                win = sum(1 for t in top if t["fwd"][h] > 0) / len(top) * 100
                port_sl = stat.mean(t["fwd_sl"][h] for t in top)
                # 記下換股日序號，之後才能在「同一天」對齊不同模型（有過濾的模型
                # 可能跳過某些日期），做走查(walk-forward)驗證
                results[m["name"]][h].append(
                    (port, bench, win, port_sl, regime_at.get(date, "unknown"), n))

        if n % 5 == 0 or n == len(rebal):
            print(f"   進度 {n}/{len(rebal)}  ({date.date()}, 當日合格 {len(day_sigs)} 檔)")

    # ── 報表 ──────────────────────────────────────────────────────────────────
    # ── 輸入資料不足的模型不輸出 ─────────────────────────────────────────────
    requested = ["mgn"] + (["val"] if args.valuation else [])
    inputs_cov = {k: (round(inputs_days[k] / processed, 3) if processed else 0.0)
                  for k in requested}
    blocked = {}
    for k in requested:
        if inputs_cov[k] < INPUT_MIN_COVERAGE:
            names = [m["name"] for m in MODELS if k in m["needs"]]
            blocked[k] = {"coverage": inputs_cov[k], "models": names}
            for nm in names:
                results[nm] = {h: [] for h in FWD}
                coverage[nm] = 0
    _label = {"mgn": "資券", "val": "估值"}
    for k, v in blocked.items():
        print(f"\n⚠️ {_label[k]}資料只涵蓋 {v['coverage']:.0%} 的換股日（門檻 {INPUT_MIN_COVERAGE:.0%}），"
              f"以下模型不輸出：{'、'.join(v['models'])}")
    if "mgn" in blocked:
        print("   資券要補齊：用 python3 build_price_snapshot.py --with-margin 5 重建快照；"
              "或改用建快照時已預抓的網格（--years 2 --every 10 或 --years 3 --every 5）")
    if "val" in blocked:
        print("   估值：快照通常只有每月一份估值快照，逐日估值目前沒有補齊途徑 —— "
              "估值研究請看 strategy_comparison 的相對同業本益比")
    if _val_fetch_failures:
        from services.histdata import is_frozen
        if is_frozen():
            print(f"\n⚠️ 價格快照裡沒有 {len(_val_fetch_failures)}/{len(rebal)} 個換股日的估值資料"
                  "（不是限流，重跑也不會變）—— 估值類模型的結論不可採信。")
        else:
            print(f"\n⚠️ 估值資料被證交所限流失敗 {len(_val_fetch_failures)}/{len(rebal)} 個日期 —— "
                  f"估值類模型（低本益比/高殖利率/低P B/長線+估值）樣本不足，**其結論不可採信**。")

    print("\n" + "=" * 104)
    print("回測結果（超額報酬 = 策略平均 − 當日全體平均；正值才代表『選股排序有價值』）")
    print("=" * 104)
    hz_name = {5: "1週(5日)", 20: "1個月(20日)", 60: "3個月(60日)"}
    print(f"\n【基準】買進全部合格股票的等權平均報酬")
    for h in FWD:
        if bench_all[h]:
            print(f"   {hz_name[h]:<12} 平均 {stat.mean(bench_all[h]):+6.2f}%  "
                  f"（{len(bench_all[h])} 個換股日）")

    for h in FWD:
        print(f"\n{'─' * 104}")
        print(f"■ 持有 {hz_name[h]}")
        print(f"{'模型':<18}{'期數':>5}{'個股勝率':>9}{'組合報酬':>10}{'扣成本後':>10}"
              f"{'超額報酬':>10}{'贏基準率':>9}{'t值':>7}{'加停損':>9}  說明")
        rows = []
        for m in MODELS:
            data = results[m["name"]][h]
            models_out.setdefault(m["name"], {})
            if len(data) < 5:
                continue
            ports = [p for p, _, _, _, _, _ in data]
            exc = [p - b for p, b, _, _, _, _ in data]
            wins = [w for _, _, w, _, _, _ in data]
            sl_exc = [ps - b for _, b, _, ps, _, _ in data]
            # t 檢定：超額報酬是否顯著不等於 0。
            # ⚠️ 每 args.every 天換股卻持有 h 天 → 相鄰 h/every 期的持有區間
            #    重疊，觀測不是獨立樣本。一律用 Newey-West（唯一實作在
            #    services/backtest_stats），舊算法只留 t_raw 供對照。
            tval = t_newey_west(exc, h / args.every - 1)
            t_raw = t_stat(exc)
            # 顯著與否用校準門檻（依期數、持有天數、換股間隔模擬），不是 1.96
            sig_h = significance(tval, len(exc), h, args.every)
            rows.append({
                "name": m["name"], "n": len(ports),
                "win": stat.mean(wins),
                "mean": stat.mean(ports),
                "net": stat.mean(ports) - ROUND_TRIP_COST,
                "exc": stat.mean(exc),
                "beat": sum(1 for e in exc if e > 0) / len(exc) * 100,
                "t": tval, "t_raw": round(t_raw, 2), "sig": sig_h["significant"],
                "nonoverlap": nonoverlap(exc, h / args.every),
                "sl_exc": stat.mean(sl_exc), "desc": m["desc"],
            })
            # 同一份數字落地給 App 讀（鍵名沿用既有 json，不要改，
            # 否則 services/evidence.py 全部要跟著改）
            models_out[m["name"]][str(h)] = {
                "periods": len(ports),
                "stock_win_rate": round(stat.mean(wins), 1),
                "portfolio_return": round(stat.mean(ports), 2),
                "net_return": round(stat.mean(ports) - ROUND_TRIP_COST, 2),
                "excess_return": round(stat.mean(exc), 2),
                "beat_benchmark_rate": round(
                    sum(1 for e in exc if e > 0) / len(exc) * 100, 1),
                "t_stat": round(tval, 2),
                "t_raw": round(t_raw, 2),
                "nonoverlap": nonoverlap(exc, h / args.every),
                "t_crit": sig_h["t_crit"],
                "p_value": sig_h["p_value"],
                "significant": sig_h["significant"],
                # 校準門檻的前提檢查：持有期以外還有自我相關時，門檻可能偏低
                "persistence": excess_persistence(exc, h, args.every),
                "excess_with_stoploss": round(stat.mean(sl_exc), 2),
            }
        for r in sorted(rows, key=lambda x: -x["exc"]):
            sig = "*" if r["sig"] else " "
            print(f"{r['name']:<18}{r['n']:>5}{r['win']:>8.1f}%{r['mean']:>9.2f}%"
                  f"{r['net']:>9.2f}%{r['exc']:>9.2f}%{r['beat']:>8.1f}%"
                  f"{r['t']:>6.2f}{sig}{r['sl_exc']:>8.2f}%  {r['desc']}")

    # ── 分大盤環境檢驗：多頭有效的模型，空頭是否失效？ ────────────────────────
    regime_cells = []                   # 試驗紀錄簿：這次真的算出來的分盤勢平均（沒有 t）
    # 寫進實證檔的分盤勢表（App 的「目前大盤環境下」說明讀它）。⚠️ 第 8 步以前這裡**只印不存**，
    # 實證檔裡的 by_regime_1m 一直是從舊檔沿用的 179 期舊表（期數比它所在的 run 還多）。
    regime_out = {}
    if regime_at and len(set(regime_at.values())) > 1:
        print("\n" + "=" * 104)
        print("■ 分大盤環境：超額報酬（持有1個月）—— 檢驗結論是否只在多頭成立")
        print("=" * 104)
        order = ["多頭", "震盪", "空頭"]
        present = [r for r in order if any(
            rec[4] == r for m in MODELS for rec in results[m["name"]][20])]
        header = f"{'模型':<18}" + "".join(f"{r:>16}" for r in present) + "   說明"
        print(header)
        reg_rows = []
        for m in MODELS:
            data = results[m["name"]][20]
            if len(data) < 5:
                continue
            cells, overall = {}, []
            for r in present:
                sub = [(p - b) for p, b, _, _, rg, _ in data if rg == r]
                cells[r] = (stat.mean(sub), len(sub)) if len(sub) >= 3 else None
                overall.extend(sub)
                if cells[r]:
                    regime_cells.append(ledger.cell("regime", f"{m['name']}:{r}", 20, None, None,
                                                    args.every, cells[r][0]))
            reg_rows.append({"name": m["name"], "cells": cells,
                             "mean": stat.mean(overall) if overall else 0,
                             "desc": m["desc"]})
            regime_out[m["name"]] = {r: {"excess_return": round(c[0], 2), "periods": c[1]}
                                     for r, c in cells.items() if c}
        for row in sorted(reg_rows, key=lambda x: -x["mean"]):
            line = f"{row['name']:<18}"
            for r in present:
                c = row["cells"].get(r)
                line += f"{(f'{c[0]:+.2f}% (n={c[1]})' if c else '—'):>16}"
            print(line + f"   {row['desc']}")
        print("\n※ 若某模型在『空頭』欄轉為負值，代表其優勢僅存在於多頭，實務上需搭配大盤濾網。")

    # ── 走查驗證：依大盤環境切換策略，真的比單押一種好嗎？ ────────────────────
    # 關鍵：用「前半段」挑出各環境最佳模型，只在「後半段」驗證。
    # 若用全期資料挑模型再用全期驗證，等於看答案考試（overfitting），毫無意義。
    if regime_at and len(set(regime_at.values())) > 1:
        print("\n" + "=" * 104)
        print("■ 走查驗證(Walk-forward)：大盤濾網 vs 單一策略　【持有1個月】")
        print("=" * 104)
        H = 20
        all_idx = sorted({rec[5] for m in MODELS for rec in results[m["name"]][H]})
        if len(all_idx) >= 40:
            split = all_idx[len(all_idx) // 2]
            # 各模型：{期序 → (超額, 環境)}
            by_model = {
                m["name"]: {rec[5]: (rec[0] - rec[1], rec[4])
                            for rec in results[m["name"]][H]}
                for m in MODELS
            }

            def mean_exc(name, idxs, regime=None):
                d = by_model[name]
                v = [e for i, (e, rg) in d.items()
                     if i in idxs and (regime is None or rg == regime)]
                return (stat.mean(v), len(v)) if v else (None, 0)

            train = {i for i in all_idx if i < split}
            test = {i for i in all_idx if i >= split}

            # 前半段：挑各環境最佳模型 + 全期最佳單一模型
            picks, lines = {}, []
            for rg in ["多頭", "震盪", "空頭"]:
                cands = [(mean_exc(m["name"], train, rg)[0], m["name"]) for m in MODELS]
                cands = [(v, n) for v, n in cands if v is not None]
                if cands:
                    best = max(cands)
                    picks[rg] = best[1]
                    lines.append(f"{rg}→{best[1]}({best[0]:+.2f}%)")
            single_c = [(mean_exc(m["name"], train)[0], m["name"]) for m in MODELS]
            single_c = [(v, n) for v, n in single_c if v is not None]
            best_single = max(single_c)[1] if single_c else None

            print(f"訓練段（前 {len(train)} 期）挑選結果：")
            print(f"   分環境最佳：{'、'.join(lines)}")
            print(f"   全期最佳單一策略：{best_single}")

            # 後半段：實際驗證（完全未參與挑選）
            sw_vals = []
            for i in sorted(test):
                rg = next((rgv for (_, rgv) in
                           [by_model[m["name"]].get(i, (None, None)) for m in MODELS]
                           if rgv), None)
                pick = picks.get(rg)
                if pick and i in by_model[pick]:
                    sw_vals.append(by_model[pick][i][0])

            print(f"\n測試段（後 {len(test)} 期，完全未參與挑選）：")
            print(f"{'策略':<28}{'期數':>6}{'平均超額報酬':>14}{'勝率':>9}")
            rows_wf = []
            if sw_vals:
                rows_wf.append(("大盤濾網切換策略", len(sw_vals), stat.mean(sw_vals),
                                sum(1 for v in sw_vals if v > 0) / len(sw_vals) * 100))
            for nm in [best_single, "長線+量能確認", "長線", "潛力潛伏", "攻守兼備"]:
                if not nm:
                    continue
                v, n = mean_exc(nm, test)
                if v is not None:
                    vals = [e for i, (e, _) in by_model[nm].items() if i in test]
                    rows_wf.append((f"單押 {nm}", n, v,
                                    sum(1 for x in vals if x > 0) / len(vals) * 100))
            seen_wf = set()
            for nm, n, v, wr in rows_wf:
                if nm in seen_wf:
                    continue
                seen_wf.add(nm)
                print(f"{nm:<28}{n:>6}{v:>13.2f}%{wr:>8.1f}%")
            print("\n※ 若『大盤濾網切換』沒有明顯勝過單押最佳策略，代表切換的複雜度不值得，"
                  "\n   或環境判斷本身有延遲（等你看出是空頭，跌勢往往已走完一段）。")
        else:
            print("   換股日不足，略過走查驗證。")

    print("\n" + "=" * 104)
    print("讀表說明：")
    print("  · 每個換股日聚合為 1 個觀測（等權買進前N名的組合報酬），避免重疊窗造成樣本灌水")
    print(f"  · 扣成本後 = 組合報酬 − {ROUND_TRIP_COST}%（手續費0.1425%×2 + 證交稅0.3%）")
    print("  · 超額報酬 = 組合報酬 − 當日全體合格股等權報酬；**這才是選股能力的證據**")
    print("  · * 代表 t 超過校準門檻（依期數、持有天數、換股間隔模擬；"
          "重疊視窗下用 1.96 會有一成以上的誤判），沒有 * 就與『運氣』無法區分")
    print("\n重要限制：")
    print("  · 僅檢驗價量核心；基本面與新聞無歷史快照，其貢獻未被驗證")
    print("  · 存活者偏誤：用『現在還在市』的股票回測，已下市/崩壞的公司不在樣本內，結果偏樂觀")
    print("  · 重疊視窗造成的 t 值高估**已修正**（Newey-West，lag = 持有天數/換股間隔 − 1）；"
          "\n    未修正的舊數字存成 t_raw 供對照")
    # ── 落地成 backtest_results.json ─────────────────────────────────────────
    #
    # ⚠️ 這支腳本**原本只印不存**：`backtest_results.json` 是 2026-09-04 手動
    #    產出之後就沒有任何程式能重現的檔案，而 App 一直在讀它
    #    （`evidence.get_stats_for_model` / `all_model_rows` / `regime_stats_for_model`
    #    / `benchmark_return` / `run_periods`）。於是畫面上的數字既不能重跑驗證、
    #    也不會跟著模型修正而更新——2026-09-24 修掉兩個統計偏誤時才發現。
    #
    # 只覆蓋本次實際跑出來的那個 run key，其餘 run 原封不動保留。
    run_key = args.run_key or ("main_3y" if args.years >= 2.5 else "robustness_1y")
    try:
        with open(_OUT, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        payload = {"meta": {}, "runs": {}}
    payload.setdefault("runs", {})[run_key] = {
        "label": f"{args.years} 年 / 每 {args.every} 交易日換股 / 前 {args.topn} 名",
        "every": args.every,
        "engine": engine_note(args),
        "start": args.start,
        # 資料版本記在**這個 run** 上，不放整份檔案的 meta：其他 run 沒有重算，
        # 放 meta 會替它們的舊數字背書。
        "data_snapshot": snap.describe(),
        "frozen_inputs_missing": frozen_inputs_note(),
        "inputs_coverage": inputs_cov,
        "insufficient_inputs": blocked,
        "universe": (f"全部上市（價格快照 {snap.id} 中 {len(codes)} 檔）；"
                     f"每期取近20日均額 ≥2000萬且流動性前 {args.stocks} 名"),
        "caveats": {"survivorship": survivorship_note(
            snap, f"股票池取自價格快照建立日（{snap.built_date.date()}）"
                  "仍在上市的公司，期間內已下市者不在樣本中，數字偏樂觀", loaded=enriched)},
        "periods": len(rebal),
        "benchmark_return": {str(h): round(stat.mean(bench_all[h]), 2)
                             for h in FWD if bench_all[h]},
        "models": models_out,
        # 這一次算出來的分盤勢平均（持有 1 個月的超額，各盤勢至少 3 期才記）；只是分組平均，沒有檢定
        "by_regime_1m": regime_out,
        "by_regime_rule": ("加權指數收盤與 60 日均線：收盤在均線上、均線比 5 日前高＝多頭；"
                           "收盤在均線下、均線比 5 日前低＝空頭；其餘＝震盪（換股日當天判讀）"),
    }
    payload["meta"] = {
        "generated": datetime.date.today().isoformat(),
        "script": "backtest_research.py",
        # 共用 meta 只放與 run 無關的說法；本次的資料版本與股票池寫在 runs[run_key]
        "universe": f"全部上市；每期取近20日均額 ≥2000萬且流動性前 {args.stocks} 名",
        "method": (f"每 {args.every} 交易日換股，等權買進各模型前 {args.topn} 名；"
                   "每個換股日聚合為 1 個觀測；t 值為 Newey-West"
                   "（lag = 持有天數/換股間隔 − 1，修正重疊視窗）；"
                   f"扣除來回交易成本 {ROUND_TRIP_COST}%"),
        "signals_tested": "僅價量核心（技術/四週期/量價/低基期/ATR風報比/大盤環境）",
        "signals_excluded": "基本面、新聞情緒、分析師目標價（無歷史快照，納入會造成前視偏誤）",
        "caveats": {
            "t_stat": "t 值為 Newey-West，已修正重疊視窗高估；t_raw 為未修正的舊算法",
            "survivorship": "股票池取自資料建立當日仍在上市的公司，期間內已下市者不在樣本中，數字偏樂觀",
        },
    }
    _miss = frozen_inputs_note()
    if _miss:
        print("⚠️ 價格快照裡凍結的估值／資券快照缺日期（相關模型用到的資料較少）："
              + "、".join(f"{k} {v['n']} 天" for k, v in _miss.items()))
    with open(_OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"\n已存出 {_OUT}（run key: {run_key}）")
    ledger.record_quietly("backtest_research.py",
                          # 分盤勢平均已經在 regime_cells 裡（這一次算的）；by_regime_1m 是同一批數字，
                          # 不要再從 run 裡取一次，否則同一格會記兩次
                          ledger.cells_backtest_run(payload["runs"][run_key], every=args.every,
                                                    regime=False) + regime_cells,
                          config={**ledger.config_of(args), "run_key": run_key}, argv=sys.argv[1:],
                          snapshot=snap.describe(), outputs=[_OUT])



if __name__ == "__main__":
    main()
