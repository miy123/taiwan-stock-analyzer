"""
共用分析核心 —— 個股分析與智能選股使用「同一套」計分邏輯。

過去兩邊各自實作，導致同一檔股票在兩頁分數不同（實測台積電：智能選股綜合 69／技術 47，
個股分析綜合 74／技術 63）。原因有三：
  1. 取樣長度不同（選股 6mo vs 個股 1y）— 6mo 只有 127 根K線，MA120 僅 8 個有效值，
     長期趨勢指標形同失效；且「52週位置」實際只算了 6 個月。
  2. 融資趨勢視窗不同（10日 vs 20日）→ 趨勢標籤與扣分不同。
  3. 個股分析會套用盤中即時價，選股不會。

因此這裡統一：一律以 SCORING_PERIOD 的歷史計算指標（確保 MA120／Vol_MA60／52週區間
都有效），統一融資視窗，統一盤中價處理。顯示用的期間只影響「圖表切片」，不影響評分。
"""

from services.stock_data import get_stock_data, get_intraday_price
from services.technical import (
    calculate_indicators, calculate_technical_score, calculate_horizon_scores,
    analyze_volume_price, calculate_risk_plan, dist_from_ma120, overheat_flag,
    trailing_vol,
)
from services.fundamental import analyze_fundamentals, calculate_fundamental_score
from services.news import get_all_news, calculate_news_sentiment_score, get_catalysts
from services.stock_data import get_news
from services.target_price import calculate_target_price
from services.recommendation import (
    generate_recommendation, generate_timeframe_recommendations, build_rationale,
    _action_for,
)
from services.margin import get_margin_data, get_margin_trend, calculate_margin_signal
from services.market import get_market_regime
from services.potential import calculate_potential_score
from services.scoring import score_single, explain as trend_explain

# Indicators need long history to be valid (MA120, Vol_MA60, 52-week range).
# Both pages fetch this same period so they also share one cache entry.
SCORING_PERIOD = "2y"
BACKTEST_PERIOD = "5y"

# Unified margin-trend window (was 10 in the screener, 20 in the detail page)
MARGIN_TREND_DAYS = 20

# Trading rows per display period (chart slicing only — never affects scoring)
PERIOD_ROWS = {"3mo": 63, "6mo": 126, "1y": 252, "2y": 504, "3y": 756}


def prepare_frame(stock_id: str, as_of_date=None, use_intraday: bool = True,
                  raw=None):
    """
    Fetch and prepare the scoring frame.

    Returns (df, df_full, intraday, has_intraday):
      df       — indicator-enriched frame, truncated to as_of_date in backtest mode
      df_full  — the same frame WITHOUT truncation (for backtest verification)
      intraday — the intraday quote dict (or {})
      has_intraday — whether today's bar was patched with a live quote

    raw: 呼叫端已經持有的日線（欄位需含 OHLCV）。全市場掃描已經批次下載過
         每一檔的 2 年日線，深度分析階段若不傳進來就會**逐檔再抓一次**
         （約 40 檔 × 1 秒），而且兩條路徑走的是不同的 yfinance 端點
         （`yf.download` vs `Ticker.history`），K 線可能有細微差異。
         回測模式需要 5 年，所以只在非回測時採用。
    """
    is_backtest = as_of_date is not None
    if raw is not None and not is_backtest and not raw.empty:
        raw = raw.copy()     # 呼叫端的快取字典沒有 st.cache_data 的複製保護
    else:
        raw = get_stock_data(stock_id,
                             BACKTEST_PERIOD if is_backtest else SCORING_PERIOD)
    if raw is None or raw.empty:
        return None, None, {}, False

    intraday, has_intraday = {}, False
    if use_intraday and not is_backtest:
        intraday = get_intraday_price(stock_id) or {}
        if intraday and raw.index[-1].date() == intraday["timestamp"].date():
            has_intraday = True
            li = raw.index[-1]
            raw.loc[li, "Close"] = intraday["price"]
            raw.loc[li, "High"] = max(raw.loc[li, "High"], intraday["high"])
            raw.loc[li, "Low"] = min(raw.loc[li, "Low"], intraday["low"])

    # Indicators are causal (rolling/ewm look only backwards), so computing on the
    # full series then truncating equals computing on the truncated series.
    df_full = calculate_indicators(raw)
    df = df_full
    if is_backtest:
        df = df_full[df_full.index.date <= as_of_date]
    return df, df_full, intraday, has_intraday


def compute_scores(df, info, financials, stock_id, company_name, as_of_date=None,
                   skip_news=False):
    """
    The single source of truth for every score both pages display.
    `df` must already be indicator-enriched (see prepare_frame).

    skip_news: 跳過新聞抓取（每檔約 6 秒，是掃描最慢的一環）。新聞面佔綜合評分 15%，
               但因為沒有歷史新聞快照，它的貢獻**從未被回測驗證**——既不能說有效，
               也不能說無效。關掉可讓掃描快 2–3 倍，代價是消息面以中性 50 計。
    """
    as_of_str = as_of_date.strftime("%Y%m%d") if as_of_date else ""

    tech_score, tech_reasons = calculate_technical_score(df)
    fundamentals = analyze_fundamentals(info, financials, stock_id)
    fund_score, fund_reasons = calculate_fundamental_score(info, fundamentals)

    if skip_news:
        all_news, catalysts = [], {"positive": [], "negative": []}
        news_score, news_reasons = 50, ["（已略過新聞分析以加速掃描，消息面以中性 50 計）"]
    else:
        all_news = get_all_news(stock_id, company_name, get_news(stock_id))
        news_score, news_reasons = calculate_news_sentiment_score(all_news)
        catalysts = get_catalysts(all_news)

    tp = calculate_target_price(df, info, fundamentals)
    target_upside = tp.get("upside_pct")

    # Margin: level + balance trend over a unified window, compared against the
    # price move over the SAME window (套牢 / 追高 / 惜售).
    margin_trend = get_margin_trend(stock_id, days=MARGIN_TREND_DAYS, as_of=as_of_str)
    price_chg_trend = None
    if margin_trend and len(df) > len(margin_trend):
        base = df["Close"].iloc[-(len(margin_trend) + 1)]
        if base:
            price_chg_trend = (df["Close"].iloc[-1] / base - 1) * 100
    margin_signal = calculate_margin_signal(
        get_margin_data(stock_id, as_of=as_of_str),
        price_chg_pct=price_chg_trend, trend=margin_trend,
    )

    volume_signal = analyze_volume_price(df)
    market_regime = get_market_regime(
        as_of=as_of_date.strftime("%Y-%m-%d") if as_of_date else ""
    )

    # 「利多已反映」示警與「距季線幅度」平手鍵：邏輯都在 services/technical.py，
    # 全市場掃描（universe.py）呼叫的是同兩個函式，確保三頁判斷一致。
    _pe = fundamentals.get("pe_ratio")
    try:
        _r60 = (float(df["Close"].iloc[-1]) / float(df["Close"].iloc[-61]) - 1) * 100 \
            if len(df) > 61 else None
    except Exception:
        _r60 = None
    overheat = overheat_flag(pe=_pe, r60=_r60, news_score=news_score)
    priced_in = overheat.get("detail")

    rec = generate_recommendation(
        tech_score, fund_score, news_score,
        tech_reasons, fund_reasons, news_reasons,
        target_upside_pct=target_upside,
        margin_signal=margin_signal,
        volume_signal=volume_signal,
        market_regime=market_regime,
        priced_in=priced_in,
    )
    rationale = build_rationale(rec, volume_signal=volume_signal, margin_signal=margin_signal)
    risk_plan = calculate_risk_plan(df, target_price=tp.get("recommended_target"))

    horizon_tech = calculate_horizon_scores(df)
    _trend = score_single(df)

    # 短中期卡片：一律用純技術分，建議動作由同一個分數推導。
    # **不含「長線」**——長期已由 services/scoring 的連續趨勢結構分負責。
    # 舊的離散長線分只有 40 種值、49% 並列滿分，鑑別力遠差於趨勢分；
    # 同時顯示兩個都叫「長期」的數字（台積電：離散 94 vs 趨勢 56.7）
    # 只會讓使用者不知道該信哪個——這個坑本專案踩過三次。
    horizon_cards = []
    for cfg_key, cfg_name, cfg_span, cfg_desc in [
        ("ultra_short", "極短線分", "指標：1–3 天", "當日動能與量價、KD/RSI 極值、MA5"),
        ("short", "短線分", "指標：約 1 週", "MA5/MA10、MACD 交叉、量能"),
        ("medium", "中線分", "指標：約 1 個月", "MA20/MA60 排列與斜率、近月報酬"),
    ]:
        sc = horizon_tech[cfg_key]["score"]
        act = _action_for(sc)
        horizon_cards.append({
            "key": cfg_key, "name": cfg_name, "span": cfg_span, "desc": cfg_desc,
            "score": sc, "drivers": horizon_tech[cfg_key]["drivers"][:3],
            "action": act["action"], "icon": act["icon"], "color": act["color"],
        })

    timeframe_recs = generate_timeframe_recommendations(
        horizon_tech, fund_score, news_score,
        target_upside_pct=target_upside,
        margin_signal=margin_signal,
        volume_signal=volume_signal,
    )

    potential = calculate_potential_score(
        df, info, fundamentals, news_score, catalysts, target_upside
    )

    return {
        # ⚠️ 兩種長線分，用途不同，別搞混：
        #   horizon_tech = calculate_horizon_scores() 的**純技術**分數
        #     → 回測與分數門檻分析（backtest_research、score_threshold_analysis）用的就是這個。
        #       排序與實證對照**必須**用這個。（舊註解的「+3.07%、70 分門檻、勝率 58.7%」是
        #       修正前的數字，70 分門檻已被否定，見 CLAUDE.md。）
        #   timeframe_recs = 再混入基本面45%/目標價30%/新聞5% 的**混合**分數
        #     → 僅適合當「綜合建議」呈現。它混入的三項都沒有歷史快照、
        #       從未被驗證，拿它套用實證門檻是張冠李戴（台積電：純技術94 vs 混合81）。
        "fundamentals": fundamentals,
        "tech_score": tech_score, "fund_score": fund_score, "news_score": news_score,
        "all_news": all_news, "catalysts": catalysts,
        "tp": tp, "target_upside": target_upside,
        "margin_signal": margin_signal, "margin_trend": margin_trend,
        "volume_signal": volume_signal, "market_regime": market_regime,
        "rec": rec, "rationale": rationale, "risk_plan": risk_plan,
        "horizon_tech": horizon_tech,
        "horizon_cards": horizon_cards,     # 顯示用（純技術，與實證一致）
        "timeframe_recs": timeframe_recs,   # 保留給回測相容，不再用於顯示
        "potential": potential,
        # 排序平手鍵。以前只有 universe.py 算，compute_scores 沒回傳，
        # 於是個股／持股頁的 above_ma120 永遠是 None、排序照樣亂跳。
        "above_ma120": dist_from_ma120(df),
        "r60": _r60,
        # 60 日日報酬標準差：選股頁「依波動調整」的比例用（與 universe 同一個實作）
        "vol60": trailing_vol(df["Close"]),
        "overheat": overheat,               # 三頁共用的「利多已反映」示警
        # 連續趨勢結構分：全站排序主訊號。單檔頁面對照「上次全市場掃描的分布」
        # 打分，這樣同一檔在個股頁／持股頁／選股頁只會有一個數字。
        "trend": _trend,
        "trend_why": trend_explain(_trend.get("percentiles") or {}),
    }
