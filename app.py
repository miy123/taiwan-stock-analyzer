import streamlit as st
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import datetime
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ⚠️ app.py 只負責畫面：計分一律走 services/analysis.py 的 compute_scores()。
# 這裡刻意**不**匯入 calculate_technical_score / generate_recommendation 之類的
# 計分函式——先前匯了一大串卻一個都沒用到，看起來像是 app.py 還自己算一套分數。
from services.stock_data import (
    get_ticker_info, get_financials, get_news, POPULAR_STOCKS, _is_otc,
)
from services.technical import get_technical_signals, inv_vol_weights
from services.fundamental import analyze_fundamentals
from services.news import get_all_news, calculate_news_sentiment_score, get_catalysts
from services.recommendation import _action_for as _action_for_score
from services.stock_lookup import resolve_query, display_name, resolve_company_name
from services.universe import scan_universe, view_filter as universe_view_filter
from services.evidence import (
    meta as ev_meta,
    run_periods as ev_run_periods,
    trend_bucket_stats as ev_trend_bucket, trend_bucket_rows as ev_trend_rows,
    strategy_stats as ev_strategy_stats,
    strategy_ranking as ev_strategy_ranking,
    strategy_walk_forward as ev_strategy_wf,
    verdict as ev_verdict, all_model_rows as ev_rows,
    benchmark_return as ev_bench,
    get_stats_for_model as ev_stats_model, regime_stats_for_model as ev_regime_model,
    run_desc as ev_run_desc, run_method as ev_run_method, run_caveats as ev_run_caveats,
    run_command as ev_run_command,
    horizon_efficacy as ev_horizon_efficacy,
)
from services.sector import analyse_sectors, get_industry_map
from services.trend_history import (
    record as th_record, previous as th_previous, delta_for as th_delta,
)
from services.strategies import STRATEGIES, LABELS as STRAT_LABELS, \
    get as get_strategy, select as strat_select, explain as strat_explain, \
    bar_note as strat_bar_note
from services.ui import (
    overheat_badge, trend_cell, score_legend, bucket_table,
    health_cell, potential_cell, divergence_note, health_grade, health_explainer,
    strategy_caption, strategy_table, cross_evidence, pe_addon_note, bucket_verdict, vs_0050_text,
    backtest_method_note, nonoverlap_note, dist_basis_note, exit_plan, sizing_note,
    hold_longer_note as _hold_longer_note, cmp_periods as _cmp_periods,
    limits_note as _limits_note,
    trend_delta_badge,
    pe_badge, pe_inline, horizon_cells, evidence_badge, rr_cell,
    threshold_note, buy_bar as trend_buy_bar,
)
from services.portfolio import (
    load_holdings, upsert_holding, remove_holding, update_holding_name,
    get_holding, compute_position, portfolio_totals,
)
from services.technical import RISK_PER_TRADE_PCT as _RISK_PER_TRADE
# 潛力分的構面權重只有一個定義（services/potential.WEIGHTS）——
# 畫面上的權重說明由它生成，不要再寫死一組數字。
from services.potential import WEIGHTS as _POT_W
from services.market import get_market_regime, get_index_forward_return
from services.analysis import prepare_frame, compute_scores, PERIOD_ROWS

# 買進線的唯一定義在 services/scoring.BUY_BAR，這裡只是取用。
# 別在任何地方另外寫死數字——說明文字與實際門檻不一致的錯誤已經發生過。
from services.scoring import BUY_BAR as TREND_BUY_BAR
# 綜合評分的買進／觀望線也只有一個定義（services/recommendation.py），
# 先前 app.py 三處各自寫死 58／48，改了模型就對不上。
from services.recommendation import buy_threshold as total_buy_threshold
from services.ui import HEALTH_BANDS as _HEALTH_BANDS
from services.strategies import PE_BANDS as _PE_BANDS
from services.target_price import calculate_target_price
from services.analyst_targets import get_analyst_targets
from services.catalyst_impact import get_catalyst_impact
from services.sector import peer_pe as _peer_pe
from services.fin_history import trend as _fin_trend, stats as _fin_stats
from services.article_fetch import fetch_article_excerpt
from services.limit_up import get_limit_up_stocks, merge_today as merge_today_limit_up
from services.forward_log import record_quietly as forward_record_quietly, data_date_of as forward_data_date
from services.watchlist import (
    load_watchlist, is_in_watchlist, add_to_watchlist,
    remove_from_watchlist, update_watchlist_name,
)

st.set_page_config(
    page_title="台灣股票分析系統",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
  .block-container { padding-top: 1rem; }
  .news-card { border-left: 4px solid #444; padding: 10px 14px; margin: 8px 0;
               border-radius: 4px; background: #1e2130; }
  .news-pos { border-left-color: #4caf50 !important; }
  .news-neg { border-left-color: #f44336 !important; }
  .news-neu { border-left-color: #78909c !important; }
  .stock-row { background: #1e2130; border-radius: 10px; padding: 12px 16px;
               margin: 6px 0; border: 1px solid #2d3548; }
  .rank-badge { font-size: 22px; font-weight: 900; width: 36px; text-align: center; }
</style>
""", unsafe_allow_html=True)


# ─── Sidebar ──────────────────────────────────────────────────────────────────

def render_sidebar():
    with st.sidebar:
        st.markdown("## 📈 台灣股票分析")

        page = st.radio(
            "功能選單",
            ["📊 個股分析", "🎯 智能選股", "🔎 交叉篩選", "💼 我的持股"],
            key="main_page",
            horizontal=False,
        )

        st.markdown("---")

        if page == "📊 個股分析":
            watchlist = load_watchlist()
            if watchlist:
                st.markdown("#### ⭐ 自選股")
                for item in watchlist:
                    wcol1, wcol2 = st.columns([4, 1])
                    with wcol1:
                        if st.button(f"{item['stock_id']} {item['name']}",
                                     key=f"wl_go_{item['stock_id']}", use_container_width=True):
                            st.session_state["stock_id"] = item["stock_id"]
                    with wcol2:
                        if st.button("✕", key=f"wl_del_{item['stock_id']}", use_container_width=True):
                            remove_from_watchlist(item["stock_id"])
                            st.rerun()
                st.markdown("---")

            st.markdown("#### 快速選股")
            quick_picks = [
                ("2330", "台積電"), ("2317", "鴻海"), ("2454", "聯發科"),
                ("2412", "中華電"), ("2882", "國泰金"), ("2303", "聯電"),
                ("2308", "台達電"), ("2603", "長榮"), ("8039", "台虹"),
            ]
            cols = st.columns(2)
            for i, (code, name) in enumerate(quick_picks):
                with cols[i % 2]:
                    if st.button(f"{code}\n{name}", key=f"btn_{code}", use_container_width=True):
                        st.session_state["stock_id"] = code

            st.markdown("---")
            raw_query = st.text_input(
                "輸入股票代碼或中文名稱",
                value=st.session_state.get("stock_id", "2330"),
                placeholder="例如: 2330 或 台積電",
            )
            stock_id = st.session_state.get("stock_id", "2330")
            if raw_query and raw_query.strip() != stock_id:
                res = resolve_query(raw_query)
                if res["matched"]:
                    stock_id = res["stock_id"]
                    if not res["is_code"]:
                        st.caption(f"🔎 已對應「{raw_query.strip()}」→ {stock_id} {res['name']}")
                else:
                    st.warning(f"查無「{raw_query.strip()}」，請確認代碼或名稱是否正確")
            elif raw_query:
                stock_id = raw_query.strip()
            st.session_state["stock_id"] = stock_id

            if stock_id:
                current_name = display_name(stock_id)
                if is_in_watchlist(stock_id):
                    if st.button("★ 移除自選股", key="wl_toggle", use_container_width=True):
                        remove_from_watchlist(stock_id)
                        st.rerun()
                else:
                    if st.button("☆ 加入自選股", key="wl_toggle", use_container_width=True):
                        add_to_watchlist(stock_id, current_name)
                        st.rerun()
        else:
            stock_id = st.session_state.get("stock_id", "2330")

        # 「分析期間」只切個股分析頁的**圖表範圍**（評分一律用 SCORING_PERIOD），
        # 在選股／交叉／持股三頁完全沒有作用。整併週期選單時已經學到一次：
        # 掛著一個按了沒反應的控制項，比沒有它更糟。
        period_map = {
            "3 個月": "3mo", "6 個月": "6mo",
            "1 年": "1y", "2 年": "2y", "3 年": "3y",
        }
        if page == "📊 個股分析":
            period_label = st.selectbox(
                "分析期間", list(period_map.keys()), index=2,
                help="只影響下方 K 線圖顯示的範圍；評分一律以 2 年歷史計算。",
            )
            period = period_map[period_label]
        else:
            period = "1y"

        # ── Backtest: analysis as-of a past date ──────────────────────────────
        today = datetime.date.today()
        as_of_date = today
        if page == "📊 個股分析":
            st.markdown("---")
            st.markdown("#### 📅 分析基準日（可回測）")
            as_of_date = st.date_input(
                "選擇過去日期，即可看「當天」的買賣建議並事後驗證",
                min_value=today - datetime.timedelta(days=1095),
                max_value=today,
                key="as_of_date",
            )
            if as_of_date < today:
                st.info(f"🕐 回測模式：分析還原至 **{as_of_date}**（含）以前的資料")

        st.markdown("---")
        st.markdown("""
**資料來源**
- 股價: Yahoo Finance
- 新聞: Yahoo Finance + Google News

⚠️ **免責聲明**
本系統僅供參考，不構成投資建議。
        """)

    return stock_id, period, page, as_of_date


# ─── Technical Tab ────────────────────────────────────────────────────────────

def render_technical_tab(df: pd.DataFrame, stock_id: str, company_name: str):
    st.subheader(f"技術分析 — {company_name} ({stock_id})")

    col_left, col_right = st.columns([4, 1])
    with col_right:
        show_ma = st.multiselect(
            "均線", ["MA5", "MA10", "MA20", "MA60", "MA120"],
            default=["MA20", "MA60"], key="ta_ma",
        )
        show_bb = st.checkbox("布林通道", value=True, key="ta_bb")
        show_vol = st.checkbox("成交量", value=True, key="ta_vol")

    rows = 1 + int(show_vol) + 1 + 1
    row_heights = [0.55]
    if show_vol:
        row_heights.append(0.12)
    row_heights += [0.17, 0.16]
    subplot_titles = [f"{company_name} K線圖"]
    if show_vol:
        subplot_titles.append("成交量")
    subplot_titles += ["MACD", "RSI (14)"]

    fig = make_subplots(
        rows=rows, cols=1, shared_xaxes=True,
        vertical_spacing=0.025,
        subplot_titles=subplot_titles,
        row_heights=row_heights,
    )

    fig.add_trace(go.Candlestick(
        x=df.index, open=df["Open"], high=df["High"],
        low=df["Low"], close=df["Close"], name="K線",
        increasing_line_color="#f03e3e", decreasing_line_color="#2f9e44",
        increasing_fillcolor="#f03e3e", decreasing_fillcolor="#2f9e44",
    ), row=1, col=1)

    ma_colors = {
        "MA5": "#ffd43b", "MA10": "#ff922b",
        "MA20": "#74c0fc", "MA60": "#e599f7", "MA120": "#a9e34b",
    }
    for ma in show_ma:
        if ma in df.columns:
            fig.add_trace(go.Scatter(
                x=df.index, y=df[ma], name=ma,
                line=dict(color=ma_colors[ma], width=1.4),
            ), row=1, col=1)

    if show_bb and "BB_upper" in df.columns:
        fig.add_trace(go.Scatter(
            x=df.index, y=df["BB_upper"], name="BB上軌",
            line=dict(color="rgba(150,150,150,0.7)", width=1, dash="dot"),
            showlegend=False,
        ), row=1, col=1)
        fig.add_trace(go.Scatter(
            x=df.index, y=df["BB_lower"], name="BB下軌",
            line=dict(color="rgba(150,150,150,0.7)", width=1, dash="dot"),
            fill="tonexty", fillcolor="rgba(100,100,100,0.08)",
            showlegend=False,
        ), row=1, col=1)

    vol_row = 2 if show_vol else None
    if show_vol:
        vol_colors = ["#f03e3e" if c >= o else "#2f9e44"
                      for c, o in zip(df["Close"], df["Open"])]
        fig.add_trace(go.Bar(
            x=df.index, y=df["Volume"], name="成交量",
            marker_color=vol_colors, opacity=0.7,
        ), row=vol_row, col=1)
        if "Vol_MA5" in df.columns:
            fig.add_trace(go.Scatter(
                x=df.index, y=df["Vol_MA5"], name="量MA5",
                line=dict(color="#ffd43b", width=1),
            ), row=vol_row, col=1)
        if "Vol_MA20" in df.columns:
            fig.add_trace(go.Scatter(
                x=df.index, y=df["Vol_MA20"], name="量MA20",
                line=dict(color="#e599f7", width=1),
            ), row=vol_row, col=1)
        if "Vol_MA60" in df.columns:
            fig.add_trace(go.Scatter(
                x=df.index, y=df["Vol_MA60"], name="量MA60",
                line=dict(color="#74c0fc", width=1),
            ), row=vol_row, col=1)

    macd_row = (vol_row or 1) + 1
    rsi_row = macd_row + 1

    if "MACD" in df.columns:
        hist_colors = ["#f03e3e" if v >= 0 else "#2f9e44" for v in df["MACD_hist"]]
        fig.add_trace(go.Bar(
            x=df.index, y=df["MACD_hist"], name="MACD柱",
            marker_color=hist_colors, opacity=0.6,
        ), row=macd_row, col=1)
        fig.add_trace(go.Scatter(
            x=df.index, y=df["MACD"], name="MACD",
            line=dict(color="#74c0fc", width=1.3),
        ), row=macd_row, col=1)
        fig.add_trace(go.Scatter(
            x=df.index, y=df["MACD_signal"], name="Signal",
            line=dict(color="#ff922b", width=1.3),
        ), row=macd_row, col=1)

    if "RSI" in df.columns:
        fig.add_trace(go.Scatter(
            x=df.index, y=df["RSI"], name="RSI",
            line=dict(color="#e599f7", width=1.5),
        ), row=rsi_row, col=1)
        fig.add_hline(y=70, line_dash="dash", line_color="rgba(240,62,62,0.5)", row=rsi_row, col=1)
        fig.add_hline(y=30, line_dash="dash", line_color="rgba(47,158,68,0.5)", row=rsi_row, col=1)
        fig.add_hrect(y0=70, y1=100, fillcolor="rgba(240,62,62,0.05)", row=rsi_row, col=1, line_width=0)
        fig.add_hrect(y0=0, y1=30, fillcolor="rgba(47,158,68,0.05)", row=rsi_row, col=1, line_width=0)

    fig.update_layout(
        height=750, showlegend=True,
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
        xaxis_rangeslider_visible=False,
        plot_bgcolor="#0e1117", paper_bgcolor="#0e1117",
        font=dict(color="#fafafa"),
        margin=dict(l=10, r=10, t=40, b=10),
    )
    for i in range(1, rows + 1):
        fig.update_xaxes(showgrid=True, gridcolor="rgba(255,255,255,0.06)", row=i, col=1)
        fig.update_yaxes(showgrid=True, gridcolor="rgba(255,255,255,0.06)", row=i, col=1)

    with col_left:
        st.plotly_chart(fig, use_container_width=True)

    st.subheader("技術訊號一覽")
    signals = get_technical_signals(df)
    if signals:
        sig_cols = st.columns(len(signals))
        sig_style = {
            "bullish": ("#2f9e44", "#0a3d1c", "🟢"),
            "bearish": ("#f03e3e", "#3d0a0a", "🔴"),
            "neutral": ("#78909c", "#1a2029", "⚪"),
        }
        for i, (name, sig, val, desc) in enumerate(signals):
            color, bg, icon = sig_style[sig]
            with sig_cols[i]:
                st.markdown(f"""
<div style="background:{bg};border:1px solid {color};border-radius:10px;
            padding:12px 8px;text-align:center;height:110px;">
  <div style="font-size:22px">{icon}</div>
  <div style="font-weight:700;font-size:13px">{name}</div>
  <div style="color:{color};font-weight:600">{val}</div>
  <div style="font-size:11px;color:#aaa;margin-top:4px">{desc}</div>
</div>""", unsafe_allow_html=True)


# ─── News Tab ─────────────────────────────────────────────────────────────────

def _fmt_pubdate(pub) -> str:
    if isinstance(pub, (int, float)) and pub > 0:
        return datetime.datetime.fromtimestamp(pub).strftime("%Y/%m/%d %H:%M")
    if isinstance(pub, str) and pub:
        return pub[:30]
    return ""


def render_news_tab(stock_id: str, company_name: str):
    st.subheader(f"消息面 — {company_name} ({stock_id})")
    st.caption(
        "消息依類型分類評分：「技術突破」+30分、「訂單大增」+22分、「訴訟風險」-28分等，"
        "遠比單純計算正負面關鍵字更能反映新聞的實際影響。"
    )

    with st.spinner("載入並分析新聞中..."):
        yf_news = get_news(stock_id)
        all_news = get_all_news(stock_id, company_name, yf_news)
        news_score, reasons = calculate_news_sentiment_score(all_news)
        catalysts = get_catalysts(all_news)

    if not all_news:
        st.info("目前無法取得相關新聞，請稍後再試。")
        return

    # ── Summary metrics ───────────────────────────────────────────────────────
    pos_count = sum(1 for n in all_news if n["sentiment"] == "positive")
    neg_count = sum(1 for n in all_news if n["sentiment"] == "negative")
    neu_count = len(all_news) - pos_count - neg_count
    catalyst_pos = len(catalysts["positive"])
    catalyst_neg = len(catalysts["negative"])

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric("正面消息（篇）", pos_count)
    with col2:
        st.metric("負面消息（篇）", neg_count)
    with col3:
        st.metric("中性消息（篇）", neu_count)
    with col4:
        st.metric("消息面評分", news_score)

    # Sentiment bar
    total = len(all_news)
    pos_pct = pos_count / total * 100
    neg_pct = neg_count / total * 100
    neu_pct = 100 - pos_pct - neg_pct
    st.markdown(f"""
<div style="display:flex;height:16px;border-radius:8px;overflow:hidden;margin:10px 0 4px 0;">
  <div style="width:{pos_pct:.0f}%;background:#2f9e44;"></div>
  <div style="width:{neu_pct:.0f}%;background:#78909c;"></div>
  <div style="width:{neg_pct:.0f}%;background:#f03e3e;"></div>
</div>
<div style="display:flex;gap:16px;font-size:12px;color:#aaa;margin-bottom:8px;">
  <span>🟢 正面 {pos_pct:.0f}%</span>
  <span>⚪ 中性 {neu_pct:.0f}%</span>
  <span>🔴 負面 {neg_pct:.0f}%</span>
</div>""", unsafe_allow_html=True)

    # ── Catalyst section ──────────────────────────────────────────────────────
    if catalyst_pos > 0 or catalyst_neg > 0:
        st.markdown("---")
        st.markdown("#### 🔍 潛在尚未完全反映的催化劑")
        st.caption(
            "這些是「有特定業務影響的類型」新聞——技術突破、新訂單、法律風險等。"
            "股價對它們的消化通常需要數週到數月，可能仍有上漲或下跌空間。"
        )

        if catalysts["positive"]:
            st.markdown("**📈 潛在利多催化劑**")
            shown_impacts = set()
            for n in catalysts["positive"]:
                cat = n["category"]
                cat_key = n["category_key"]
                link = n.get("link") or "#"
                pub_str = _fmt_pubdate(n.get("pub_date", ""))
                st.markdown(f"""
<div style="background:#0a2d1c;border:1px solid {cat['color']};border-radius:8px;
            padding:12px 16px;margin:6px 0;">
  <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;">
    <span style="font-size:18px">{cat['emoji']}</span>
    <span style="font-size:13px;font-weight:700;color:{cat['color']};
                 border:1px solid {cat['color']};border-radius:4px;padding:2px 8px;">
      {cat['name']}  +{n['score_impact']}分
    </span>
    <span style="font-size:12px;color:#aaa;">{n.get('source','')} · {pub_str}</span>
  </div>
  <a href="{link}" target="_blank"
     style="color:#90caf9;text-decoration:none;font-size:14px;font-weight:500;">
    {n['title']}
  </a>
</div>""", unsafe_allow_html=True)

                # Article excerpt (fetched lazily, cached)
                if link and link != "#":
                    _exc = fetch_article_excerpt(link)
                    if _exc:
                        st.markdown(
                            f"<div style='font-size:12px;color:#b0bec5;margin:-4px 0 4px 0;"
                            f"padding:6px 10px;background:#0d1f14;border-radius:4px;"
                            f"border-left:2px solid #4caf50;'>"
                            f"📄 {_exc}</div>",
                            unsafe_allow_html=True,
                        )

                # Show impact estimate once per category type
                if cat_key not in shown_impacts:
                    shown_impacts.add(cat_key)
                    impact = get_catalyst_impact(cat_key)
                    if impact:
                        # 只給風險提醒、不給數字（第 9 步的產品決定，見 services/catalyst_impact.py）
                        st.caption(f"⚠️ {impact['emoji']} 「{impact['title']}」類消息要注意：{impact['risk_note']}")

        if catalysts["negative"]:
            st.markdown("**📉 潛在利空催化劑**")
            shown_impacts_neg = set()
            for n in catalysts["negative"]:
                cat = n["category"]
                cat_key = n["category_key"]
                link = n.get("link") or "#"
                pub_str = _fmt_pubdate(n.get("pub_date", ""))
                st.markdown(f"""
<div style="background:#2d0a0a;border:1px solid {cat['color']};border-radius:8px;
            padding:12px 16px;margin:6px 0;">
  <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;">
    <span style="font-size:18px">{cat['emoji']}</span>
    <span style="font-size:13px;font-weight:700;color:{cat['color']};
                 border:1px solid {cat['color']};border-radius:4px;padding:2px 8px;">
      {cat['name']}  {n['score_impact']}分
    </span>
    <span style="font-size:12px;color:#aaa;">{n.get('source','')} · {pub_str}</span>
  </div>
  <a href="{link}" target="_blank"
     style="color:#90caf9;text-decoration:none;font-size:14px;font-weight:500;">
    {n['title']}
  </a>
</div>""", unsafe_allow_html=True)

                # Article excerpt (fetched lazily, cached)
                if link and link != "#":
                    _exc_neg = fetch_article_excerpt(link)
                    if _exc_neg:
                        st.markdown(
                            f"<div style='font-size:12px;color:#b0bec5;margin:-4px 0 4px 0;"
                            f"padding:6px 10px;background:#1f0d0d;border-radius:4px;"
                            f"border-left:2px solid #f44336;'>"
                            f"📄 {_exc_neg}</div>",
                            unsafe_allow_html=True,
                        )

                if cat_key not in shown_impacts_neg:
                    shown_impacts_neg.add(cat_key)
                    impact = get_catalyst_impact(cat_key)
                    if impact:
                        st.caption(f"⚠️ {impact['emoji']} 「{impact['title']}」類消息要注意：{impact['risk_note']}")

    # ── All news list ─────────────────────────────────────────────────────────
    st.markdown("---")
    st.markdown("#### 所有新聞")

    _filter_key = f"news_filter_{stock_id}"
    # Reset to default when switching stocks (key changes → session_state entry absent)
    if _filter_key not in st.session_state:
        st.session_state[_filter_key] = ["positive", "negative", "neutral"]

    fcol1, fcol2 = st.columns([5, 1])
    with fcol1:
        filter_sent = st.multiselect(
            "篩選情緒",
            ["positive", "negative", "neutral"],
            default=["positive", "negative", "neutral"],
            format_func=lambda x: {"positive": "正面", "negative": "負面", "neutral": "中性"}[x],
            key=_filter_key,
        )
    with fcol2:
        if st.button("重置", key=f"news_filter_reset_{stock_id}"):
            st.session_state[_filter_key] = ["positive", "negative", "neutral"]
            st.rerun()

    if not filter_sent:
        st.info("請選擇至少一種情緒類別。")

    border_colors = {"positive": "#2f9e44", "negative": "#f03e3e", "neutral": "#78909c"}

    for n in [x for x in all_news if x["sentiment"] in filter_sent]:
        link = n.get("link") or "#"
        title = n.get("title", "")
        source = n.get("source", "")
        pub_str = _fmt_pubdate(n.get("pub_date", ""))
        sentiment = n["sentiment"]
        border = border_colors[sentiment]
        cat = n.get("category")

        cat_badge = ""
        if cat:
            cat_badge = (
                f'<span style="font-size:11px;font-weight:600;color:{cat["color"]};'
                f'border:1px solid {cat["color"]};border-radius:3px;padding:1px 6px;margin-left:8px;">'
                f'{cat["emoji"]} {cat["name"]}</span>'
            )

        impact = n.get("score_impact", 0)
        impact_str = f"+{impact}" if impact > 0 else str(impact)
        impact_color = "#4caf50" if impact > 0 else "#f44336" if impact < 0 else "#aaa"
        impact_badge = (
            f'<span style="font-size:11px;color:{impact_color};margin-left:6px;">'
            f'({impact_str}分)</span>'
        ) if impact != 0 else ""

        st.markdown(f"""
<div class="news-card" style="border-left-color:{border};">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;flex-wrap:wrap;gap:4px;">
    <span style="font-size:12px;color:#aaa;">{source} &nbsp;|&nbsp; {pub_str}</span>
    <span>{cat_badge}{impact_badge}</span>
  </div>
  <a href="{link}" target="_blank"
     style="color:#90caf9;text-decoration:none;font-size:15px;font-weight:500;">
    {title}
  </a>
</div>""", unsafe_allow_html=True)


# ─── Fundamental Tab ──────────────────────────────────────────────────────────

def render_fundamental_tab(stock_id: str, info: dict, financials: dict):
    st.subheader(f"基本面分析 — {resolve_company_name(stock_id, info)} ({stock_id})")

    fundamentals = analyze_fundamentals(info, financials, stock_id)

    st.markdown("#### 關鍵財務指標")
    cols = st.columns(4)
    metrics = [
        ("本益比 P/E", fundamentals.get("pe_ratio"), "{:.1f}"),
        ("股價淨值比 P/B", fundamentals.get("pb_ratio"), "{:.2f}"),
        ("ROE", fundamentals.get("roe"), "{:.1%}"),
        ("ROA", fundamentals.get("roa"), "{:.1%}"),
        ("淨利率", fundamentals.get("profit_margin"), "{:.1%}"),
        # 毛利率是**體質分的因子之一**（相對同業計分），不顯示的話使用者
        # 看不到分數怎麼來的。來源與計分同一份（官方批次損益表）。
        ("毛利率", fundamentals.get("gross_margin"), "{:.1%}"),
        ("每股淨值", fundamentals.get("bvps"), "{:.2f}"),
        ("營業利益率", fundamentals.get("operating_margin"), "{:.1%}"),
        ("殖利率", fundamentals.get("dividend_yield"), "{:.2%}"),
        ("Beta", fundamentals.get("beta"), "{:.2f}"),
        ("EPS", fundamentals.get("eps"), "{:.2f}"),
        ("負債/股東權益", fundamentals.get("debt_to_equity"), "{:.0f}"),
        ("流動比率", fundamentals.get("current_ratio"), "{:.2f}"),
        ("營收年增率", fundamentals.get("revenue_growth"), "{:.1%}"),
    ]
    for i, (label, value, fmt) in enumerate(metrics):
        with cols[i % 4]:
            display = fmt.format(value) if value is not None else "N/A"
            st.metric(label, display)

    # 同業毛利率 —— 體質分算的就是這個「相對同業」的百分點差，
    # 所以要跟分數一起看得到（絕對毛利率跨產業根本不能比）。
    _gmp = fundamentals.get("gross_margin_peer") or {}
    if _gmp.get("median") is not None:
        _rel_pp = fundamentals.get("gross_margin_rel_pp")
        _gm_rel = (f"，本檔 **{_rel_pp:+.1f}** 個百分點" if _rel_pp is not None
                   else "，本檔無毛利率（金融業或無資料）")
        st.caption(
            f"🏭 **同業毛利率**：{_gmp['industry']} 共 {_gmp['n']} 檔，"
            f"中位數 **{_gmp['median'] * 100:.1f}%**{_gm_rel}。"
            "　體質分計的是這個**相對同業**的差距，不是絕對毛利率"
            "（產業中位數從生技醫療 41% 到電子通路 8.3%，直接比等於獎勵特定產業）。"
        )

    # 同業本益比對照 —— 與卡片用同一份實作（services/sector.peer_pe），
    # 所以個股頁與選股頁不可能出現兩個不同的「同業」。
    _peer = _peer_pe(stock_id, fundamentals.get("pe_ratio"))
    if _peer:
        _rel = _peer.get("rel_pct")
        _rel_txt = (f"，本檔 {_rel:+.0f}%" if _rel is not None
                    else "，本檔無本益比（虧損或無資料）")
        # 「低本益比」的實證從實證檔讀（相對同業便宜，官方快照、2005 起每天進場），不要寫死結論
        _lp60 = ev_strategy_stats("lowpe", 60)
        _lp_txt = ((f"本專案回測過「相對同業便宜」選股，持有3個月超額 {_lp60['excess']:+.2f}%"
                    f"（t={_lp60['t']:+.2f}，"
                    + ("顯著為負" if _lp60.get("significant") and _lp60["excess"] < 0 else
                       "顯著為正" if _lp60.get("significant") else "未達顯著")
                    + "），體質分也已把估值移出。") if _lp60 else "體質分也已把估值移出。")
        st.caption(
            f"💡 **同業對照**：{_peer['industry']} 共 {_peer['n']} 檔，"
            f"本益比中位數 **{_peer['median']:.1f}**{_rel_txt}。"
            "　產業分類取自公開資訊觀測站官方資料，同業池含**上市與上櫃**，"
            "取**中位數而非平均**（分布右偏，幾檔百倍股就能把平均拉高一截；"
            "只算上市又會丟掉一半同業）。外部網站多半報「只算上市的平均」，"
            "所以數字會比這裡高，不是其中一邊抓錯。"
            "**這個對照只供定位參考、不進任何分數** —— " + _lp_txt
        )

    # ── 財報趨勢（毛利率／每股淨值是不是越來越高）──────────────────────────
    # ⚠️ 官方端點只給當期，所以這裡的歷史是**本專案自己每季累積**的
    #    （services/fin_history）。期數不足時明說「還在累積」，
    #    絕不拿 0 當「沒變化」——持股頁的趨勢分變化早就是這個規矩。
    _ft = _fin_trend(stock_id)
    _fstats = _fin_stats()
    if _ft:
        _parts = []
        if _ft.get("gm_yoy_pp") is not None:
            _parts.append(f"毛利率較 {_ft['yoy']} **{_ft['gm_yoy_pp']:+.1f}** 個百分點")
        elif _ft.get("gm_delta_pp") is not None:
            _parts.append(f"毛利率較 {_ft['prev']} **{_ft['gm_delta_pp']:+.1f}** 個百分點")
        if _ft.get("bvps_yoy_pct") is not None:
            _parts.append(f"每股淨值較 {_ft['yoy']} **{_ft['bvps_yoy_pct']:+.1f}%**")
        elif _ft.get("bvps_delta_pct") is not None:
            _parts.append(f"每股淨值較 {_ft['prev']} **{_ft['bvps_delta_pct']:+.1f}%**")
        if _parts:
            st.markdown("#### 📈 財報趨勢（自行累積）")
            st.markdown("　".join("・" + x for x in _parts))
            st.caption(
                f"目前累積 {_ft['n_periods']} 期（最新 {_ft['current']}）。"
                "每股淨值用「每股」而非權益總額——現金增資會讓權益總額變大，"
                "那是稀釋不是變強。**這兩個趨勢都無法回測**"
                "（官方端點只給當期，過去期別補不回來），僅供參考。"
            )
    elif _fstats.get("n_periods"):
        st.caption(
            f"📈 **財報趨勢累積中**：已存 {_fstats['n_periods']} 期"
            f"（最新 {_fstats['latest']}，{_fstats['codes_latest']} 檔）。"
            "官方端點只給當期、過去補不回來，所以毛利率與每股淨值的變化要等"
            "**下一季財報公布**（約 2~3 個月）才會出現。"
            "在那之前刻意不顯示，也不會拿 0 當「沒變化」。"
        )

    # 分隔線一律畫，不要跟著上面的條件式一起消失
    st.markdown("---")

    rev_hist = fundamentals.get("revenue_history")
    net_hist = fundamentals.get("net_income_history")

    if rev_hist is not None and not rev_hist.empty:
        st.markdown("#### 年度營收與淨利趨勢")
        fig = go.Figure()
        fig.add_trace(go.Bar(
            x=[str(d.year) for d in rev_hist.index],
            y=rev_hist.values / 1e9,
            name="營收 (十億)", marker_color="#74c0fc",
        ))
        if net_hist is not None and not net_hist.empty:
            fig.add_trace(go.Bar(
                x=[str(d.year) for d in net_hist.index],
                y=net_hist.values / 1e9,
                name="淨利 (十億)", marker_color="#a9e34b",
            ))
        fig.update_layout(
            height=350, barmode="group",
            plot_bgcolor="#0e1117", paper_bgcolor="#0e1117",
            font=dict(color="#fafafa"), yaxis_title="新台幣 (十億元)",
            legend=dict(orientation="h"), margin=dict(l=10, r=10, t=30, b=10),
        )
        st.plotly_chart(fig, use_container_width=True)

    q_rev = fundamentals.get("quarterly_revenue")
    if q_rev is not None and not q_rev.empty:
        st.markdown("#### 季度營收趨勢")
        fig2 = go.Figure()
        fig2.add_trace(go.Bar(
            x=[str(d)[:7] for d in q_rev.index],
            y=q_rev.values / 1e9,
            name="季營收", marker_color="#e599f7",
        ))
        fig2.update_layout(
            height=280, plot_bgcolor="#0e1117", paper_bgcolor="#0e1117",
            font=dict(color="#fafafa"), yaxis_title="新台幣 (十億元)",
            margin=dict(l=10, r=10, t=20, b=10),
        )
        st.plotly_chart(fig2, use_container_width=True)

    desc = info.get("longBusinessSummary")
    if desc:
        st.markdown("#### 公司簡介")
        st.markdown(f"> {desc}")


# ─── Target Price Tab ─────────────────────────────────────────────────────────

def render_target_price_tab(df: pd.DataFrame, info: dict, fundamentals: dict, company_name: str):
    st.subheader(f"目標價位分析 — {company_name}")

    with st.expander("💡 加權目標價是什麼？如何計算？", expanded=False):
        st.markdown("""
**加權目標價** 是把多種獨立估值方法的結果，依各自的可信度做加權平均後得出的「合理價值中心點」，
並非預測未來股價，更近似於「目前這支股票大概值多少錢」的量化估算。

| 方法 | 權重 | 說明 |
|------|------|------|
| 分析師共識 | **×4** | 法人研究員發布的目標價，最貼近市場預期 |
| 本益比 P/E | ×2 | 以公司成長率推估合理P/E倍數，再乘以EPS |
| 股價淨值比 P/B | ×1 | 以ROE推估合理P/B倍數，再乘以每股淨值 |
| 殖利率還原 | ×1 | 股利 ÷ 合理殖利率（3.5%）反推合理價 |
| 技術阻力 | ×1 | 近6個月最高點作為短線壓力/目標參考 |

**離現價太遠的方法（>±50%）會被濾除**，避免因資料品質問題拉偏結果。
每個方法的前提假設不同，分歧愈大代表不確定性愈高。

> ⚠️ 目標價只反映公開財務數據與歷史價格，無法預知技術突破、政策變化等非線性事件。
""")

    tp = calculate_target_price(df, info, fundamentals)
    current = tp["current_price"]
    rec_target = tp.get("recommended_target")
    upside = tp.get("upside_pct")
    t_low = tp.get("target_low")
    t_high = tp.get("target_high")
    methods = tp.get("methods", [])

    if rec_target is None:
        st.warning("目標價資料不足，請確認股票代碼或稍後再試。")
        return

    # Determine which methods were filtered out (outliers)
    included_names = set()
    for m in methods:
        if 0.5 * current < m["target"] < 1.7 * current:
            included_names.add(m["name"])

    # Header metrics
    upside_color = "#4caf50" if upside >= 0 else "#f44336"
    upside_icon = "🚀" if upside >= 15 else "📈" if upside >= 5 else "➡️" if upside >= 0 else "📉"

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric("現價 (TWD)", f"{current:.2f}")
    with col2:
        st.metric("加權目標價", f"{rec_target:.1f}")
    with col3:
        delta_val = rec_target - current
        st.metric("預期漲跌幅", f"{upside:+.1f}%", f"{delta_val:+.1f} TWD")
    with col4:
        st.metric("目標區間", f"{t_low:.0f} – {t_high:.0f}")

    # Big visual: current price position in target range
    st.markdown("#### 目標區間位置")
    if t_low is not None and t_high is not None and t_high > t_low:
        pos_pct = max(0, min(100, (current - t_low) / (t_high - t_low) * 100))
        tgt_pct = max(0, min(100, (rec_target - t_low) / (t_high - t_low) * 100))
        st.markdown(f"""
<div style="position:relative;margin:20px 0 30px 0;">
  <!-- Track -->
  <div style="background:#2d3548;height:16px;border-radius:8px;position:relative;">
    <!-- Target fill -->
    <div style="position:absolute;left:0;width:{tgt_pct:.0f}%;height:100%;
                background:linear-gradient(90deg,rgba(47,158,68,0.3),rgba(47,158,68,0.6));
                border-radius:8px;"></div>
    <!-- Current price marker -->
    <div style="position:absolute;left:{pos_pct:.1f}%;top:-8px;transform:translateX(-50%);
                background:#74c0fc;width:4px;height:32px;border-radius:2px;"></div>
    <!-- Target price marker -->
    <div style="position:absolute;left:{tgt_pct:.1f}%;top:-8px;transform:translateX(-50%);
                background:#4caf50;width:4px;height:32px;border-radius:2px;"></div>
  </div>
  <div style="display:flex;justify-content:space-between;margin-top:10px;font-size:13px;color:#aaa;">
    <span>低 {t_low:.1f}</span>
    <span style="color:#74c0fc;">● 現價 {current:.1f}</span>
    <span style="color:#4caf50;">★ 目標 {rec_target:.1f} ({upside:+.1f}%)</span>
    <span>高 {t_high:.1f}</span>
  </div>
</div>""", unsafe_allow_html=True)

    # Method comparison chart
    st.markdown("#### 各估值方法目標價比較")
    methods = tp.get("methods", [])
    if methods:
        method_names = [m["name"] for m in methods]
        method_targets = [m["target"] for m in methods]
        method_upsides = [m["upside_pct"] for m in methods]
        bar_colors = [
            "#4caf50" if u >= 10 else "#a9e34b" if u >= 0 else "#ff7043"
            for u in method_upsides
        ]

        fig = go.Figure()

        # Current price reference line
        fig.add_hline(
            y=current, line_dash="dash",
            line_color="#74c0fc", line_width=2,
            annotation_text=f"現價 {current:.1f}",
            annotation_position="right",
        )
        # Recommended target reference line
        fig.add_hline(
            y=rec_target, line_dash="dot",
            line_color="#4caf50", line_width=2,
            annotation_text=f"加權目標 {rec_target:.1f}",
            annotation_position="left",
        )

        fig.add_trace(go.Bar(
            x=method_names,
            y=method_targets,
            marker_color=bar_colors,
            text=[f"{t:.1f}<br>{u:+.1f}%" for t, u in zip(method_targets, method_upsides)],
            textposition="outside",
            textfont=dict(color="#fafafa", size=12),
            name="目標價",
        ))

        fig.update_layout(
            height=380,
            plot_bgcolor="#0e1117", paper_bgcolor="#0e1117",
            font=dict(color="#fafafa"),
            yaxis_title="股價 (TWD)",
            xaxis_tickangle=-20,
            showlegend=False,
            margin=dict(l=10, r=120, t=40, b=60),
        )
        fig.update_yaxes(showgrid=True, gridcolor="rgba(255,255,255,0.06)")
        st.plotly_chart(fig, use_container_width=True)

    # Detailed method breakdown
    st.markdown("#### 估值方法詳情")
    st.caption("✅ 納入加權 = 目標價落在現價 ±50% 內。❌ 排除 = 數值偏離過遠，視為資料品質問題，不計入加權平均。")

    yf_symbol = info.get("symbol", "")  # e.g. "2884.TW"

    for m in methods:
        upside_m = m["upside_pct"]
        conf_color = m["confidence_color"]
        up_color = "#4caf50" if upside_m >= 0 else "#f44336"
        up_icon = "▲" if upside_m >= 0 else "▼"
        is_included = m["name"] in included_names
        included_badge = (
            '<span style="font-size:11px;color:#4caf50;margin-left:8px;">✅ 納入加權</span>'
            if is_included else
            '<span style="font-size:11px;color:#888;margin-left:8px;">❌ 偏離過遠，排除</span>'
        )
        opacity = "1.0" if is_included else "0.45"

        # Source link — only for analyst consensus (yfinance data from Yahoo Finance)
        source_html = ""
        if m["name"] == "分析師共識目標價" and yf_symbol:
            yf_url = f"https://finance.yahoo.com/quote/{yf_symbol}/analysis/"
            source_html = (
                f"<div style='margin-top:8px;'>"
                f"<a href='{yf_url}' target='_blank' "
                f"style='display:inline-block;padding:3px 10px;"
                f"background:#1565c0;color:#e3f2fd;border-radius:5px;"
                f"font-size:12px;font-weight:600;text-decoration:none;'>🔗 Yahoo Finance 分析師頁面</a>"
                f"<span style='font-size:11px;color:#78909c;margin-left:8px;'>"
                f"資料來源：yfinance / Yahoo Finance 分析師預測匯總</span>"
                f"</div>"
            )
        elif m["name"] not in ("分析師共識目標價",):
            source_html = (
                "<div style='margin-top:6px;font-size:11px;color:#546e7a;'>📐 依公開財報數據模型估算</div>"
            )

        st.markdown(f"""
<div style="background:#1e2130;border-radius:8px;padding:14px 18px;margin:8px 0;
            border-left:4px solid {conf_color};opacity:{opacity};">
  <div style="display:flex;justify-content:space-between;align-items:center;">
    <div>
      <span style="font-size:20px">{m['emoji']}</span>
      <span style="font-weight:700;margin-left:8px;">{m['name']}</span>
      <span style="font-size:12px;color:{conf_color};margin-left:10px;
                   border:1px solid {conf_color};border-radius:4px;padding:2px 6px;">
        信心度: {m['confidence']}
      </span>
      {included_badge}
    </div>
    <div style="text-align:right;">
      <div style="font-size:22px;font-weight:900;">TWD {m['target']:.1f}</div>
      <div style="color:{up_color};font-size:14px;">{up_icon} {upside_m:+.1f}%</div>
    </div>
  </div>
  <div style="font-size:12px;color:#aaa;margin-top:8px;">{m['detail']}</div>
  {source_html}
</div>""", unsafe_allow_html=True)

    # ── Analyst targets from news ─────────────────────────────────────────────
    st.markdown("---")
    st.markdown("#### 🏦 法人目標價（新聞提取）")
    st.caption(
        "從 Google News 標題 + 部分內文自動提取外資機構目標價。"
        "幣別已自動辨識：TWD（台幣）= 可直接比較；USD = ADR 美元報價，不可直接比較現股。"
        "僅供輔助參考，請點連結確認原文。"
    )

    with st.spinner("搜尋法人目標價新聞..."):
        analyst_targets = get_analyst_targets(
            info.get("symbol", ""),
            company_name,
            current,
        )

    if analyst_targets:
        for at in analyst_targets:
            cur = at.get("currency", "unknown")
            dir_color = "#4caf50" if at["direction"] == "↑" else "#f44336" if at["direction"] == "↓" else "#aaa"

            # Currency badge
            if cur == "TWD":
                cur_badge = "<span style='font-size:11px;background:#1b5e20;color:#a5d6a7;border-radius:3px;padding:1px 5px;margin-left:6px;'>TWD</span>"
            elif cur == "USD":
                cur_badge = "<span style='font-size:11px;background:#b71c1c;color:#ffcdd2;border-radius:3px;padding:1px 5px;margin-left:6px;'>USD ⚠️ ADR</span>"
            else:
                cur_badge = "<span style='font-size:11px;background:#37474f;color:#cfd8dc;border-radius:3px;padding:1px 5px;margin-left:6px;'>幣別不明</span>"

            # Upside badge
            if at["upside_pct"] is not None:
                uc = "#4caf50" if at["upside_pct"] >= 0 else "#f44336"
                upside_html = f"<span style='color:{uc};font-weight:700;font-size:15px;'>{at['upside_pct']:+.1f}%</span>"
            else:
                upside_html = "<span style='color:#888;'>N/A（USD 不可比）</span>"

            # Rating
            rating_html = ""
            if at.get("rating"):
                rating_html = f"<span style='color:{at['rating_color']};font-weight:600;margin-left:8px;'>{at['rating']}</span>"

            link = at.get("link") or "#"
            title = at.get("title", "")
            pub = at.get("pub_date", "")[:16]
            source_name = at.get("source", "") or ""
            adr_note = at.get("adr_note", "")
            excerpt = at.get("excerpt", "")

            has_link = link and link != "#"
            link_btn = ""
            if has_link:
                link_btn = (
                    f"<a href='{link}' target='_blank' "
                    f"style='display:inline-block;margin-top:8px;padding:4px 10px;"
                    f"background:#1565c0;color:#e3f2fd;border-radius:5px;"
                    f"font-size:12px;font-weight:600;text-decoration:none;'>🔗 查看原文</a>"
                )
                if source_name:
                    link_btn += (
                        f"<span style='font-size:11px;color:#78909c;margin-left:8px;'>"
                        f"來源：{source_name}</span>"
                    )

            excerpt_html = ""
            if excerpt:
                excerpt_html = (
                    f"<div style='font-size:11px;color:#90a4ae;margin-top:6px;"
                    f"padding:5px 8px;background:#131c2b;border-radius:4px;"
                    f"border-left:2px solid #1565c0;'>"
                    f"📄 {excerpt}</div>"
                )
            adr_html = ""
            if adr_note:
                adr_html = (
                    f"<div style='font-size:11px;color:#ffcc80;margin-top:4px;'>"
                    f"ℹ️ {adr_note}</div>"
                )

            st.markdown(f"""
<div style="background:#1a2035;border:1px solid #2d3548;border-radius:8px;
            padding:12px 16px;margin:6px 0;">
  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
    <span style="font-size:16px;">{at['flag']}</span>
    <span style="font-weight:700;font-size:15px;">{at['bank']}</span>
    {cur_badge}
    <span style="font-size:18px;font-weight:900;margin-left:8px;">{at['price_note']}</span>
    <span style="color:{dir_color};font-size:16px;">{at['direction']}</span>
    {upside_html}
    {rating_html}
    <span style="color:#666;font-size:11px;margin-left:auto;">{pub}</span>
  </div>
  <div style="font-size:13px;color:#b0bec5;line-height:1.4;">
    {title[:120]}{'…' if len(title)>120 else ''}
  </div>
  {link_btn}
  {adr_html}
  {excerpt_html}
</div>""", unsafe_allow_html=True)
    else:
        st.info("未在近期新聞標題中找到可解析的法人目標價。如需確認，請直接查詢 Bloomberg 或各券商研究報告。")

    st.markdown("---")
    st.caption(
        "⚠️ 量化目標價為模型估算，法人目標價為新聞標題自動提取（非官方資料），"
        "均不能預知技術突破、法規變化、市場黑天鵝等非線性事件的影響，僅供參考。"
    )


# ─── Backtest verification ────────────────────────────────────────────────────

# Map each horizon to the forward window (trading days) used to judge its call.
_HORIZON_WINDOWS = [
    ("ultra_short", "極短線", 3),
    ("short", "短線", 5),
    ("medium", "中線", 20),
    ("long", "長線", 60),
]


def _verdict(score: int, fwd: float, bull_bar=None, bear_bar=None):
    """
    Judge a horizon's call (by score→direction) against the realized forward
    return. Returns (icon, label, color).

    bull_bar / bear_bar: 判定「偏多／偏空」的門檻。預設用綜合評分量表
    （BASE_THRESHOLDS 的買進線與觀望線），趨勢結構分那一列要傳自己的買進線
    ——兩個量表不同，先前這裡寫死 58/48。
    """
    if bull_bar is None:
        bull_bar = total_buy_threshold(0)
    if bear_bar is None:
        bear_bar = bull_bar - 10
    if fwd is None:
        return "⏳", "尚無足夠後續資料", "#78909c"
    if score >= bull_bar:    # bullish call
        if fwd > 1:
            return "✅", "準確（建議偏多，之後上漲）", "#4caf50"
        if fwd < -1:
            return "❌", "失準（建議偏多，之後下跌）", "#f44336"
        return "➖", "大致持平", "#ff9800"
    if score < bear_bar:     # bearish call
        if fwd < -1:
            return "✅", "準確（建議偏空，之後下跌）", "#4caf50"
        if fwd > 1:
            return "❌", "失準（建議偏空，之後上漲）", "#f44336"
        return "➖", "大致持平", "#ff9800"
    # neutral / hold
    if abs(fwd) <= 3:
        return "✅", "準確（建議觀望，之後盤整）", "#4caf50"
    return "➖", "觀望但後續有明顯波動", "#ff9800"


def render_backtest_verification(df, df_full, timeframe_recs, rec, trend_score=None):
    st.markdown("---")
    st.markdown("#### 📅 事後驗證：當時的建議準不準？")

    as_of_last = df.index[-1]
    as_of_close = float(df["Close"].iloc[-1])
    full_dates = list(df_full.index)
    try:
        pos = next(i for i, d in enumerate(full_dates) if d.date() == as_of_last.date())
    except StopIteration:
        st.info("找不到基準日對應的後續資料，無法驗證。")
        return

    closes = df_full["Close"]
    n_future = len(full_dates) - 1 - pos
    latest_close = float(closes.iloc[-1])
    latest_date = full_dates[-1].date()
    total_fwd = (latest_close / as_of_close - 1) * 100

    st.caption(
        f"基準日收盤 **{as_of_close:.2f}**（{as_of_last.date()}）→ 最新收盤 "
        f"**{latest_close:.2f}**（{latest_date}），期間共 {n_future} 個交易日、"
        f"實際 {total_fwd:+.1f}%。以下比對各週期「當時的建議」與「事後實際走勢」。"
    )

    rec_by_key = {h["key"]: h for h in timeframe_recs}
    # 「長」不在 horizon_cards 裡（全站的長期分數只有趨勢結構分一個），
    # 補一筆進來，否則整張表看不到最重要的那個週期。
    if trend_score is not None and "long" not in rec_by_key:
        _act = _action_for_score(trend_score)
        rec_by_key["long"] = {
            "key": "long", "name": "長期", "span": "趨勢結構分（全市場百分位）",
            "score": round(trend_score), "action": _act["action"],
            "icon": _act["icon"], "color": _act["color"],
            "bull_bar": TREND_BUY_BAR,
        }
    correct = 0
    judged = 0
    rows_html = []
    for key, name, win in _HORIZON_WINDOWS:
        h = rec_by_key.get(key)
        if not h:
            continue
        fpos = pos + win
        if fpos < len(full_dates):
            fwd_close = float(closes.iloc[fpos])
            fwd = (fwd_close / as_of_close - 1) * 100
            fwd_date = full_dates[fpos].date()
        else:
            fwd = None
            fwd_date = None
        icon, label, vcolor = _verdict(h["score"], fwd,
                                       bull_bar=h.get("bull_bar"))
        if fwd is not None:
            judged += 1
            if icon == "✅":
                correct += 1
        fwd_str = f"{fwd:+.1f}%" if fwd is not None else "—"
        fwd_date_str = f"（到 {fwd_date}）" if fwd_date else "（尚未到）"
        rows_html.append(f"""
<tr style="border-bottom:1px solid #2d3548;">
  <td style="padding:8px 10px;font-weight:700;">{h['name']}<br>
      <span style="font-size:11px;color:#90a4ae;">{h['span']}</span></td>
  <td style="padding:8px 10px;color:{h['color']};font-weight:700;">
      {h['icon']} {h['action']}<br>
      <span style="font-size:11px;color:#888;">評分 {h['score']}</span></td>
  <td style="padding:8px 10px;">+{win} 交易日<br>
      <span style="font-size:11px;color:#90a4ae;">{fwd_date_str}</span></td>
  <td style="padding:8px 10px;font-weight:800;color:{'#4caf50' if (fwd or 0)>=0 else '#f44336'};">
      {fwd_str}</td>
  <td style="padding:8px 10px;color:{vcolor};font-weight:600;">{icon} {label}</td>
</tr>""")

    acc_str = f"{correct}/{judged} 命中" if judged else "後續資料不足"
    acc_pct = (correct / judged * 100) if judged else 0
    acc_color = "#4caf50" if acc_pct >= 60 else "#ff9800" if acc_pct >= 40 else "#f44336"
    st.markdown(f"""
<div style="overflow-x:auto;">
<table style="width:100%;border-collapse:collapse;font-size:13px;background:#161b26;border-radius:8px;">
  <thead>
    <tr style="background:#1e2130;color:#b0bec5;font-size:12px;">
      <th style="padding:8px 10px;text-align:left;">週期</th>
      <th style="padding:8px 10px;text-align:left;">當時建議</th>
      <th style="padding:8px 10px;text-align:left;">驗證窗口</th>
      <th style="padding:8px 10px;text-align:left;">實際漲跌</th>
      <th style="padding:8px 10px;text-align:left;">結果</th>
    </tr>
  </thead>
  <tbody>{''.join(rows_html)}</tbody>
</table>
</div>
<div style="margin-top:10px;font-size:14px;">
  本次回測命中率：<span style="color:{acc_color};font-weight:800;">{acc_str}</span>
</div>""", unsafe_allow_html=True)
    st.caption(
        "⚠️ 命中判定：偏多建議之後上漲、偏空建議之後下跌、觀望之後盤整即視為命中。"
        "短週期（極短／短線）幾乎全由當日技術面與價量籌碼還原，回測較貼近真實；"
        "中長線含基本面／消息面成分，因免費資料無法完全還原到當日，僅供參考。"
    )


# ─── Recommendation Tab ───────────────────────────────────────────────────────

def render_recommendation_tab(
    df: pd.DataFrame, stock_id: str, info: dict,
    company_name: str, financials: dict,
    as_of_date=None, df_full=None,
):
    is_backtest = as_of_date is not None
    as_of_str = as_of_date.strftime("%Y%m%d") if is_backtest else ""
    title_suffix = f"（回測 {as_of_date}）" if is_backtest else ""
    st.subheader(f"投資建議 — {company_name} ({stock_id}){title_suffix}")

    with st.spinner("計算投資評分..."):
        # Shared core — identical to what 智能選股 runs (services/analysis.py)。
        # 個股頁一律抓新聞：只看一檔時多花幾秒無妨，而消息面正是這裡的重點之一。
        a = compute_scores(df, info, financials, stock_id, company_name,
                           as_of_date=as_of_date)
        tech_score = a["tech_score"]; fund_score = a["fund_score"]; news_score = a["news_score"]
        fundamentals = a["fundamentals"]
        tp = a["tp"]; target_upside = a["target_upside"]
        margin_signal = a["margin_signal"]; margin_trend = a["margin_trend"]
        volume_signal = a["volume_signal"]; market_regime = a["market_regime"]
        rec = a["rec"]; rationale = a["rationale"]; risk_plan = a["risk_plan"]
        timeframe_recs = a["horizon_cards"]; potential = a["potential"]

    # 主視覺＝**連續趨勢結構分**，與智能選股／我的持股完全同一個數字。
    # 這裡曾經顯示舊的離散長線分，於是同一檔股票在個股頁是 94、在持股頁是 56.7
    # （台積電實測），使用者連續問了兩次「到底幾分」。全站只留一個長期分數。
    _tr = a.get("trend") or {}
    _long_sc = _tr.get("score")
    _stale = _tr.get("stale") or _long_sc is None
    if _stale:
        _long_sc = 0
    _long_act = _action_for_score(_long_sc)
    _pf_thr = trend_buy_bar()

    col_gauge, col_details = st.columns([1, 2])

    with col_gauge:
        fig_gauge = go.Figure(go.Indicator(
            mode="gauge+number",
            value=_long_sc,
            title={"text": "趨勢結構分（全市場百分位）",
                   "font": {"size": 15, "color": "#fafafa"}},
            number={"font": {"size": 52, "color": _long_act["color"]}},
            gauge={
                "axis": {"range": [0, 100], "tickfont": {"color": "#fafafa"}},
                "bar": {"color": _long_act["color"], "thickness": 0.3},
                "steps": [
                    {"range": [0, _pf_thr], "color": "rgba(240,62,62,0.18)"},
                    {"range": [_pf_thr, 100], "color": "rgba(76,175,80,0.22)"},
                ],
                "threshold": {
                    "line": {"color": "#ffd54f", "width": 4},
                    "thickness": 0.9, "value": _pf_thr,
                },
                "bgcolor": "rgba(0,0,0,0)",
            },
        ))
        fig_gauge.update_layout(
            height=300, paper_bgcolor="#0e1117",
            font=dict(color="#fafafa"),
            margin=dict(l=30, r=30, t=50, b=10),
        )
        st.plotly_chart(fig_gauge, use_container_width=True)

        _pass = (not _stale) and _long_sc >= _pf_thr
        st.markdown(f"""
<div style="background:{'#0a3d1c' if _pass else '#3d2a0a'};
            border:2px solid {_long_act['color']};
            border-radius:12px;padding:16px;text-align:center;">
  <div style="font-size:30px">{_long_act['icon']}</div>
  <div style="font-size:24px;font-weight:900;color:{_long_act['color']}">
    {_long_act['action']}</div>
  <div style="font-size:12px;color:#cfd8dc;margin-top:6px;">
    {'✅ 已達實證門檻' if _pass else '⚠️ 未達實證門檻'} {_pf_thr:.0f} 分
  </div>
</div>""", unsafe_allow_html=True)
        if _stale:
            st.warning("尚未跑過全市場掃描，無法算出這檔在市場中的百分位。"
                       "請先到 **🎯 智能選股** 掃描一次。")
        else:
            # 基準日一定要講：趨勢分的意思是「贏過**當天**全市場幾 %」，
            # 拿一份舊分布算出來的名次看起來一樣正常（見 ui.dist_basis_note）。
            _basis = dist_basis_note()
            if _tr.get("outdated"):
                st.warning(_basis)
            st.caption(
                f"分數＝距季線／均線排列／季線斜率在**全市場的百分位**，"
                f"{_long_sc:.0f} 分代表趨勢強度贏過 {_long_sc:.0f}% 的股票。"
                + ("" if _tr.get("outdated") else f"　{_basis}") + "\n\n"
                + threshold_note(20)
            )
            for _w in (a.get("trend_why") or []):
                st.caption(f"· {_w}")
            _xp_full = exit_plan(_long_sc, compact=False)
            if _xp_full:
                with st.expander("🚪 那什麼時候該賣？", expanded=False):
                    st.markdown(_xp_full)

        # 綜合評分退居輔助 —— 只給**體質等級**，不給買賣動作。
        # 主視覺（上方儀表板）的動作詞是由趨勢結構分推導的；這裡若再給一個
        # 由綜合評分推導的動作詞，同一頁就會出現兩個互相打架的建議。
        _health = health_grade(fund_score)
        st.markdown(f"""
<div style="background:#1a2035;border:1px solid {_health['color']};border-radius:10px;
            padding:10px 14px;text-align:center;margin-top:10px;">
  <div style="font-size:11px;color:#90a4ae;">綜合評分（技術+基本面+消息+目標價）</div>
  <div style="font-size:26px;font-weight:900;color:{_health['color']}">{rec['total_score']}</div>
  <div style="font-size:13px;color:{_health['color']}">體質 {fund_score}・{_health['label']}</div>
</div>""", unsafe_allow_html=True)

        # 兩個分數常常不一致，直接說明為什麼，而不是讓使用者自己猜
        if (not _stale) and abs(_long_sc - rec["total_score"]) >= 15:
            higher = "趨勢結構分" if _long_sc > rec["total_score"] else "綜合評分"
            _t60_ev = ev_strategy_stats("trend", 60)
            _t60_txt = ((f"回測持有3個月超額 {_t60_ev['excess']:+.2f}%（t={_t60_ev['t']:+.2f}，"
                         + ("顯著" if _t60_ev.get("significant") else "未達顯著") + "）。")
                        if _t60_ev else "")
            st.info(
                f"❓ **為什麼兩個分數差這麼多？**（{_long_sc} vs {rec['total_score']}）\n\n"
                "它們量的是**不同東西**，不是互相矛盾：\n\n"
                f"· **趨勢結構分 {_long_sc:.0f}**＝只看**價格結構**"
                "（距季線、均線排列、季線斜率）在全市場的相對位置。"
                "這是本站排序用的主訊號，" + _t60_txt + "\n\n"
                f"· **綜合評分 {rec['total_score']}**＝再加上基本面（{rec['fund_score']}）、"
                f"消息（{rec['news_score']}）、目標價，並扣除融資籌碼風險。"
                "這是**體質與風險**的總覽；其中基本面、消息、目標價沒有歷史資料可以回測。\n\n"
                f"目前 **{higher}** 較高。常見情境：**股價長期走勢很強、但基本面偏弱或"
                "散戶槓桿過重**——趨勢還在，但底子與籌碼有隱憂。"
                "兩者都看，不要只憑一個數字下決定。"
            )

    with col_details:
        st.markdown(f"#### 評分分解")
        st.caption(rec.get("weight_note", ""))

        def score_bar(label, score, note=""):
            c = "#f03e3e" if score < 40 else "#4caf50" if score > 60 else "#ff9800"
            note_html = f'<span style="font-size:11px;color:#aaa;margin-left:8px;">{note}</span>' if note else ""
            st.markdown(f"""
<div style="margin:8px 0;">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
    <span style="font-weight:600">{label}{note_html}</span>
    <span style="color:{c};font-weight:700">{score}/100</span>
  </div>
  <div style="background:#1e2130;border-radius:4px;height:12px;overflow:hidden;">
    <div style="background:{c};width:{score}%;height:100%;border-radius:4px;"></div>
  </div>
</div>""", unsafe_allow_html=True)

        has_tp = rec.get("tp_score") is not None
        if has_tp:
            score_bar("📊 技術面", rec["tech_score"], "×35%")
            score_bar("💹 基本面", rec["fund_score"], "×35%")
            score_bar("📰 消息面", rec["news_score"], "×15%")
            upside = rec.get("target_upside_pct", 0) or 0
            tp_note = f"目標價 {upside:+.1f}%  ×15%"
            score_bar("💰 目標價面", rec["tp_score"], tp_note)
        else:
            score_bar("📊 技術面", rec["tech_score"], "×40%")
            score_bar("💹 基本面", rec["fund_score"], "×40%")
            score_bar("📰 消息面", rec["news_score"], "×20%")

        st.markdown(f"""
<div style="background:#1e2130;border-radius:8px;padding:14px;margin-top:16px;">
  <div style="font-style:italic;color:#ccc;">{rec['summary']}</div>
</div>""", unsafe_allow_html=True)

    # ── 為什麼這麼建議（理由綜合說明）─────────────────────────────────────────
    st.markdown("---")
    st.markdown("#### 🧭 為什麼給這個建議")

    # Market regime context — the bar this score had to clear
    if market_regime and market_regime.get("regime") != "unknown":
        mr_color = market_regime["color"]
        adj = rec.get("regime_adj", 0)
        _base_bar = total_buy_threshold(0)
        adj_txt = (f"買進門檻 {_base_bar} {adj:+d} → "
                   f"<b>{rec.get('buy_threshold', _base_bar)}</b>"
                   if adj else f"買進門檻維持 {_base_bar}")
        st.markdown(f"""
<div style="background:#161b26;border-left:4px solid {mr_color};border-radius:6px;
            padding:8px 14px;margin:0 0 10px 0;">
  <span style="color:{mr_color};font-weight:700;">大盤環境：{market_regime['label']}</span>
  <span style="color:#cfd8dc;font-size:13px;"> — {market_regime['ma_note']}（{adj_txt}）</span>
</div>""", unsafe_allow_html=True)

    supports_html = "".join(
        f"<li style='margin:3px 0;color:#a5d6a7;'>{s}</li>" for s in rationale["supports"]
    ) or "<li style='color:#888;'>目前無明顯偏多因素</li>"
    pressures_html = "".join(
        f"<li style='margin:3px 0;color:#ef9a9a;'>{p}</li>" for p in rationale["pressures"]
    ) or "<li style='color:#888;'>目前無明顯偏空／風險因素</li>"
    st.markdown(f"""
<div style="background:#161b26;border:1px solid {rec['color']};border-radius:10px;
            padding:16px 18px;">
  <div style="font-size:15px;font-weight:700;color:{rec['color']};margin-bottom:6px;">
    {rec['icon']} {rationale['headline']}
  </div>
  <div style="font-size:13px;color:#cfd8dc;line-height:1.6;margin-bottom:12px;">
    {rationale['synthesis']}
  </div>
  <div style="display:flex;gap:24px;flex-wrap:wrap;">
    <div style="flex:1;min-width:240px;">
      <div style="font-size:13px;font-weight:700;color:#4caf50;margin-bottom:2px;">✅ 支撐買進的理由</div>
      <ul style="margin:0;padding-left:18px;font-size:12px;">{supports_html}</ul>
    </div>
    <div style="flex:1;min-width:240px;">
      <div style="font-size:13px;font-weight:700;color:#f44336;margin-bottom:2px;">⚠️ 偏空／需留意的理由</div>
      <ul style="margin:0;padding-left:18px;font-size:12px;">{pressures_html}</ul>
    </div>
  </div>
</div>""", unsafe_allow_html=True)

    st.markdown("---")
    r1, r2, r3, r4 = st.columns(4)
    with r1:
        st.markdown("#### 📊 技術面根據")
        for reason in rec["tech_reasons"]:
            icon = "🟢" if "+" in reason else "🔴" if "-" in reason else "⚪"
            st.markdown(f"{icon} {reason}")
    with r2:
        st.markdown("#### 💹 基本面根據")
        for reason in rec["fund_reasons"]:
            icon = "🟢" if "+" in reason else "🔴" if "-" in reason else "⚪"
            st.markdown(f"{icon} {reason}")
    with r3:
        st.markdown("#### 📰 消息面")
        for reason in rec["news_reasons"]:
            st.markdown(f"　{reason}")
    with r4:
        st.markdown("#### 💰 目標價面")
        tp_r = rec.get("tp_reason")
        if tp_r:
            icon = "🟢" if "+" in tp_r else "🔴" if "-" in tp_r else "⚪"
            st.markdown(f"{icon} {tp_r}")
        else:
            st.markdown("⚪ 目標價資料不足")

    # ── Timeframe-specific recommendations ────────────────────────────────────
    st.markdown("---")
    st.markdown("#### ⏱ 短中期評分（輔助）")
    st.info(
        "📌 **這些分數的差別是「用多長週期的指標計算」，不是「建議你抱多久」。**\n\n"
        "兩者互相獨立：想做短線不代表要改看短線分。各週期分數的實證列在下方（都讀實證檔）。\n\n"
        "「長期」不在這裡，因為那就是上方的**趨勢結構分**——"
        "全站只留一個長期數字，避免同一檔出現兩個都叫長線的分數。"
    )
    tf_cols = st.columns(3)
    for tcol, h in zip(tf_cols, timeframe_recs):
        with tcol:
            eff = ev_horizon_efficacy(h["key"])
            drivers_html = "".join(
                f"<div style='font-size:11px;color:#b0bec5;margin-top:3px;'>• {d}</div>"
                for d in h["drivers"]
            )
            eff_badge = (
                f"<span style='font-size:10px;background:{eff['color']}22;"
                f"color:{eff['color']};border:1px solid {eff['color']};"
                f"border-radius:4px;padding:1px 5px;margin-left:6px;'>"
                f"{eff['tag']} {eff['label']}</span>" if eff else ""
            )
            st.markdown(f"""
<div style="background:{rec['bg_color'] if False else '#1a2035'};
            border:1px solid {h['color']};border-radius:10px;padding:12px 14px;
            margin:4px 0;min-height:200px;">
  <div style="font-size:15px;font-weight:800;">{h['name']}{eff_badge}</div>
  <div style="font-size:11px;color:#90a4ae;margin-bottom:8px;">{h['span']}</div>
  <div style="display:flex;align-items:baseline;gap:8px;">
    <span style="font-size:30px;font-weight:900;color:{h['color']};">{h['score']}</span>
    <span style="font-size:13px;color:#888;">/100</span>
  </div>
  <div style="font-size:15px;font-weight:700;color:{h['color']};margin:4px 0 8px 0;">
    {h['icon']} {h['action']}
  </div>
  <div style="font-size:11px;color:#78909c;border-top:1px solid #2d3548;
              padding-top:6px;">{h['desc']}</div>
  {drivers_html}
</div>""", unsafe_allow_html=True)
            if eff:
                st.caption(f"{eff['tag']} {eff['note']}")

    # ── Potential (潛力) — 與智能選股共用同一份計分 ───────────────────────────
    # ⚠️ 這裡刻意**不印「符合／未達潛伏股條件」**。那個判定來自已移除的
    #    `potential.qualifies`，它是與各策略 filters 平行的第二套結論，
    #    且門檻沒有實證支持。要看某檔有沒有入選，下方「在各選股策略中的
    #    入選情形」才是唯一出口。
    st.markdown("---")
    st.markdown("#### 🌱 潛力面：還有沒有上漲空間？")
    st.caption(
        "與上方「綜合評分」互補：綜合評分看『現在強不強』，潛力分看『還有沒有空間』。"
        "同一檔可能綜合分高但潛力低（已大漲），或反之。"
    )
    pc1, pc2, pc3, pc4, pc5 = st.columns(5)
    with pc1:
        st.metric("潛力總分", potential.get("total", 0))
    with pc2:
        st.metric(f"🚀 前瞻 ×{_POT_W['prospect']:.0%}", potential.get("prospect", 0))
    with pc3:
        st.metric(f"💰 空間 ×{_POT_W['upside']:.0%}", potential.get("upside_score", 0))
    with pc4:
        st.metric(f"🌱 低基期 ×{_POT_W['low_base']:.0%}", potential.get("low_base", 0),
                  f"52週 {potential.get('position_pct', 0):.0f}%")
    with pc5:
        # 話題**不計分**，只當背景資訊。放在最後、標明不計分，
        # 避免它長得跟另外三個計分構面一樣而被當成第四個依據。
        st.metric("📰 話題（不計分）", potential.get("buzz", 0),
                  f"{potential.get('pos_catalysts', 0)} 催化劑")
    st.markdown(f"""
<div style="background:#161b26;border-left:4px solid #7986cb;
            border-radius:6px;padding:10px 14px;margin:6px 0;">
  <span style="color:#cfd8dc;font-size:13px;">{potential.get('summary','')}</span>
</div>""", unsafe_allow_html=True)
    with st.expander("潛力面各構面理由", expanded=False):
        st.caption(
            f"潛力總分 = 前瞻 {_POT_W['prospect']:.0%} + 空間 {_POT_W['upside']:.0%}"
            f" + 低基期 {_POT_W['low_base']:.0%}。"
            "**話題不在總分內**——它來自新聞標題的關鍵字分類，不是真的在分析題材，"
            "且新聞評分有反身性（漲越多、正面報導越多），放進分數會獎勵已經漲完的股票。"
        )
        pe1, pe2 = st.columns(2)
        with pe1:
            st.markdown("**📰 話題（不計分，僅供參考）**")
            for x in potential.get("buzz_reasons", []) or ["—"]:
                st.markdown(f"　• {x}")
            st.markdown("**🚀 前瞻（成長）**")
            for x in potential.get("prospect_reasons", []) or ["成長數據有限"]:
                st.markdown(f"　• {x}")
        with pe2:
            st.markdown("**💰 空間（目標價）**")
            for x in potential.get("upside_reasons", []) or ["目標價資料有限"]:
                st.markdown(f"　• {x}")
            st.markdown("**🌱 低基期（是否還沒漲）**")
            for x in potential.get("low_base_reasons", []) or ["—"]:
                st.markdown(f"　• {x}")

    # ── Risk plan: turn the call into something executable ────────────────────
    if risk_plan:
        st.markdown("---")
        st.markdown("#### 🛡 風險控管計畫（停損／停利／風報比）")
        st.caption(
            "光說「買進」不夠——這裡用 ATR（真實波動幅度）換算出場點。停損取「現價−2×ATR」"
            "與近20日低點中較合理者；停利優先用加權目標價。"
        )
        # 停損與風報比的實證從 backtest_results.json（main_3y）讀，不要寫死結論
        _sl = {h: ev_stats_model("長線", h) for h in (20, 60)}
        _rr = ev_stats_model("高風報比", 20)
        _sl_parts = [f"持有{('1個月' if h == 20 else '3個月')} {d['excess_return']:+.2f}% → "
                     f"{d['excess_with_stoploss']:+.2f}%"
                     for h, d in _sl.items() if d and d.get("excess_with_stoploss") is not None]
        _sl_worse = bool(_sl_parts) and all(
            d["excess_with_stoploss"] < d["excess_return"]
            for d in _sl.values() if d and d.get("excess_with_stoploss") is not None)
        _sl_txt = ((("⚠️ **回測：加上這個停損後，平均超額變低**" if _sl_worse else
                     "回測：加上這個停損前後的平均超額")
                    + f"——同一批選股（「長線」模型、{ev_run_desc()}）用同一套停損規則："
                    + "、".join(_sl_parts) + "（沒有檢定兩者的差是否顯著）。") if _sl_parts else "")
        _rr_txt = (f"「依風報比 R:R 排序選股」持有1個月超額 {_rr['excess_return']:+.2f}%"
                   f"（t={_rr['t_stat']:+.2f}，{'顯著' if _rr.get('significant') else '未達顯著'}）。"
                   if _rr else "")
        st.warning(
            _sl_txt + _rr_txt
            + "→ 建議把停損價當作**風險意識與部位控管的參考**，而非機械執行的出場規則。"
        )
        rp = risk_plan
        k1, k2, k3, k4 = st.columns(4)
        with k1:
            st.metric("建議停損", f"{rp['stop']:.2f}", f"{rp['stop_pct']:.1f}%")
        with k2:
            st.metric("停利目標", f"{rp['take']:.2f}", f"{rp['take_pct']:+.1f}%")
        with k3:
            st.metric("風險報酬比 R:R",
                      f"{rp['rr']:.2f}" if rp["rr"] else "N/A", rp["verdict"])
        with k4:
            st.metric("波動度 (ATR)", f"{rp['atr_pct']:.1f}%", rp["vol_label"])
        pos = rp.get("suggested_position_pct")
        pos_txt = (f"若單筆最多虧損總資金 {_RISK_PER_TRADE:.0f}%，"
                   f"此標的建議部位上限約 "
                   f"**{pos:.0f}%**（停損幅度 {abs(rp['stop_pct']):.1f}%）。") if pos else ""
        st.markdown(f"""
<div style="background:#161b26;border-left:4px solid {rp['verdict_color']};
            border-radius:6px;padding:10px 14px;margin:6px 0;">
  <span style="color:{rp['verdict_color']};font-weight:700;">{rp['verdict']}</span>
  <span style="color:#cfd8dc;font-size:13px;">
    — 每股風險 {abs(rp['stop_pct']):.1f}%、潛在報酬 {rp['take_pct']:+.1f}%
    （停利依據：{rp['take_source']}）</span>
</div>""", unsafe_allow_html=True)
        if pos_txt:
            st.caption(pos_txt)

    # ── 這檔的趨勢分落在哪個實證區間？ ──────────────────────────────────────
    # ⚠️ 必須用**趨勢結構分**查趨勢分的分桶表。先前這裡拿舊的離散長線分去查，
    #    等於用 A 量表的分數去對 B 量表的門檻。
    _bsc = (a.get("trend") or {}).get("score")
    if _bsc is not None:
        b = ev_trend_bucket(_bsc, 20)
        if b:
            # 判定一律走 ui.bucket_verdict（持股頁卡片也用它）：看校準過的顯著性，不是只看正負。
            # 第 8 步以前只要超額為正就打 ✅、寫「值得進場」，連不顯著的 50~60 分那一格也是。
            bi, bc, _phrase = bucket_verdict(b)
            btxt = {"✅": "，歷史上**顯著**贏過大盤。",
                    "🟡": (f"，為正但**這一格本身未達顯著**（買進線 {TREND_BUY_BAR:.0f} 的依據是各格單調、"
                          "超額在這裡由負轉正，不是單一格的顯著性）。"),
                    "⛔": "。此區間歷史上**顯著**輸給大盤，追價需謹慎。",
                    "⚠️": "。此區間歷史超額為負（未達顯著），追價需謹慎。"}[bi]
            _crit = f"，門檻 ±{b['t_crit']:.2f}" if b.get("t_crit") else ""
            st.markdown(f"""
<div style="background:#161b26;border-left:4px solid {bc};border-radius:6px;
            padding:10px 14px;margin:8px 0;">
  <span style="color:{bc};font-weight:700;">
    {bi} 趨勢結構分 {_bsc:.0f} 落在 {b['range']} 區間</span>
  <span style="color:#cfd8dc;font-size:13px;">
    — 歷史上此區間持有1個月的**超額報酬 {b.get('excess', 0):+.2f}%、
    贏大盤比率 {b.get('beat_rate', 0):.0f}%**（t={b.get('t', 0):+.2f}{_crit}、
    {b.get('periods', 0)} 期）{btxt}
  </span>
</div>""", unsafe_allow_html=True)

    # ── Backtest verification: did the as-of recommendation pan out? ───────────
    if is_backtest and df_full is not None:
        render_backtest_verification(df, df_full, timeframe_recs, rec,
                                     trend_score=_long_sc if not _stale else None)

    # ── Volume (量價關係) section ──────────────────────────────────────────────
    st.markdown("---")
    st.markdown("#### 📊 量價關係（成交量．多時間尺度）")
    st.caption(
        "成交量是判斷「漲跌是否有量能支撐」的關鍵，也與融資籌碼互相牽動。除了今日量能，"
        "更比較 5日／20日／60日均量：5日>20日>60日＝量能持續放大（趨勢扎實）；"
        "反之為量能萎縮；僅短期爆量而長期基期低則追價須存疑。"
    )
    if volume_signal.get("vol_ratio") is not None:
        vs_rel = volume_signal["relationship"]
        vs_sig = volume_signal["signal"]
        vs_color = {"bullish": "#4caf50", "bearish": "#f44336"}.get(vs_sig, "#ff9800")
        vr = volume_signal["vol_ratio"]
        vp5 = volume_signal.get("price5_pct")
        vp5_str = f"{vp5:+.1f}%" if vp5 is not None else "N/A"
        struct = volume_signal.get("vol_structure", "")
        ma5 = volume_signal.get("vol_ma5")
        ma20 = volume_signal.get("vol_ma20")
        ma60 = volume_signal.get("vol_ma60")
        sm = volume_signal.get("short_mid_ratio")
        ml = volume_signal.get("mid_long_ratio")

        def _lots(v):  # shares → 張 (1 張 = 1000 股)
            return f"{v/1000:,.0f} 張" if v else "N/A"

        vcol1, vcol2, vcol3, vcol4 = st.columns(4)
        with vcol1:
            st.metric("量價型態", vs_rel)
        with vcol2:
            st.metric("今日量能", f"{vr:.1f}x 月均量", "爆量" if volume_signal.get("is_spike") else None)
        with vcol3:
            st.metric("量能結構", struct)
        with vcol4:
            st.metric("近5日股價", vp5_str)

        # Multi-timescale volume averages
        mcol1, mcol2, mcol3 = st.columns(3)
        with mcol1:
            st.metric("短期均量 (5日)", _lots(ma5),
                      f"為20日 {sm*100:.0f}%" if sm else None)
        with mcol2:
            st.metric("中期均量 (20日)", _lots(ma20),
                      f"為60日 {ml*100:.0f}%" if ml else None)
        with mcol3:
            st.metric("長期均量 (60日)", _lots(ma60))

        st.markdown(f"""
<div style="background:#161b26;border-left:4px solid {vs_color};border-radius:6px;
            padding:10px 14px;margin:6px 0;">
  <span style="color:{vs_color};font-weight:700;">「{vs_rel}」</span>
  <span style="color:#cfd8dc;font-size:13px;">— {volume_signal['explain']}</span>
</div>""", unsafe_allow_html=True)
    else:
        st.info("成交量資料不足（需至少約 25 個交易日），無法判讀量價關係。")

    # ── Margin (融資) chip-structure section ──────────────────────────────────
    st.markdown("---")
    st.markdown("#### 💳 融資（散戶槓桿）籌碼面：數量水準 × 增減趨勢")
    st.caption(
        "融資＝散戶借錢買股。看兩件事：①「使用率」= 融資餘額 ÷ 融資限額（數量相對股本，"
        "過高＝籌碼凌亂）；②「餘額增減趨勢」= 融資餘額近期是加碼還是退場（融資大增＝散戶追"
        "槓桿、籌碼變重；融資大減＝去槓桿、籌碼安定）。資料來源：證交所每日信用交易統計。"
    )
    if margin_signal.get("level") == "na":
        st.info(margin_signal["reasons"][0])
    else:
        usage = margin_signal["usage_pct"]
        level = margin_signal["level"]
        lvl_map = {
            "high": ("#f44336", "偏高 ⚠️"),
            "elevated": ("#ff9800", "略高"),
            "normal": ("#4caf50", "正常"),
            "low": ("#4caf50", "正常"),
        }
        lvl_color, lvl_label = lvl_map.get(level, ("#78909c", level))
        bar_pct = max(0, min(100, usage))
        chg5 = margin_signal.get("change_5d")
        chg_long = margin_signal.get("change_long")
        long_days = margin_signal.get("long_days", 0)
        trend_label = margin_signal.get("trend_label", "資料不足")
        chg5_str = f"{chg5:+.1f}%" if chg5 is not None else "N/A"
        chg_long_str = f"{chg_long:+.1f}%" if chg_long is not None else "N/A"
        trend_color = {
            "大增": "#f44336", "增加": "#ff9800", "持平": "#78909c",
            "減少": "#4caf50", "大減": "#4caf50",
        }.get(trend_label, "#78909c")
        bal = margin_signal.get("balance")
        bal_str = f"{bal:,.0f} 張" if bal is not None else "N/A"
        short_bal = margin_signal.get("short_balance")
        m_date = margin_signal.get("date", "")

        mc1, mc2, mc3, mc4, mc5 = st.columns(5)
        with mc1:
            st.metric("融資使用率", f"{usage:.1f}%", lvl_label)
        with mc2:
            st.metric("融資餘額（數量）", bal_str)
        with mc3:
            st.metric("融資趨勢", trend_label,
                      f"{long_days}日 {chg_long_str}" if chg_long is not None else None)
        with mc4:
            st.metric("近5日融資變化", chg5_str)
        with mc5:
            st.metric("融券餘額", f"{short_bal:,.0f} 張" if short_bal is not None else "N/A")

        # Trend banner — makes the 增減趨勢 verdict explicit
        st.markdown(f"""
<div style="background:#161b26;border-left:4px solid {trend_color};border-radius:6px;
            padding:8px 14px;margin:4px 0 8px 0;">
  <span style="color:{trend_color};font-weight:700;">融資餘額趨勢：{trend_label}</span>
  <span style="color:#cfd8dc;font-size:13px;">
    （近 {long_days} 日 {chg_long_str}、近 5 日 {chg5_str}）
    — {'散戶加碼槓桿、籌碼變重，偏空注意' if trend_label in ('大增','增加') else '散戶去槓桿、籌碼趨安定，偏多' if trend_label in ('大減','減少') else '融資水位穩定'}
  </span>
</div>""", unsafe_allow_html=True)

        st.markdown(f"""
<div style="margin:6px 0 4px 0;">
  <div style="background:#2d3548;height:14px;border-radius:7px;position:relative;overflow:hidden;">
    <div style="width:{bar_pct:.0f}%;height:100%;background:{lvl_color};border-radius:7px;"></div>
  </div>
  <div style="display:flex;justify-content:space-between;font-size:11px;color:#78909c;margin-top:3px;">
    <span>0%</span>
    <span style="color:#ff9800;">警戒 ~15%</span>
    <span style="color:#f44336;">偏高 ~27%</span>
    <span>50%</span>
  </div>
</div>""", unsafe_allow_html=True)

        # ── 量價 × 融資趨勢圖（股價+融資餘額 上 / 成交量 下，同一交易日對齊）──────
        if len(margin_trend) >= 2:
            # Map df closes & volumes by date for alignment with margin dates (YYYYMMDD)
            close_by_date, vol_by_date = {}, {}
            for idx, row in df[["Close", "Volume"]].iterrows():
                try:
                    key = idx.strftime("%Y%m%d")
                    close_by_date[key] = float(row["Close"])
                    vol_by_date[key] = float(row["Volume"])
                except Exception:
                    pass
            x_labels = [f"{p['date'][4:6]}/{p['date'][6:8]}" for p in margin_trend]
            balances = [p["balance"] for p in margin_trend]
            prices = [close_by_date.get(p["date"]) for p in margin_trend]
            volumes = [vol_by_date.get(p["date"]) for p in margin_trend]
            # colour volume bars by that day's price direction
            vol_colors = []
            for i, p in enumerate(prices):
                if i == 0 or p is None or prices[i - 1] is None:
                    vol_colors.append("#78909c")
                else:
                    vol_colors.append("#f03e3e" if p >= prices[i - 1] else "#2f9e44")

            fig_m = make_subplots(
                rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.08,
                row_heights=[0.62, 0.38],
                specs=[[{"secondary_y": True}], [{"secondary_y": False}]],
                subplot_titles=("股價 vs 融資餘額", "成交量"),
            )
            # Row 1: 融資餘額 (bar) + 股價 (line, secondary y)
            fig_m.add_trace(go.Bar(
                x=x_labels, y=balances, name="融資餘額 (張)",
                marker_color="#ff9800", opacity=0.6,
            ), row=1, col=1, secondary_y=False)
            if any(p is not None for p in prices):
                fig_m.add_trace(go.Scatter(
                    x=x_labels, y=prices, name="股價 (收盤)",
                    line=dict(color="#74c0fc", width=2.4), mode="lines+markers",
                ), row=1, col=1, secondary_y=True)
            # Row 2: 成交量 (bar, coloured by up/down day)
            if any(v is not None for v in volumes):
                fig_m.add_trace(go.Bar(
                    x=x_labels, y=volumes, name="成交量",
                    marker_color=vol_colors, opacity=0.75, showlegend=False,
                ), row=2, col=1)
            fig_m.update_layout(
                height=340, plot_bgcolor="#0e1117", paper_bgcolor="#0e1117",
                font=dict(color="#fafafa"),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                margin=dict(l=10, r=10, t=40, b=10), bargap=0.4,
            )
            fig_m.update_yaxes(title_text="融資(張)", showgrid=True,
                               gridcolor="rgba(255,255,255,0.06)", row=1, col=1, secondary_y=False)
            fig_m.update_yaxes(title_text="股價", showgrid=False, row=1, col=1, secondary_y=True)
            fig_m.update_yaxes(title_text="量", showgrid=True,
                               gridcolor="rgba(255,255,255,0.06)", row=2, col=1)
            st.plotly_chart(fig_m, use_container_width=True)
            st.caption(
                "💡 近 20 日趨勢，三者一起看：融資餘額（橘柱）、股價（藍線）、成交量（紅漲/綠跌）。"
                "融資柱狀持續墊高＝散戶加碼槓桿；融資增+量增+價漲＝追高過熱；"
                "融資增+價跌＝出貨套牢；融資柱狀下滑+價穩＝去槓桿、籌碼安定。"
            )

        for rsn in margin_signal["reasons"]:
            icon = "🔴" if "-" in rsn else "🟢" if "+" in rsn else "⚪"
            st.markdown(f"{icon} {rsn}")
        if m_date:
            st.caption(f"資料日期：{m_date}")

    st.markdown("---")
    st.markdown("#### ⚠️ 風險提示")
    for warning in rec["risk_warnings"]:
        st.warning(warning)
    st.info("本系統僅供輔助參考，不構成投資建議。股市有風險，投資需謹慎。")


# ─── Screener ─────────────────────────────────────────────────────────────────

FWD_HORIZONS = (5, 10, 20, 60)


def _forward_returns(df_full, as_of_last):
    """Realized % return from `as_of_last` forward N trading days (and to today)."""
    dates = list(df_full.index)
    try:
        pos = next(i for i, d in enumerate(dates) if d.date() == as_of_last)
    except StopIteration:
        return {}
    closes = df_full["Close"]
    base = float(closes.iloc[pos])
    if not base:
        return {}
    out = {}
    for h in FWD_HORIZONS:
        out[h] = ((float(closes.iloc[pos + h]) / base - 1) * 100
                  if pos + h < len(dates) else None)
    out["today"] = (float(closes.iloc[-1]) / base - 1) * 100
    return out


def _analyze_one_stock(stock_id: str, period: str = None, limit_up_info=None,
                       as_of_date=None, skip_news=False, raw_df=None):
    """
    limit_up_info: dict from get_limit_up_stocks(), or None for regular pool stocks.
    as_of_date: when set, everything is computed as of that past date (backtest)
                and realized forward returns are attached.

    Uses the SAME shared core as 個股分析 (services/analysis.py) so both pages
    always agree — see that module for why they used to diverge.
    """
    try:
        df, df_full, _iq, _has_iq = prepare_frame(stock_id, as_of_date=as_of_date,
                                                  raw=raw_df)
        if df is None or df.empty or len(df) < 20:
            return None
        info = get_ticker_info(stock_id)
        # ⚠️ 刻意不呼叫 get_financials()：它回傳的 income_stmt / quarterly_income
        #    只被 `analyze_fundamentals` 用來產生 revenue_history 等**畫圖用**欄位，
        #    而那些圖只出現在個股分析的基本面頁；這個函式回傳的 row 從來不帶它們。
        #    ROE／淨利率／營收成長／負債比早已改走公開資訊觀測站的批次財報，
        #    所以少抓這一份不會讓任何分數改變，卻省掉每檔約 2.5 秒
        #    （全市場掃描的深度分析階段約 40 檔 → 省 1~2 分鐘）。
        financials = {}

        # Chinese name first (yfinance returns English for TW stocks)
        company_name = resolve_company_name(stock_id, info, limit_up_info)

        a = compute_scores(df, info, financials, stock_id, company_name,
                           as_of_date=as_of_date, skip_news=skip_news)
        tech_score = a["tech_score"]; fund_score = a["fund_score"]; news_score = a["news_score"]
        tp = a["tp"]; rec = a["rec"]; potential = a["potential"]
        margin_signal = a["margin_signal"]; risk_plan = a["risk_plan"]
        fundamentals = a["fundamentals"]

        current_price = df["Close"].iloc[-1]
        prev_price = df["Close"].iloc[-2] if len(df) > 1 else current_price
        change_pct = (current_price - prev_price) / prev_price * 100

        return {
            "stock_id":     stock_id,
            "company_name": company_name,
            "current_price": current_price,
            "change_pct":   change_pct,
            "total_score":  rec["total_score"],
            "action":       rec["action"],
            "action_en":    rec["action_en"],
            "color":        rec["color"],
            "icon":         rec["icon"],
            "tech_score":   tech_score,
            "fund_score":   fund_score,
            # ⚠️ 不要寫死 True。判準是「官方批次財報有沒有這一檔」，
            #    由 analyze_fundamentals 產出，掃描路徑用的是同一個表達式。
            #    （2026-09-15 起粗掃也走批次財報，所以「有沒有深度分析」
            #    早就不是這個旗標的意思了。）
            "has_financials": bool(fundamentals.get("has_financials")),
            "news_score":   news_score,
            # ⚠️ 略過新聞時 `news_score` 是佔位的中性 50，不是量出來的。
            #    這與 `has_financials` 完全同一類：**50 不能同時代表「中性」
            #    與「沒抓」**。先前只靠 `preliminary` 區分，但深度分析過的列
            #    會把它設成 False，於是 skip_news 開啟時卡片照印一個實心的 50、
            #    黃色長條畫到一半、而且沒有任何註記——2026-09-30 把
            #    「略過新聞」改成預設開啟之後，那變成每位使用者的預設狀態。
            "has_news":     not skip_news,
            "target_price": tp.get("recommended_target"),
            "upside_pct":   tp.get("upside_pct"),
            "target_low":   tp.get("target_low"),
            "target_high":  tp.get("target_high"),
            # 走 fundamentals 而不是直接讀 info：本益比的來源與虧損處理
            # 統一在 analyze_fundamentals（官方優先、虧損為 None）。
            "pe_ratio":     fundamentals.get("pe_ratio"),
            # 相對同業的本益比 —— 與掃描路徑同一個實作（attach_peer_metrics）
            "pe_rel_pct":   fundamentals.get("pe_rel_pct"),
            "dividend_yield": fundamentals.get("dividend_yield"),  # normalised fraction
            # 走 fundamentals：官方批次月營收（累計年增）優先、yfinance 只補缺。
            # 直接讀 info 會讓這條路徑拿 yfinance 的 TTM，與全市場掃描不同把尺——
            # 本益比就是這樣出過錯的。
            "revenue_growth": fundamentals.get("revenue_growth"),
            # Margin (融資) chip-structure risk
            "margin_usage":   margin_signal.get("usage_pct"),
            "margin_level":   margin_signal.get("level"),
            "margin_penalty": margin_signal.get("penalty", 0),
            # Potential ("sleeper") scoring
            "potential":      potential,
            # Risk plan (ATR stop / target / R:R) — used to filter poor risk-reward
            "rr":             (risk_plan or {}).get("rr"),
            "atr_pct":        (risk_plan or {}).get("atr_pct"),
            "stop_pct":       (risk_plan or {}).get("stop_pct"),
            # Per-horizon scores borrowed from 個股分析 — lets the screener rank by
            # holding period instead of a single blended number.
            "horizon": {h["key"]: {"score": h["score"], "action": h["action"],
                                   "icon": h["icon"], "color": h["color"],
                                   "name": h["name"], "span": h["span"]}
                        for h in a["horizon_cards"]},
            # 純技術週期分：排序與實證對照用（回測驗證的就是它）
            "horizon_tech": {k: v["score"] for k, v in a["horizon_tech"].items()},
            "above_ma120": a.get("above_ma120"),
            "r60": a.get("r60"),
            "vol60": a.get("vol60"),
            "overheat": a.get("overheat") or {},
            "trend_score": (a.get("trend") or {}).get("score"),
            "trend_pcts": (a.get("trend") or {}).get("percentiles") or {},
            "trend_why": a.get("trend_why") or [],
            # 量價方向（回測顯示：長線分 + 量價未轉弱 是最佳組合）
            "volume_adj": (a["volume_signal"] or {}).get("score_adj", 0),
            # Backtest only: realized forward returns from the as-of date
            "fwd": _forward_returns(df_full, df.index[-1].date()) if as_of_date else {},
            "as_of_last": df.index[-1].date() if as_of_date else None,
            # Limit-up / streak metadata (None for regular pool)
            "is_limit_up":      limit_up_info is not None,
            "limit_up_pct":     (limit_up_info or {}).get("change_pct"),
            # ⚠️ 不要預設 "TWSE"：沒有 limit_up_info 時要自己查官方清單，
            #    否則深度分析會把上櫃股改標成上市（見 _is_otc 的唯一實作）。
            "exchange":         ((limit_up_info or {}).get("exchange")
                                 or ("TPEX" if _is_otc(stock_id) else "TWSE")),
            "max_streak":       (limit_up_info or {}).get("max_streak", 0),
            "trailing_streak":  (limit_up_info or {}).get("trailing_streak", 0),
            "last_days_ago":    (limit_up_info or {}).get("last_days_ago", 0),
        }
    except Exception:
        return None


def render_forward_log_box():
    """
    向前紀錄（第 10 步）：狀態＋「📮 現在記一筆」。使用者選擇不排程，靠想到就按。
    今天已經記過就不出現按鈕（同一天只有最早一筆會被評估，再按沒有意義）。
    記錄的條件是協定固定的（services/forward_log.PROTOCOL），與這頁目前選的門檻無關。
    """
    from services import forward_log as _fl
    stt = _fl.status()
    with st.expander(
            "📮 向前紀錄" + ("：今天已記 ✅" if stt["today_done"]
                            else (f"：上次 {stt['days_since']} 天前" if stt["days_since"] is not None
                                  else "：還沒有紀錄")),
            expanded=not stt["today_done"] and (stt["days_since"] is None or stt["days_since"] >= 7)):
        st.caption(
            "把系統**當下**選出的股票記下來，之後用真的走勢檢驗回測是不是高估了。"
            f"條件固定（{_fl.PROTOCOL['min_turnover'] / 1e8:g} 億以上、只看上市、五個策略各前 "
            f"{_fl.PROTOCOL['topn']} 名），跟你在這頁選的門檻無關。"
            "大約每週記一次就好；在全市場模式按「重新掃描」也會自動記。"
            f"目前共 {stt['signal_dates']} 個記錄日。")
        if stt["today_done"]:
            st.caption(f"今天已經記過了（{stt['last_ts'][11:16]}）；同一天只算最早那一筆。")
        elif st.button("📮 現在記一筆", key="fwd_record_now"):
            with st.spinner("掃描全市場並記錄中（有快取時約半分鐘，沒有約 3～5 分鐘）…"):
                try:
                    e, notes = _fl.record_now(source="app_button")
                    st.success(f"已記下第 {e['seq'] + 1} 筆（資料日期 {e['data_date']}、股票池 {len(e['pool'])} 檔）。"
                               "記得偶爾提交 forward_log.jsonl。")
                    for n in notes:
                        st.caption(f"⚠️ {n}")
                except Exception as exc:
                    st.error(f"這次沒有記到：{exc}")
        st.caption("每季在終端機跑一次 `python3 forward_log.py evaluate` 看結果。")


def render_smart_screener_page():
    st.title("🎯 智能選股")
    st.markdown(
        "一次掃描、多種策略：換策略只是把**同一批掃描結果**重新排序，不會重抓資料。"
        "每張卡片都同時顯示『趨勢結構分』（選股訊號）、『綜合評分』（體質總覽）"
        "與『潛力分』，並標明哪一個才是該策略的排序依據。"
    )

    # 說明文字用**同一次回測**的可比數字，不用形容詞（「實證最強」看不出誰比誰強）
    strat_label = st.radio(
        "選股策略", STRAT_LABELS, horizontal=True, key="smart_strategy",
        captions=[strategy_caption(s["key"], 60) for s in STRATEGIES],
    )
    sdef = get_strategy(strat_label)
    strategy = sdef["key"]

    # The limit-up universe is only fetched for the 漲停動能 strategy — that toggle
    # is now part of the strategy itself rather than a separate checkbox.
    include_limit_up = (strategy == "limitup")

    # ── Scan universe ────────────────────────────────────────────────────────
    # 一排三欄，由左到右是「掃哪些股票 → 範圍多寬 → 顯示幾檔」：
    #   ① 掃描範圍（全市場／熱門股池）＋ 排除上櫃  ← 兩者都在回答「哪些股票」
    #   ② 流動性門檻
    #   ③ 顯示前 N 名 ＋ 略過新聞
    # 先前排除上櫃跟流動性滑桿擠在同一欄、而「掃描範圍」單獨在左邊，
    # 兩個同類的選項反而被拆開；「略過新聞」也自己佔了一整列。
    uc1, uc2, uc3 = st.columns([1.7, 1.5, 1.1])
    with uc1:
        universe_label = st.radio(
            "掃描範圍", ["🌏 全市場：上市+上櫃（完整）", "⭐ 熱門股池（快速）"],
            index=0, key="smart_universe", horizontal=False,
        )
        full_market = universe_label.startswith("🌏")
        # 排除上櫃 —— 與流動性門檻一樣是**記憶體過濾**，不重掃。
        # 刻意不改掃描範圍：趨勢結構分是「當日全市場橫斷面百分位」，
        # 若把上櫃整批抽掉再算百分位，同一檔股票在選股頁與個股／持股頁
        # 就會出現兩個分數（那兩頁對照的是掃描落地的全市場分布）。
        # 因此照樣算全市場，只是不顯示上櫃股。
        # 只在全市場模式下**顯示**這個勾選框（熱門股池 31 檔全是上市，勾了沒意義）。
        # 刻意用 if 而不是 `full_market and st.checkbox(...)`：後者靠 `and` 短路
        # 讓 widget 根本不被建立，看起來一樣但很容易被誤讀成「有畫但停用」。
        # 也刻意不用 disabled= —— 本專案的教訓是「掛著一個按了沒反應的控制項，
        # 比沒有它更糟」（已移除過一個永遠停用的週期選單）。
        exclude_otc = False
        if full_market:
            exclude_otc = st.checkbox(
                "排除上櫃股（只看上市）", value=True, key="smart_ex_otc",
                help="只是**不顯示**上櫃股，不會重新掃描。趨勢結構分仍以上市＋上櫃的"
                     "全市場百分位計算，所以同一檔股票在各頁的分數不會因為這個開關而變。",
            )
    with uc2:
        if full_market:
            min_turnover_yi = st.select_slider(
                "流動性門檻（日成交金額）",
                options=[0.1, 0.3, 0.5, 1.0, 2.0, 5.0], value=0.5,
                format_func=lambda v: f"{v} 億",
                key="smart_liq",
                help="成交金額太低的股票買賣不易、滑價大。調低可看更多冷門股，"
                     "調高只看流動性好的。**改這個不會重新掃描**（記憶體過濾）。",
            )
        else:
            min_turnover_yi = 0.0
            st.markdown("<div style='padding-top:8px;font-size:13px;color:#78909c;'>"
                        "熱門股池不需設流動性門檻</div>", unsafe_allow_html=True)
    with uc3:
        # 預設 10 名 —— 第 9 步的產品決定：策略對照的實證就是取前 10 名量的，
        # 第 11 名以後沒有實證涵蓋。使用者仍可自己調多。
        # ⚠️ `n_enrich = min(top_n*2+6, 40)` 在 20 名以上觸頂，
        # 所以顯示 30 名時後面 20 名不會有新聞與目標價（卡片會標「◷ 未深度分析」）。
        top_n = st.selectbox("顯示前 N 名", [5, 10, 15, 20, 30], index=1,
                             help="預設前 10 名：策略實證就是取前 10 名量的，第 11 名以後沒有實證涵蓋。")
        # 體質門檻 —— 加掛在**所選策略**上的額外條件（不是另一個策略）。
        # 排序仍由該策略有回測背書的訊號負責，這只是再濾掉體質不合格的。
        # 界線取自 ui.HEALTH_BANDS（基本面分的量表），不要沿用綜合評分的 68/58/48
        _health_opts = {"不設限": None}
        for _bar, _lab, _ in _HEALTH_BANDS[::-1]:
            _health_opts[f"{_lab}以上（基本面 ≥{_bar}）"] = _bar
        _health_label = st.selectbox(
            "體質門檻", list(_health_opts), index=0, key="smart_health",
            help="在所選策略之外**再加一條**「基本面要夠好」的條件"
                 "（營收成長／ROE／淨利率／毛利率（相對同業）／負債權益比；"
                 "**不含估值**——本益比與殖利率都跟股價掛勾，"
                 "已另外用徽章與過熱警示呈現），"
                 "用來找『趨勢強且體質也好』的股票。\n\n"
                 "財報取自公開資訊觀測站的批次資料，涵蓋約 99% 的上市櫃股；"
                 "少數取不到的會標「無財報資料」並一律不通過。\n\n"
                 "⚠️ 這條件**無法回測**（財報沒有歷史快照），下方實證數字不含它。",
        )
        health_bar = _health_opts[_health_label]
        st.session_state["smart_health_bar"] = health_bar
        # 估值門檻 —— 與體質門檻同一種東西（加掛在所選策略上），所以放在一起。
        # 界線取自 strategies.PE_BANDS，與 `lowpe` 策略共用同一張表。
        _pe_opts = {"不設限": None}
        for _b, _lab in _PE_BANDS:
            _pe_opts[_lab] = _b
        _pe_label = st.selectbox(
            "估值門檻（相對同業）", list(_pe_opts), index=0, key="smart_pe",
            help="在所選策略之外**再加一條**「本益比要比同業便宜」的條件。\n\n"
                 "比的是**官方產業別的同業中位數**，不是絕對倍數——絕對門檻"
                 "（例如 12 倍以下）量到的其實是「哪些產業本來就便宜」，"
                 "半導體與電子零組件的中位數都接近 29 倍，再便宜也進不去。\n\n"
                 "虧損股（沒有本益比）與同業檔數不足的一律不通過。\n\n"
                 + _pe_help_evidence(),
        )
        pe_bar = _pe_opts[_pe_label]
        st.session_state["smart_pe_bar"] = pe_bar
        skip_news = st.checkbox(
            "⚡ 略過新聞分析", value=True, key="smart_skipnews",
            help=("新聞抓取是掃描最慢的一環（每檔約 6 秒），略過可快 2–3 倍。"
                  "新聞面佔綜合評分 15%，但因為沒有歷史新聞快照，"
                  "它的貢獻**從未被回測驗證**。略過後消息面以中性 50 計；"
                  "趨勢結構分完全不含新聞，排序結論不受影響。"),
        )

    if full_market:
        st.caption(
            "🌏 全市場模式：涵蓋**上市＋上櫃**，**每一檔**都會實際計算"
            "技術面、量價、低基期位階、估值與風報比（非抽樣粗篩）。"
            "新聞與詳細財報無法批次取得，會在入圍後再補齊。"
            "（融資資料目前僅上市有，上櫃股不計融資扣分。）"
        )
    else:
        st.caption("⭐ 快速模式：只掃 31 檔熱門股（約 1.6% 市場覆蓋率），速度快但看不到中小型潛伏股。")

    # 整併成 5 個策略後沒有任何策略的排序會讀「週期評分」選單，該選單已移除；
    # 排序依據改由每個策略的 `sort_desc` 寫在下方說明列。
    horizon_key, horizon_label = None, "趨勢結構分"
    _, col_cfg3 = st.columns([2.2, 2.1])
    with col_cfg3:
        regime = get_market_regime()
        if regime.get("regime") != "unknown":
            st.markdown(
                f"<div style='padding-top:26px;font-size:13px;'>大盤環境："
                f"<span style='color:{regime['color']};font-weight:700;'>{regime['label']}</span>"
                f"<span style='color:#78909c;'>　綜合評分買進線 "
                f"{total_buy_threshold(regime['threshold_adj'])}</span></div>",
                unsafe_allow_html=True,
            )

    # ── Backtest evidence for the chosen strategy ─────────────────────────────
    # ⚠️ 這裡以前是用 `evidence_model` 去 backtest_results.json 查「名字相近的舊模型」，
    #    結果 5 個策略有 4 個顯示的是**別的模型**的成績：
    #      · sectorhot 顯示「強勢族群+長線分」——但本策略排序早已改成趨勢結構分
    #      · contrarian 顯示「潛力潛伏」——整併後的篩選條件已不同
    #      · lowpe 顯示「P1 純低本益比」——沒有本策略的 3–12 倍區間限制
    #      · limitup 因為查不到模型而顯示「尚未回測」，其實有 139 期的同場比較資料
    #    這正是本專案再三犯的「名字是新的、數字是舊的」。
    #    改為一律讀 strategy_comparison.json：那份是**直接呼叫 strategies.select()**
    #    量出來的，測的就是 App 實跑的定義，也是唯一可跨策略比較的來源。
    _cmp20 = ev_strategy_stats(strategy, 20)
    _cmp60 = ev_strategy_stats(strategy, 60)
    _wf20 = ev_strategy_wf(strategy, 20)
    # 顯著與否用校準門檻（evidence.strategy_stats 已補上 significant／t_crit）。
    # ⚠️ 不要再寫 abs(t) >= 1.96：重疊視窗下那會有一成以上的誤判。
    ev_v = ev_verdict({"excess_return": _cmp20.get("excess"),
                       "significant": bool(_cmp20.get("significant"))}
                      if _cmp20 else {})
    if _cmp20:
        _net = _cmp20.get("net_excess")
        _net_txt = (f"（扣成本 {_net:+.2f}%）" if _net is not None else "")
        _crit = _cmp20.get("t_crit")
        _sig_txt = (("（統計顯著" if _cmp20.get("significant") else "（不顯著")
                    + (f"，門檻 ±{_crit:.2f}）" if _crit else "）"))
        _h60_txt = (f"　持有3個月：<b>{_cmp60['excess']:+.2f}%</b>"
                    f"（t={_cmp60['t']:+.2f}）" if _cmp60 else "")
        # 對 0050（第 9 步的產品決定）—— 同一批進場日、改買 0050 抱同樣天數
        _v0050 = [f"持有{_lab}{_t}" for _lab, _t in
                  (("1個月", vs_0050_text(strategy, 20, bold=False)),
                   ("3個月", vs_0050_text(strategy, 60, bold=False))) if _t]
        _0050_txt = ("<br>對照 0050：" + "；".join(_v0050)) if _v0050 else ""
        st.markdown(f"""
<div style="background:#161b26;border-left:4px solid {ev_v['color']};border-radius:6px;
            padding:10px 14px;margin:6px 0 10px 0;">
  <span style="color:{ev_v['color']};font-weight:700;">{ev_v['icon']} 回測實證：{ev_v['label']}</span>
  <span style="color:#cfd8dc;font-size:13px;">
    — {_cmp20.get('periods', '—')} 期、持有1個月：
    <b style="color:{ev_v['color']};">超額報酬 {_cmp20['excess']:+.2f}%</b>{_net_txt}、
    贏過「隨便買」的期數比率 {_cmp20.get('beat_rate', 0):.0f}%、
    t={_cmp20.get('t', 0):+.2f}
    {_sig_txt}
    {_h60_txt}
    {_0050_txt}
  </span>
</div>""", unsafe_allow_html=True)
        if health_bar or pe_bar is not None:
            _added = "、".join(
                x for x in (("體質門檻" if health_bar else None),
                            ("估值門檻" if pe_bar is not None else None)) if x)
            _why = ("體質門檻**量不出成績**——財報沒有歷史快照可還原，"
                    "回測時每一檔都只能給中性值。" if health_bar else "")
            _pe_why = (pe_addon_note(strategy, 60) if pe_bar is not None else "")
            st.caption(
                "↑ 這份數字是本策略**原本的定義**跑出來的"
                f"（{_cmp_periods() or '—'} 期、同一批換股日、同一個等權基準），"
                f"**不含你加上的{_added}**。" + _why + _pe_why
            )
        else:
            st.caption(
                "↑ 這份數字是**直接呼叫本策略的實際篩選/排序程式**跑出來的"
                f"（{_cmp_periods() or '—'} 期、同一批換股日、同一個等權基準），"
                "所以它測的就是你現在按下去會得到的東西。"
            )
        # 走查（前後半段）—— 全期平均會掩蓋「後來失效」這件事
        if _wf20 and _wf20.get("first_half") is not None:
            _f, _sd = _wf20["first_half"], _wf20["second_half"]
            _flip = (_f is not None and _sd is not None and _f * _sd < 0)
            st.caption(
                f"走查驗證（持有1個月）：前半段 {_f:+.2f}%、後半段 {_sd:+.2f}%"
                + ("　⚠️ **前後半段變號＝不穩定**，全期平均會掩蓋這件事。"
                   if _flip else "　（前後半段同向，較穩定）")
            )

        # ── 依「目前大盤環境」給參考 ──────────────────────────────────────────
        # ⚠️ 分環境檢驗只做在舊的同家族模型上，**不是本策略的定義**。
        #    先前這裡直接寫「此策略歷史超額報酬 X%」，等於把別的模型的成績
        #    掛在這個策略名下。現在明確標示它是誰量的。
        # ⚠️ 分盤勢的數字只是**分組平均、沒有檢定**，所以不給 ✅／⚠️ 判定（第 8 步以前正值就打 ✅，
        #    而且讀的是修正前的 179 期舊表）。也不再寫「走查顯示固定用一個模型較好」——
        #    現在的實證檔裡沒有那份走查結果，畫面不能替它背書。
        cur_reg = regime.get("regime", "neutral")
        rs = ev_regime_model(sdef["evidence_model"], cur_reg) \
            if sdef["evidence_model"] else {}
        if rs:
            _rs_run = {"official_2005": "2005 年起", "main_3y": "近 3 年"}.get(rs.get("run"), "")
            # 第 9 步的產品決定（使用者，2026-12-22）：保留，但「量的是舊模型、只是平均」
            # 要寫在標題與正文最前面，不能藏在句尾的括號裡。
            st.markdown(f"""
<div style="background:#161b26;border-left:4px solid #78909c;border-radius:6px;
            padding:10px 14px;margin:0 0 10px 0;">
  <div style="color:#b0bec5;font-weight:700;">
    📊 僅供參考 —— 這不是「{sdef['label']}」的成績</div>
  <div style="color:#cfd8dc;font-size:13px;margin-top:4px;">
    · 量的是<b>舊模型「{sdef['evidence_model']}」</b>，它和本策略現在的篩選方式不同。<br>
    · 只是<b>分組平均、沒有做顯著性檢定</b>：回測期間（{_rs_run}）歸為「{rs['regime_label']}」的
      {rs['periods']} 期，舊模型持有 1 個月平均超額 {rs['excess_return']:+.2f}%。
      不能據此說本策略在目前的「{regime.get('label', '')}」環境下比較好或比較差。
  </div>
</div>""", unsafe_allow_html=True)
            if rs.get("rule"):
                st.caption(f"回測裡的盤勢是這樣分的：{rs['rule']}。畫面上方的大盤環境由 App 另外判讀"
                           "（也看季線與近 60 日報酬），兩者不一定一致。")
        else:
            st.caption(
                f"（本策略尚未做分環境檢驗，因此不顯示「{regime.get('label', '')}」"
                "環境下的表現。查無資料 ≠ 表現不佳。）"
            )

        if _cmp20["excess"] < 0 and _cmp20.get("significant"):
            st.warning(
                f"⚠️ **全期間平均而言，此策略顯著輸給「隨便買」**"
                f"（持有1個月超額 {_cmp20['excess']:+.2f}%，"
                f"{_cmp20.get('periods', '—')} 期中只有 "
                f"{_cmp20.get('beat_rate', 0):.0f}% 贏過大盤）。"
                "頁面仍提供它供你自行研判，但這不是有依據的建議。"
            )
    else:
        st.caption(f"❔ 此策略尚未納入策略對照回測（{ev_v['note']}）")

    # 說明文字全部來自策略表（services/strategies.py），不再散落
    st.caption(f"📋 {strat_bar_note(sdef, {'health_bar': health_bar, 'pe_bar': pe_bar})}"
               f"　｜　排序依據：{sdef['sort_desc']}")

    # ── 分數門檻實證：幾分以上才值得買 ────────────────────────────────────────
    _note = threshold_note(20)
    if _note:
        _note60 = threshold_note(60)
        st.info(f"🎯 **分數門檻實證**（依分數分桶而非排名，持有1個月）：{_note}"
                + (f"\n\n持有 3 個月：{_note60}" if _note60 else "")
                + "\n\n→ 分數越高越好（不是「達標就好」），且**抱越久超額越大**。")

    # One shared scan serves all strategies (switching re-ranks the same results
    # with no rescan). Only 漲停動能 uses a different universe, so it caches apart.
    # Scoring always uses the standard 2-year basis (services/analysis.SCORING_PERIOD),
    # so the cache key no longer depends on a display period — only on the universe.
    # 快取鍵刻意**只看掃描範圍**，不含策略、週期或流動性門檻：
    #   · 換策略 = 對同一批結果重新排序，不需重抓
    #   · 調流動性滑桿 = 記憶體過濾（掃描一律以最寬門檻下載）
    #   · 漲停動能 = 全市場模式下這些股本來就掃過了，只需標記，不必另掃
    # 先前把 min_turnover 與 include_limit_up 併進鍵裡，導致這三種操作都會整批重抓。
    uni_tag = "full" if full_market else ("poplu" if include_limit_up else "pop")
    cache_key    = f"smart_{uni_tag}"
    last_run_key = f"smart_time_{uni_tag}"

    col_btn, col_time = st.columns([1, 3])
    with col_btn:
        run_btn = st.button("🔄 重新掃描", type="primary")
    with col_time:
        if last_run_key in st.session_state:
            last_t = st.session_state[last_run_key]
            n = st.session_state.get(cache_key + "_scanned") or \
                len(st.session_state.get(cache_key, []))
            mins = (datetime.datetime.now() - last_t).total_seconds() / 60
            st.caption(
                f"✅ 已快取 {n} 檔（{last_t.strftime('%H:%M:%S')}，{mins:.0f} 分鐘前）　"
                "**切換策略不會重抓**（只重新排序）；**調流動性門檻也不會重抓**"
                "（掃描一律評分到最寬門檻，門檻在記憶體過濾）。"
                "歷史資料另有硬碟快取，重啟後仍在。"
            )
        else:
            st.caption("尚未掃描。掃過一次後，切換策略與調整門檻都不需要重抓資料。")

    render_forward_log_box()

    # ── Full-market scan: analyse EVERY liquid listed stock, then deep-enrich ──
    if full_market and run_btn:
        prog = st.progress(0.0, text="下載全市場歷史資料...")
        status = st.empty()

        def _cb(done, total):
            prog.progress(min(0.45, 0.45 * done / max(total, 1)),
                          text=f"下載全市場歷史資料 {done}/{total}")

        status.markdown("📥 **第 1 階段**：批次下載全上市股票 2 年日線並計算指標…")
        rows, _snap, _frames = scan_universe(
            min_turnover=min_turnover_yi * 1e8, progress_cb=_cb)
        if not rows:
            prog.empty(); status.empty()
            st.error("全市場掃描失敗（證交所或 Yahoo 資料暫時不可用），請稍後再試或改用熱門股池。")
            return

        # Shortlist on the signals that actually vary in the bulk pass
        prelim_key = sdef["prelim_key"]
        # 體質分現在全市場都算得出來（批次財報），所以不必為了體質門檻多深度分析。
        # 深度分析補的是新聞情緒與目標價，那兩項才是真的只能逐檔抓。
        n_enrich = min(int(top_n) * 2 + 6, 40)   # ~5s per deep analysis
        # 初篩鍵與該策略的排序鍵同源（見 services/strategies.py 的說明），
        # 否則深度分析補的會是另一批股票，畫面最前面那幾檔反而沒有新聞與目標價。
        # 缺值排最後，不要讓 None 進到比較裡。
        shortlist = sorted(
            rows,
            key=lambda r: (r.get(prelim_key) if r.get(prelim_key) is not None
                           else float("-inf")),
            reverse=True)[:n_enrich]

        status.markdown(
            f"🔬 **第 2 階段**：已完整分析 **{len(rows)}** 檔上市股，"
            f"為前 **{len(shortlist)}** 名補齊新聞情緒、催化劑與詳細財報…"
        )
        enriched, seen = [], set()
        for i, r in enumerate(shortlist):
            sid = r["stock_id"]
            status.markdown(f"🔬 深度分析 **{sid} {r['company_name']}** ({i+1}/{len(shortlist)})")
            full = _analyze_one_stock(sid, skip_news=skip_news,
                                      raw_df=_frames.get(sid))
            enriched.append(full if full else r)
            seen.add(sid)
            prog.progress(0.45 + 0.55 * (i + 1) / len(shortlist))

        # ⚠️ 快取**全部** rows，不是只留深度分析過的那 ~40 檔。
        # 先前只存 enriched，但 shortlist 是用「當下策略」的初篩鍵挑的，
        # 於是快取宣稱「換策略只重新排序」其實是假的：換到別的策略時，
        # 它只能在別人挑剩的 40 檔裡選。漲停動能因此永遠 0 檔——
        # 漲停股幾乎不會出現在趨勢分的前 40 名裡。
        # 做法：以全市場 rows 為底，把深度分析結果疊上去（保留掃描時算的
        # 橫斷面趨勢分，因為那是跟當日全市場比出來的，比單檔對照分布更準）。
        by_id = {r["stock_id"]: r for r in rows}
        for full in enriched:
            if not full or not full.get("stock_id"):
                continue
            base = by_id.get(full["stock_id"], {})
            merged = {**base, **full}
            # ⚠️ 這幾個欄位**掃描算得比較準**，不能讓深度分析的預設值蓋掉。
            #    連日漲停是掃描用同一份 2 年日線算的（全上市櫃涵蓋）；
            #    `_analyze_one_stock` 在全市場路徑收到的 limit_up_info 是 None，
            #    於是回傳 is_limit_up=False / max_streak=0 / last_days_ago=0。
            #    `{**base, **full}` 會讓那組預設值蓋掉真值 →
            #    ① 前 N 名（正好就是被深度分析的那批）在「漲停動能」全部消失；
            #    ② last_days_ago=0 的意思是「今日漲停」，比缺值更糟。
            for k in ("trend_score", "trend_pcts", "exchange", "turnover",
                      "is_limit_up", "max_streak", "trailing_streak",
                      "last_days_ago"):
                if base.get(k) is not None:
                    merged[k] = base[k]
            merged["enriched"] = True
            # base 帶著 `preliminary: True`，而 full 沒有這個鍵，
            # `{**base, **full}` 會原封不動留著它 → 深度分析過的列也被當成粗掃。
            merged["preliminary"] = False
            by_id[full["stock_id"]] = merged
        results_all = list(by_id.values())

        # 全市場的連日漲停在掃描時就用同一份日線算好了
        # （services/limit_up.streaks_from_closes），這裡只補「今日確認漲停」：
        # yfinance 的日線落後當日盤中，證交所／櫃買的今日清單才是 ground truth，
        # 而且只有它有當日漲幅與正確的交易所別。
        try:
            _lu_today = get_limit_up_stocks(top_n=30)
        except Exception:
            _lu_today = []
        merge_today_limit_up(results_all, _lu_today)

        # 向前紀錄（第 10 步）：用協定固定的條件記下這一輪掃描的前 10 名，之後拿真的走勢評估。
        # 記的是掃描那一輪（還沒深度分析），與 `python3 forward_log.py record` 同一份程式；
        # 寫不進去只警告，不影響選股頁。
        try:
            _fwd_rows = merge_today_limit_up([dict(r) for r in rows], _lu_today)
            _fwd_adj = (get_market_regime() or {}).get("threshold_adj", 0)
            forward_record_quietly(_fwd_rows, forward_data_date(_frames), source="app",
                                   regime_adj=_fwd_adj)
        except Exception:
            pass

        prog.empty(); status.empty()
        st.session_state[cache_key] = results_all
        st.session_state[cache_key + "_scanned"] = len(rows)
        st.session_state[last_run_key] = datetime.datetime.now()

    # Run analysis if needed
    if (not full_market) and run_btn:

        # ── Build analysis pool ───────────────────────────────────────────────
        # Base pool: predefined popular stocks
        pool = [{"stock_id": sid, "name": nm, "limit_up_info": None}
                for sid, nm in POPULAR_STOCKS.items()]
        base_ids = set(POPULAR_STOCKS.keys())

        # Optional: limit-up supplement
        limit_up_map = {}   # stock_id → limit_up_info dict
        if include_limit_up:
            with st.spinner("抓取今日漲停股清單..."):
                lu_stocks = get_limit_up_stocks(top_n=30)
            if lu_stocks:
                added = 0
                multi_day = sum(1 for s in lu_stocks if s.get("max_streak", 1) >= 2)
                for lu in lu_stocks:
                    sid = lu["stock_id"]
                    if sid not in base_ids:
                        pool.append({"stock_id": sid, "name": lu["name"],
                                     "limit_up_info": lu})
                        base_ids.add(sid)
                        added += 1
                    limit_up_map[sid] = lu   # also mark base-pool stocks that hit limit-up
                max_s_top = max((s.get("max_streak", 1) for s in lu_stocks), default=1)
                st.info(
                    f"🔥 連日漲停動能偵測：共 {len(lu_stocks)} 支有近期漲停紀錄，"
                    f"其中 **{multi_day} 支為連續2天以上**（最長連續 {max_s_top} 天）。"
                    f"新增 {added} 支到分析池。"
                )
            else:
                st.warning("目前無法偵測到連日漲停股（可能是 API 暫時不可用，或市場尚未收盤）")

        # ── Run analysis ──────────────────────────────────────────────────────
        results = []
        progress = st.progress(0.0, text="準備掃描...")
        status = st.empty()
        total = len(pool)

        for i, item in enumerate(pool):
            sid = item["stock_id"]
            name = item["name"] or sid
            lu_info = item["limit_up_info"] or limit_up_map.get(sid)
            status.markdown(
                f"⏳ 分析中 **{sid} {name}** {'🔥' if lu_info else ''} ({i+1}/{total})"
            )
            r = _analyze_one_stock(sid, limit_up_info=lu_info, skip_news=skip_news)
            if r:
                results.append(r)
            progress.progress((i + 1) / total, text=f"{sid} {name} 完成")

        progress.empty()
        status.empty()
        results.sort(key=lambda x: x["total_score"], reverse=True)
        st.session_state[cache_key] = results
        st.session_state[last_run_key] = datetime.datetime.now()

    results = st.session_state.get(cache_key, [])
    _had_cache = bool(results)
    # ── 流動性門檻：在**記憶體**過濾，不重掃 ──────────────────────────────────
    # 掃描一律評分到最寬門檻（services/universe.scan_universe），使用者選的門檻
    # 在這裡套用。先前門檻是在掃描迴圈裡就套用的，於是掃完之後拖滑桿完全沒反應
    # ——畫面卻寫著「調整門檻不會重抓，只重新排序」。
    scanned_total = len(results)
    otc_in_scan = sum(1 for r in results if r.get("exchange") == "TPEX")
    if full_market and results:
        _bar_to = min_turnover_yi * 1e8
        results = universe_view_filter(results, _bar_to, exclude_otc)
        st.session_state[cache_key + "_liq"] = _bar_to
        st.session_state[cache_key + "_exotc"] = exclude_otc
    if not results and _had_cache:
        st.warning(
            "目前的篩選條件把所有股票都濾掉了"
            + (f"（流動性門檻 {min_turnover_yi} 億" if full_market else "（")
            + ("、且已排除上櫃" if exclude_otc else "")
            + "）。放寬門檻即可，**不需要重新掃描**。"
        )
        return
    if not results:
        st.info(
            "👆 **請按上方「🔄 重新掃描」開始分析**"
            + ("（全市場模式約需 3–5 分鐘）" if full_market else "（熱門股池約需 1–2 分鐘）")
            + "。掃描結果會保留，切換策略或持有週期都**不會重跑**。"
        )
        # 實證資料是靜態參考，尚未掃描時也該看得到
        render_evidence_table()
        return

    # Combined ("攻守兼備") score = geometric mean of momentum & potential — needs
    # BOTH to be decent (a mooned or a weak stock is naturally pulled down).
    for r in results:
        pt = (r.get("potential") or {}).get("total", 0)
        r["combined_score"] = int(round((max(r["total_score"], 0) * max(pt, 0)) ** 0.5))

    # ── Strategy-specific ranking + filtering (over the shared scan) ───────────
    # Each strategy's bar is intrinsic to the strategy (no separate checkboxes).
    buy_bar = total_buy_threshold(get_market_regime().get("threshold_adj", 0))

    # 篩選＋排序完全由策略表決定（services/strategies.py），
    # 不再有一長串 if-elif —— 新增策略只要在表裡加一筆。
    view = strat_select(sdef, results, {"buy_bar": buy_bar, "horizon_key": horizon_key,
                                        "trend_bar": TREND_BUY_BAR,
                                        "health_bar": health_bar,
                                        "pe_bar": pe_bar})

    # ── Summary strip (always shows both lenses) ──────────────────────────────
    buy_ct     = sum(1 for r in results if r["total_score"] >= buy_bar)
    lu_ct      = sum(1 for r in results if r.get("is_limit_up"))
    scanned = st.session_state.get(cache_key + "_scanned")
    cols_m = st.columns(4)
    with cols_m[0]:
        if scanned:
            st.metric("符合篩選條件", len(results),
                      f"共分析 {scanned} 檔"
                      + ("・已排除上櫃" if exclude_otc else ""))
        else:
            st.metric("掃描股票數", len(results), "熱門股池")
    with cols_m[1]:
        _enr = sum(1 for r in results if r.get("enriched"))
        st.metric(f"綜合評分達買進線（≥{buy_bar}）", buy_ct,
                  f"/{len(results)} 檔" + (f"（{_enr} 檔深度分析）" if _enr else ""))
    with cols_m[2]:
        # 先前這格是「潛伏股（題材未漲）」，數的是已移除的 potential.qualifies。
        # 改放連日漲停：掃描現在逐檔算全市場（services/limit_up.streaks_from_closes），
        # 這個數字才真的有涵蓋率；`lu_ct` 本來就算好了卻沒人用。
        st.metric("連日漲停", lu_ct, "支")
    with cols_m[3]:
        _extra = "、".join(x for x in (("體質" if health_bar else None),
                                       ("估值" if pe_bar is not None else None)) if x)
        st.metric("符合此策略", len(view), f"含{_extra}門檻" if _extra else "支")
    if scanned:
        st.caption(
            f"🌏 本次**完整分析了 {scanned} 檔上市櫃股**（技術／量價／低基期／融資／估值／風報比 逐檔實算），"
            f"其中 **{len(results)} 檔**符合目前的篩選條件"
            f"（流動性 ≥ {min_turnover_yi} 億"
            + (f"、排除上櫃 {otc_in_scan} 檔" if exclude_otc else "") + "）；"
            f"並對初篩最前的 {sum(1 for r in results if r.get('enriched'))} 檔補齊新聞與詳細財報。"
            f"**全部結果都留在快取裡**，所以換策略或調門檻都是在完整股池裡重選，"
            f"不是在別的策略挑剩的名單裡挑。"
        )

    if not view and pe_bar is not None:
        _withpe = [r for r in results if r.get("pe_rel_pct") is not None]
        _pass_p = sum(1 for r in _withpe if r["pe_rel_pct"] <= pe_bar)
        st.warning(
            f"加上「{_pe_label}」之後選不出標的。"
            f"本次掃描有 **{len(_withpe)} 檔**算得出相對同業本益比"
            f"（其餘是虧損股或同業檔數不足），其中 {_pass_p} 檔達門檻，"
            "但都不符合本策略的其他條件。\n\n"
            "把門檻放寬或改選別的策略即可，**不需要重新掃描**。"
        )
        return
    if not view and health_bar:
        _withfin = [r for r in results if r.get("has_financials")]
        _pass_h = sum(1 for r in _withfin if r.get("fund_score", 0) >= health_bar)
        st.warning(
            f"加上「{_health_label}」之後選不出標的。"
            f"本次掃描有 **{len(_withfin)} 檔**取得財報，其中 {_pass_h} 檔體質達標，"
            "但都不符合本策略的其他條件。\n\n"
            "把門檻調低或改選別的策略即可，**不需要重新掃描**。"
        )
        return
    if not view:
        if strategy == "contrarian":
            st.warning("目前股池中沒有『低基期且潛力分達標』的個股（多頭時本來就稀少），"
                       "找不到標的是正常的。")
        elif strategy == "limitup":
            st.warning("目前偵測不到近期連日漲停的個股（可能 API 暫時不可用，或市場尚未收盤）。")
        else:
            st.warning(f"目前沒有符合這個策略條件的個股（大盤為「{regime.get('label','')}」）。"
                       "可以把加選的門檻調鬆，或改看其他策略；各策略的實證見下方對照表。")
        return

    display = view[:top_n]

    metric_of = sdef["metric"]
    # 圖表標題＝排序依據的白話名稱（去掉 markdown 粗體與括號說明）
    metric_name = sdef["sort_desc"].replace("**", "").split("（")[0]

    st.markdown("---")
    st.markdown(f"### 依「{strat_label}」排序 — 前 {len(display)} 名")

    # Score distribution chart (of the strategy's primary metric)
    if len(display) > 0:
        # 顏色一律用策略自己的顏色。先前 `color: None` 的策略（漲停動能）
        # 會退回用每一列的 `r["color"]`——那是**綜合評分**的動作顏色，
        # 但長條的高度是**趨勢結構分**。高度講一件事、顏色講另一件事。
        primary_color = sdef["color"] or "#ef5350"
        bar_colors = [primary_color] * len(display)
        fig_bar = go.Figure()
        fig_bar.add_trace(go.Bar(
            x=[f"{r['stock_id']}<br>{r['company_name']}" for r in display],
            y=[metric_of(r) for r in display],
            marker_color=bar_colors,
            text=[f"{metric_of(r)}" for r in display],
            textposition="outside",
            textfont=dict(color="#fafafa"),
        ))
        # ⚠️ y 軸是**趨勢結構分**，參考線一律用 TREND_BUY_BAR。
        #    先前畫的是綜合評分量表的 58／68／48：圖上寫「買進線 58」但策略
        #    實際門檻是趨勢分 50，而且低於 50 的早就被濾掉，「觀望線 48」
        #    永遠不會有點落在它下面——三條線全是舊量表的殘留。
        if strategy in ("trend", "sectorhot", "limitup"):
            fig_bar.add_hline(y=TREND_BUY_BAR, line_dash="dot", line_color="#a9e34b",
                              annotation_text=f"買進線 {TREND_BUY_BAR:.0f}",
                              annotation_position="right")
            _edge_rows = ev_trend_rows(60)
            # 從最高一格往下，連續顯著為正的那一段的起點（第 8 步以前固定畫最高一格、寫「優勢集中」）
            _edge_lo = None
            for _r in reversed(_edge_rows or []):
                if _r["excess"] > 0 and _r.get("significant"):
                    _edge_lo = _r["lo"]
                else:
                    break
            if _edge_lo is not None:
                fig_bar.add_hline(y=_edge_lo, line_dash="dot", line_color="#4caf50",
                                  annotation_text=f"以上各格顯著為正 {_edge_lo:.0f}+",
                                  annotation_position="right")
        fig_bar.update_layout(
            height=300, title=dict(text=metric_name, font=dict(size=13, color="#aaa")),
            plot_bgcolor="#0e1117", paper_bgcolor="#0e1117",
            font=dict(color="#fafafa"),
            yaxis=dict(range=[0, 105], showgrid=True, gridcolor="rgba(255,255,255,0.06)"),
            xaxis=dict(showgrid=False),
            margin=dict(l=10, r=120, t=30, b=10),
            showlegend=False,
        )
        st.plotly_chart(fig_bar, use_container_width=True)

    # ── 資金分配（第 9 步：依波動調整做成選項，畫面寫明實測分不出高下）────────
    # 只影響呈現，不進 cache_key。比例的算法與回測引擎同一個實作（technical.inv_vol_weights）。
    if len(display) > 0:
        _sizing = st.radio(
            "資金分配", ["每檔一樣多", "依波動調整"], index=0, horizontal=True,
            key="smart_sizing",
            help="依波動調整：近 60 個交易日漲跌幅度越大的股票買越少。實測結果見下方說明。")
        if _sizing == "依波動調整":
            _w = inv_vol_weights({r["stock_id"]: r.get("vol60") for r in display})
            _no_vol = [r["stock_id"] for r in display if not r.get("vol60")]
            st.dataframe(pd.DataFrame([{
                "名次": i, "代號": r["stock_id"], "名稱": r["company_name"],
                "近60日每日波動": (f"{r['vol60'] * 100:.1f}%" if r.get("vol60") else "算不出"),
                "建議比例": f"{_w[r['stock_id']] * 100:.1f}%",
            } for i, r in enumerate(display, 1)]), hide_index=True, use_container_width=True)
            if _no_vol:
                st.caption(f"{'、'.join(_no_vol)} 交易天數不夠、算不出波動，給其他股票的中位數比例。")
        else:
            st.caption(f"每檔各 {100 / len(display):.1f}%（共 {len(display)} 檔）。")
        st.caption(sizing_note())

    # Unified dual-score cards
    for rank, r in enumerate(display, 1):
        _render_smart_card(rank, r, strategy, horizon_key)

    st.markdown("---")
    if strategy == "contrarian":
        _c = ev_strategy_stats("contrarian", 60)
        _cr = ev_regime_model("潛力潛伏", "bull")
        st.caption("⚠️ 逆勢潛伏本質是「還沒漲」，可能長期沉潛或題材落空。"
                   + (f" 同場回測：持有3個月超額 {_c['excess']:+.2f}%"
                      f"（t={_c['t']:+.2f}、贏大盤 {_c['beat_rate']:.0f}%）。" if _c else "")
                   + (f" 同家族舊模型「潛力潛伏」在回測裡的多頭期（{_cr['periods']} 期）平均超額 "
                      f"{_cr['excess_return']:+.2f}%（只是分組平均，沒有檢定）。" if _cr else ""))
    elif strategy == "lowpe":
        _lp = ev_strategy_stats("lowpe", 60)
        _lp1 = ev_strategy_stats("lowpe", 20)
        _lw = ev_strategy_wf("lowpe", 60)
        # 「顯著」由校準門檻決定（strategy_stats 已補上），不要寫死在文字裡
        _lp_parts = []
        for _d, _lab in ((_lp1, "1個月"), (_lp, "3個月")):
            if _d:
                _tag = ("顯著" if _d.get("significant") else
                        f"未達門檻 ±{_d['t_crit']:.2f}" if _d.get("t_crit") else "未檢定")
                _lp_parts.append(f"持有{_lab}超額 {_d['excess']:+.2f}%（t={_d['t']:+.2f}，{_tag}）")
        _lp_neg = all(_d["excess"] <= 0 for _d in (_lp1, _lp) if _d)
        st.caption(("⚠️ 回測顯示**相對同業便宜贏不了大盤**" if _lp_neg and (_lp1 or _lp)
                    else "回測：相對同業便宜")
                   + (f"（{'、'.join(_lp_parts)}）" if _lp_parts else "")
                   + ((f"，而且**不穩定**（前後半段變號）：走查前半 {_lw['first_half']:+.2f}%、"
                       f"後半 {_lw['second_half']:+.2f}%"
                       if _lw["first_half"] * _lw["second_half"] < 0 else
                       f"；走查前半 {_lw['first_half']:+.2f}%、後半 {_lw['second_half']:+.2f}%（前後同向）")
                      if _lw and _lw.get("first_half") is not None and _lw.get("second_half") is not None
                      else "")
                   + "。低本益比多半反映衰退預期而非便宜。此頁供你自行研判，不是推薦。")
    elif strategy == "limitup":
        st.caption("⚠️ 漲停股波動極大、籌碼凌亂，追高風險高。請務必參考卡片上的風報比與停損幅度，嚴格控管部位。")
    else:
        st.caption("⚠️ 評分模型為量化指標的加權組合，不代表投資建議。請結合個人判斷與風險承受能力做決策。")

    with st.expander("🏅 五個策略哪個強？（同一次回測，直接比較）", expanded=False):
        st.markdown(strategy_table(60))
        st.markdown("\n**持有 1 個月的排名不一樣：**\n")
        st.markdown(strategy_table(20))
        _flips = []
        for _k, _ in ev_strategy_ranking(60):
            _w = ev_strategy_wf(_k, 60)
            if _w and _w.get("first_half") is not None and _w.get("second_half") is not None \
                    and _w["first_half"] * _w["second_half"] < 0:
                _flips.append(f"{STRAT_LABELS[[s['key'] for s in STRATEGIES].index(_k)]}"
                              f"（前半 {_w['first_half']:+.2f}%、後半 {_w['second_half']:+.2f}%）")
        st.caption("⚠️ 走查前後半段變號（⚠️翻盤）代表該策略不穩定，全期平均會掩蓋這件事。"
                   + ("持有3個月變號的：" + "、".join(_flips) + "。" if _flips
                      else "目前五個策略持有3個月的前後半段都同向。"))
        # 做法與限制一定要跟數字放在一起。使用者問過「真的有嚴格驗證過去
        # 時間點嗎」——在那之前這裡只有好看的超額報酬，沒有任何一句話說
        # t 是在重疊視窗上算的、或股票池只含今天還在上市的公司。
        st.markdown("---")
        st.markdown("##### 這些數字是怎麼來的、哪裡不能盡信")
        st.markdown(backtest_method_note(60))
        _no = nonoverlap_note(strategy, 60)
        if _no:
            st.caption(f"本策略的{_no}")

    with st.expander("📖 卡片上這些分數各自代表什麼？哪個能當選股指標？", expanded=False):
        st.markdown(score_legend())
        st.markdown("---")
        st.markdown("### 🩺 體質分怎麼算的")
        st.markdown(health_explainer())

    # ── 題材/族群輪動 ─────────────────────────────────────────────────────────
    render_sector_view(results)

    # ── Stored backtest evidence (all models) ─────────────────────────────────
    render_evidence_table()

    # ── Strategy backtest ─────────────────────────────────────────────────────
    render_strategy_backtest(strategy, strat_label, horizon_key, horizon_label,
                             include_limit_up, top_n, buy_bar)


# ─── 題材／族群輪動 ───────────────────────────────────────────────────────────

def render_sector_view(results):
    """哪些族群正在發動，以及族群內的個股分布。"""
    if not results:
        return
    st.markdown("---")
    with st.expander("🏭 題材族群輪動：哪個族群正在發動？", expanded=False):
        sectors = analyse_sectors(results, min_members=3)
        if not sectors:
            st.info("掃描檔數不足以做族群分析（每個族群至少需 3 檔）。建議用全市場掃描。")
            return

        st.caption(
            "族群動能＝該族群成員近 60 日報酬的**中位數**（用中位數避免被單一飆股拉高）；"
            "廣度＝族群內上漲家數比率。依證交所／櫃買官方「產業別」分類。"
        )
        _st_sec = ev_strategy_stats("sectorhot", 60)
        _st_tr = ev_strategy_stats("trend", 60)
        if _st_sec and _st_tr:
            # 比較兩個策略要看同一批日期的配對檢定，不是兩個平均誰高
            _pv = _st_sec.get("paired_vs_trend") or {}
            _worse = bool(_pv.get("significant")) and (_pv.get("mean_diff") or 0) < 0
            if _pv.get("mean_diff") is not None:
                _pv_txt = (f"同一批日期逐期相減平均 {_pv['mean_diff']:+.2f}%（p={_pv['p_value']:.2f}），"
                           + ("差異顯著。" if _pv.get("significant") else "**與 0 無法區分**。"))
            else:
                _pv_txt = "（這份實證檔還沒有配對檢定，差異是否顯著未知。）"
            st.warning(
                ("⚠️ **族群濾網是扣分的**" if _worse else
                 "⚠️ **族群濾網沒有加分（已修正先前的結論）**")
                + f"——同一次回測裡，"
                f"「前5強族群＋趨勢分」持有3個月超額 **{_st_sec['excess']:+.2f}%**"
                f"（t={_st_sec['t']:+.2f}），什麼濾網都不加的趨勢結構分 "
                f"**{_st_tr['excess']:+.2f}%**（t={_st_tr['t']:+.2f}）；{_pv_txt}\n\n"
                "先前那句「優於預設策略」是**跨不同次回測**比出來的，"
                "而本專案自己量過跨 run 全距（0.6~0.76%）大於模型間差異，那種比較無效。"
                + ("拿族群動能當**過濾條件**會把好股票一起砍掉。" if _worse else
                   "族群動能當**過濾條件**沒有證據會更好。")
            )
        _lag = ev_stats_model("強勢族群落後股", 20)
        _lag3 = ev_stats_model("強勢族群落後股", 60)
        _ctrl = ev_stats_model("弱勢族群落後股(對照)", 20)
        if _lag:
            # 結論看校準過的顯著性：第 8 步以前不論數字一律寫「⛔ 補漲是錯覺」，
            # 但官方資料重跑後落後股是 1 個月約 0%、3 個月小幅為負，都不顯著。
            _lags = [d for d in (_lag, _lag3) if d]
            _lag_neg = any(d.get("significant") and d["excess_return"] < 0 for d in _lags)
            _lag_pos = any(d.get("significant") and d["excess_return"] > 0 for d in _lags)
            _lag_body = (
                f"（{ev_run_desc()}）「強勢族群裡還沒跟上的落後股」"
                f"1個月超額 **{_lag['excess_return']:+.2f}%**（t={_lag['t_stat']:+.2f}）"
                + (f"、3個月 **{_lag3['excess_return']:+.2f}%**（t={_lag3['t_stat']:+.2f}）" if _lag3 else "")
                + f"，贏基準率 {_lag.get('beat_benchmark_rate', 0):.0f}%"
                + (f"；對照組「弱勢族群的落後股」1個月 {_ctrl['excess_return']:+.2f}%"
                   f"（t={_ctrl['t_stat']:+.2f}）" if _ctrl else "")
                + "。")
            if _lag_neg:
                st.error("⛔ **但「補漲」是錯覺**——" + _lag_body
                         + "**族群強不代表落後股會補漲**，落後通常有它落後的理由。")
            elif _lag_pos:
                st.success("✅ **落後股顯著補漲**——" + _lag_body)
            else:
                st.warning("🟡 **沒有證據支持「補漲」**——" + _lag_body
                           + "落後股的 1 個月與 3 個月都沒有達到統計顯著：族群強不代表落後股會補漲。")

        rows_html = []
        for i, s in enumerate(sectors[:14], 1):
            mc = "#f03e3e" if s["mom"] > 0 else "#2f9e44"
            bc = "#4caf50" if s["breadth"] >= 60 else "#ff9800" if s["breadth"] >= 40 else "#f44336"
            hot = "🔥" if i <= 5 else ""
            ml = f"{s['median_trend']:.0f}" if s["median_trend"] is not None else "—"
            rows_html.append(
                f"<tr style='border-bottom:1px solid #2d3548;'>"
                f"<td style='padding:6px 10px;'>{i} {hot}</td>"
                f"<td style='padding:6px 10px;font-weight:700;'>{s['name']}</td>"
                f"<td style='padding:6px 10px;'>{s['n']}</td>"
                f"<td style='padding:6px 10px;color:{mc};font-weight:800;'>{s['mom']:+.1f}%</td>"
                f"<td style='padding:6px 10px;color:{bc};'>{s['breadth']:.0f}%</td>"
                f"<td style='padding:6px 10px;'>{ml}</td></tr>"
            )
        st.markdown(f"""
<div style="overflow-x:auto;">
<table style="width:100%;border-collapse:collapse;font-size:13px;background:#161b26;border-radius:8px;">
  <thead><tr style="background:#1e2130;color:#b0bec5;font-size:12px;">
    <th style="padding:8px 10px;text-align:left;">排名</th>
    <th style="padding:8px 10px;text-align:left;">族群</th>
    <th style="padding:8px 10px;text-align:left;">檔數</th>
    <th style="padding:8px 10px;text-align:left;">60日動能(中位)</th>
    <th style="padding:8px 10px;text-align:left;">上漲廣度</th>
    <th style="padding:8px 10px;text-align:left;">趨勢分(中位)</th>
  </tr></thead><tbody>{''.join(rows_html)}</tbody></table></div>""",
                    unsafe_allow_html=True)

        # 前 5 強族群裡，趨勢結構分最高的個股。
        # ⚠️ 這裡原本排序用 `horizon["long"]`（離散長線分），與 `sectorhot`
        #    策略自己用的 `_trend()` 不是同一個指標——同一頁的兩份名單會不一致；
        #    而且深度分析過的 row 沒有那個鍵，只會拿到 0 分而全部墊底。
        st.markdown("#### 🔥 前 5 強族群中，趨勢結構分最高的個股")
        st.caption("兩種做法裡較合理的是這一種：族群動能＋個股也強，而**非**挑落後股"
                   "（但它沒有贏過不加族群濾網的趨勢分，見上方）。"
                   "排序與『強勢族群＋趨勢分』策略用的是同一個分數。")
        hot_ids = {s["name"] for s in sectors[:5]}
        ind = get_industry_map()
        picks = []
        for r in results:
            meta = ind.get(r.get("stock_id"))
            if meta and meta["name"] in hot_ids:
                lg = r.get("trend_score")
                if lg is None:
                    continue
                picks.append((lg, meta["name"], r))
        picks.sort(key=lambda x: -x[0])
        if picks:
            for lg, sec, r in picks[:10]:
                p = r.get("potential") or {}
                pe = r.get("pe_ratio")
                st.markdown(
                    f"- **{r['stock_id']} {r['company_name']}**"
                    f"　`{sec}`　趨勢分 **{lg:.0f}**"
                    f"　52週位階 {p.get('position_pct', 0):.0f}%"
                    + (f"　本益比 {pe:.1f}" if pe else "")
                )
        else:
            st.info("目前掃描結果中沒有屬於前 5 強族群的個股。")


# ─── Stored backtest evidence ─────────────────────────────────────────────────

def render_evidence_table():
    """Show the persisted multi-period backtest so strategy choice is informed."""
    meta = ev_meta()
    if not meta:
        return
    st.markdown("---")
    with st.expander(f"📚 各模型歷史實證（{ev_run_desc() or '—'}）", expanded=False):
        # 做法與限制取「這張表讀的 run」自己的欄位；整份檔案的 meta 是最後一次執行寫的，
        # 可能是另一個 run（第 8 步以前表是 main_3y、做法卻印 official_2005 的「每 1 交易日」）
        st.caption(f"**方法**：{ev_run_method()}　**樣本**：{meta.get('universe', '')}")
        st.info(
            "🔑 **關鍵在「超額報酬」而非「報酬」**——多頭時什麼都在漲，只有超額報酬"
            "（贏過「隨便買全部」多少）才證明選股排序有價值。t 值要超過**校準門檻**才代表不是運氣"
            "——持有期重疊時，1.96 太寬鬆，誤判率會超過一成；表中標 * 的才過門檻。"
            "這張表同時列了很多模型，挑出最好的那個時，運氣的成分比單看一個模型更大。"
        )
        hold_label = st.radio("持有期間", ["1週", "1個月", "3個月"], index=1,
                              horizontal=True, key="ev_hold")
        hd = {"1週": 5, "1個月": 20, "3個月": 60}[hold_label]
        rows = ev_rows(hd)
        bench = ev_bench(hd)
        if bench is not None:
            st.markdown(f"**基準（買進全部合格股票的等權報酬）：{bench:+.2f}%**")

        html = []
        for r in rows:
            v = ev_verdict(r)
            html.append(
                f"<tr style='border-bottom:1px solid #2d3548;'>"
                f"<td style='padding:6px 10px;font-weight:700;'>{r['name']}</td>"
                f"<td style='padding:6px 10px;'>{r['portfolio_return']:+.2f}%</td>"
                f"<td style='padding:6px 10px;'>{r['net_return']:+.2f}%</td>"
                f"<td style='padding:6px 10px;font-weight:800;color:{v['color']};'>"
                f"{r['excess_return']:+.2f}%</td>"
                f"<td style='padding:6px 10px;'>{r['stock_win_rate']:.1f}%</td>"
                f"<td style='padding:6px 10px;'>{r['beat_benchmark_rate']:.1f}%</td>"
                f"<td style='padding:6px 10px;'>{r['t_stat']:+.2f}"
                f"{'*' if r['significant'] else ''}</td>"
                f"<td style='padding:6px 10px;color:{v['color']};'>{v['icon']} {v['label']}</td>"
                f"</tr>"
            )
        st.markdown(f"""
<div style="overflow-x:auto;">
<table style="width:100%;border-collapse:collapse;font-size:13px;background:#161b26;border-radius:8px;">
  <thead><tr style="background:#1e2130;color:#b0bec5;font-size:12px;">
    <th style="padding:8px 10px;text-align:left;">模型</th>
    <th style="padding:8px 10px;text-align:left;">組合報酬</th>
    <th style="padding:8px 10px;text-align:left;">扣成本後</th>
    <th style="padding:8px 10px;text-align:left;">超額報酬</th>
    <th style="padding:8px 10px;text-align:left;">個股勝率</th>
    <th style="padding:8px 10px;text-align:left;">贏基準率</th>
    <th style="padding:8px 10px;text-align:left;">t值</th>
    <th style="padding:8px 10px;text-align:left;">判定</th>
  </tr></thead>
  <tbody>{''.join(html)}</tbody>
</table></div>""", unsafe_allow_html=True)

        st.markdown("**⚠️ 限制（務必一起看）**")
        for c in ev_run_caveats():
            st.markdown(f"　• {c}")
        st.caption(
            f"未納入驗證的訊號：{meta.get('signals_excluded', '')}"
            + (f"　｜ 重跑指令：`{ev_run_command()}`" if ev_run_command() else "")
        )


# ─── Strategy backtest ────────────────────────────────────────────────────────

def _select_by_strategy(results, strategy, horizon_key, buy_bar, top_n):
    """Apply the same ranking/filtering the live screener uses (共用同一份條件)。"""
    sdef = get_strategy(strategy)
    if sdef:
        for r in results:
            pt = (r.get("potential") or {}).get("total", 0)
            r["combined_score"] = int(round((max(r.get("total_score", 0), 0) * max(pt, 0)) ** 0.5))
        return strat_select(sdef, results,
                            {"buy_bar": buy_bar, "horizon_key": horizon_key,
                             "trend_bar": TREND_BUY_BAR})[:top_n]
    # 策略表是唯一來源；找不到策略就明講，不要退回一份會與它不一致的舊邏輯
    raise KeyError(f"未知策略 {strategy}（請在 services/strategies.py 定義）")


def render_strategy_backtest(strategy, strat_label, horizon_key, horizon_label,
                             include_limit_up, top_n, buy_bar):
    st.markdown("---")
    with st.expander("🔍 策略回測 — 這套選股邏輯到底準不準？", expanded=False):
        st.caption(
            "回到過去某一天跑同一套選股，看**當時選出的前 N 名**後來實際漲跌，"
            "並和「大盤」及「全池平均」比較。關鍵指標是 **選股超額報酬 = 前N名平均 − 全池平均**"
            "——若接近 0，代表排序其實沒帶來價值。"
        )
        st.warning(
            "⚠️ **前視偏誤（look-ahead bias）誠實揭露**：技術面、量價、融資、大盤環境皆能"
            "還原到基準日；但**基本面與新聞情緒因免費資料源限制，用的仍是『現在』的數值**。"
            "因此含基本面／消息成分的策略（尤其中長線）結果會偏樂觀。"
            "選『極短線／短線』週期時技術面佔比最高，結果最接近真實。"
        )

        today = datetime.date.today()
        bc1, bc2, bc3 = st.columns([1.2, 1, 1])
        with bc1:
            bt_date = st.date_input(
                "回測基準日", value=today - datetime.timedelta(days=90),
                min_value=today - datetime.timedelta(days=730),
                max_value=today - datetime.timedelta(days=7),
                key="bt_date",
            )
        with bc2:
            hold_days = st.selectbox(
                "持有天數（交易日）", FWD_HORIZONS, index=2, key="bt_hold",
                format_func=lambda d: f"{d} 日" + {5: "（約1週）", 10: "（約2週）",
                                                   20: "（約1個月）", 60: "（約3個月）"}[d],
            )
        with bc3:
            st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
            run_bt = st.button("▶️ 執行回測", type="primary", key="bt_run")

        bt_key = f"bt_{bt_date}_lu{int(include_limit_up)}"
        if run_bt:
            pool = [{"stock_id": sid, "name": nm, "limit_up_info": None}
                    for sid, nm in POPULAR_STOCKS.items()]
            results = []
            prog = st.progress(0.0, text="回測掃描中...")
            status = st.empty()
            for i, item in enumerate(pool):
                sid = item["stock_id"]
                status.markdown(f"⏳ 還原 **{sid} {item['name']}** 於 {bt_date} 的狀態 "
                                f"({i + 1}/{len(pool)})")
                r = _analyze_one_stock(sid, limit_up_info=None, as_of_date=bt_date)
                if r and r.get("fwd"):
                    results.append(r)
                prog.progress((i + 1) / len(pool))
            prog.empty(); status.empty()
            st.session_state[bt_key] = results

        results = st.session_state.get(bt_key)
        if not results:
            st.info("設定基準日與持有天數後，點「執行回測」。")
            return

        picks = _select_by_strategy([dict(r) for r in results], strategy,
                                    horizon_key, buy_bar, top_n)
        if not picks:
            st.warning(f"以「{strat_label}」在 {bt_date} 當天選不出任何標的（門檻未達）。"
                       "可換策略或換基準日再試。")
            return

        def fwd(r):
            return (r.get("fwd") or {}).get(hold_days)

        picked = [fwd(r) for r in picks if fwd(r) is not None]
        allp = [fwd(r) for r in results if fwd(r) is not None]
        if not picked or not allp:
            st.warning(f"基準日距今不足 {hold_days} 個交易日，無法驗證該持有期間。請選更早的日期。")
            return

        avg_pick = sum(picked) / len(picked)
        avg_all = sum(allp) / len(allp)
        wins = sum(1 for x in picked if x > 0)
        win_rate = wins / len(picked) * 100
        edge = avg_pick - avg_all
        bench = get_index_forward_return(bt_date.strftime("%Y-%m-%d"), hold_days)
        bench_ret = bench.get("ret")

        m1, m2, m3, m4, m5 = st.columns(5)
        with m1:
            st.metric("前N名平均報酬", f"{avg_pick:+.2f}%")
        with m2:
            st.metric("全池平均報酬", f"{avg_all:+.2f}%")
        with m3:
            st.metric("選股超額報酬", f"{edge:+.2f}%",
                      "排序有效" if edge > 0.5 else "排序無明顯優勢" if edge > -0.5 else "排序反效果")
        with m4:
            st.metric("上漲比率", f"{win_rate:.0f}%", f"{wins}/{len(picked)} 檔")
        with m5:
            st.metric("大盤同期", f"{bench_ret:+.2f}%" if bench_ret is not None else "N/A",
                      f"超越 {avg_pick - bench_ret:+.2f}%" if bench_ret is not None else None)

        verdict_color = "#4caf50" if edge > 0.5 else "#ff9800" if edge > -0.5 else "#f44336"
        st.markdown(f"""
<div style="background:#161b26;border-left:4px solid {verdict_color};border-radius:6px;
            padding:10px 14px;margin:8px 0;">
  <span style="color:{verdict_color};font-weight:700;">結論</span>
  <span style="color:#cfd8dc;font-size:13px;">
    以「{strat_label}／{horizon_label}」在 {bt_date} 選出 {len(picks)} 檔，持有 {hold_days} 個交易日，
    平均 {avg_pick:+.2f}%，全池平均 {avg_all:+.2f}%，
    <b>選股超額報酬 {edge:+.2f}%</b>
    {f'；同期大盤 {bench_ret:+.2f}%' if bench_ret is not None else ''}。
  </span>
</div>""", unsafe_allow_html=True)

        rows = []
        for i, r in enumerate(picks, 1):
            f = fwd(r)
            if f is None:
                continue
            c = "#4caf50" if f >= 0 else "#f44336"
            rows.append(
                f"<tr style='border-bottom:1px solid #2d3548;'>"
                f"<td style='padding:6px 10px;'>{i}</td>"
                f"<td style='padding:6px 10px;font-weight:700;'>{r['stock_id']} {r['company_name']}</td>"
                f"<td style='padding:6px 10px;'>{r['total_score']}</td>"
                f"<td style='padding:6px 10px;'>{(r.get('potential') or {}).get('total', 0)}</td>"
                f"<td style='padding:6px 10px;color:{c};font-weight:800;'>{f:+.2f}%</td>"
                f"<td style='padding:6px 10px;color:{'#4caf50' if f > avg_all else '#f44336'};'>"
                f"{f - avg_all:+.2f}%</td></tr>"
            )
        st.markdown(f"""
<div style="overflow-x:auto;">
<table style="width:100%;border-collapse:collapse;font-size:13px;background:#161b26;border-radius:8px;">
  <thead><tr style="background:#1e2130;color:#b0bec5;font-size:12px;">
    <th style="padding:8px 10px;text-align:left;">#</th>
    <th style="padding:8px 10px;text-align:left;">股票</th>
    <th style="padding:8px 10px;text-align:left;">當時綜合</th>
    <th style="padding:8px 10px;text-align:left;">當時潛力</th>
    <th style="padding:8px 10px;text-align:left;">持有{hold_days}日報酬</th>
    <th style="padding:8px 10px;text-align:left;">相對全池</th>
  </tr></thead>
  <tbody>{''.join(rows)}</tbody>
</table></div>""", unsafe_allow_html=True)
        st.caption(
            "⚠️ 單一時點的回測樣本極小，結果受個股與當時盤勢影響很大，"
            "**不足以證明策略長期有效**。建議多換幾個基準日與持有天數交叉驗證。"
        )


# ─── Smart-screener unified card ──────────────────────────────────────────────

def _render_smart_card(rank, r, strategy, horizon_key=None):
    p = r.get("potential") or {}
    # ⚠️ 刻意不取 r["color"] / r["icon"] / r["action"]：那三個都是**綜合評分**
    #    推導出來的買賣動作，卡片上已改由 health_cell 顯示體質等級。
    current = r["current_price"]; chg = r["change_pct"]
    chg_color = "#f03e3e" if chg >= 0 else "#2f9e44"
    # ⚠️ 全市場掃描只對初篩最前的數十檔補齊新聞與目標價，其餘幾百檔的
    #    消息面是**佔位的中性 50**、目標價根本還沒算。這和已經修掉的
    #    `has_financials` 是同一類問題：50 不能同時代表「中性」與「沒抓」，
    #    否則使用者看不出該不該信這個數字，而綜合評分裡有 15% 新聞 + 15% 目標價。
    prelim = bool(r.get("preliminary"))
    upside = r.get("upside_pct")
    up_color = "#78909c" if prelim else ("#4caf50" if (upside or 0) >= 0 else "#f44336")
    upside_str = ("尚未計算" if prelim
                  else (f"{upside:+.1f}%" if upside is not None else "N/A"))
    pos = p.get("position_pct")
    pos_val = pos if pos is not None else 50
    r60 = p.get("r60")
    r60_str = f"近60日 {r60:+.0f}%" if r60 is not None else ""
    pot_total = p.get("total", 0)
    comb = r.get("combined_score", 0)
    t_w = r["tech_score"]; f_w = r["fund_score"]; n_w = r["news_score"]
    # 消息面只有「真的抓過新聞」才顯示數字。兩種沒抓的情況都要擋：
    #   · preliminary —— 還沒輪到它做深度分析
    #   · has_news=False —— 使用者勾了「略過新聞分析」（現在是預設開啟）
    no_news = prelim or not r.get("has_news", True)
    n_str = "—" if no_news else str(n_w)
    n_bar = 0.0 if no_news else n_w * 1.2
    prelim_badge = ("<span title='新聞情緒與目標價只對初篩最前的數十檔逐檔補齊。"
                    "這一檔的消息面是佔位的中性 50、目標價尚未計算，"
                    "所以綜合評分只是半成品——趨勢結構分不含這兩項，不受影響。' "
                    "style='font-size:11px;background:#263238;color:#90a4ae;"
                    "border:1px solid #37474f;border-radius:4px;padding:1px 6px;"
                    "margin-left:6px;white-space:nowrap;'>◷ 未深度分析</span>"
                    ) if prelim else ""
    news_badge = ("<span title='你勾選了「略過新聞分析」，所以消息面是佔位的中性 50、"
                  "沒有實際抓新聞。綜合評分裡有 15% 是消息面，因此那個數字只是半成品；"
                  "趨勢結構分不含新聞，排序不受影響。' "
                  "style='font-size:11px;background:#263238;color:#90a4ae;"
                  "border:1px solid #37474f;border-radius:4px;padding:1px 6px;"
                  "margin-left:6px;white-space:nowrap;'>◷ 未抓新聞</span>"
                  ) if (no_news and not prelim) else ""
    rank_emoji = ["🥇", "🥈", "🥉"][rank - 1] if rank <= 3 else f"#{rank}"

    # Limit-up badge
    lu_badge = ""
    if r.get("is_limit_up"):
        exch = r.get("exchange", "TWSE")
        max_streak = r.get("max_streak", 0)
        last_ago = r.get("last_days_ago", 0)
        streak_label = f"{'🔥' * min(max_streak, 5)} 連{max_streak}日" if max_streak >= 2 else "🔥 漲停"
        when_label = {0: "今日", 1: "昨日"}.get(last_ago, f"{last_ago}日前" if last_ago <= 3 else "近期")
        lu_pct = r.get("limit_up_pct")
        pct_str = f" +{lu_pct:.1f}%" if lu_pct else ""
        lu_badge = (f"<span style='font-size:11px;background:#7f1d1d;color:#fca5a5;border-radius:4px;"
                    f"padding:2px 6px;margin-left:6px;white-space:nowrap;'>{streak_label} ({when_label}{pct_str}) · {exch}</span>")

    # Margin badge
    margin_badge = ""
    m_usage = r.get("margin_usage"); m_level = r.get("margin_level")
    if m_usage is not None and m_level in ("elevated", "high"):
        mb_color = "#f44336" if m_level == "high" else "#ff9800"
        margin_badge = (f"<span style='font-size:11px;background:#3a2410;color:{mb_color};"
                        f"border:1px solid {mb_color};border-radius:4px;padding:1px 6px;"
                        f"margin-left:6px;white-space:nowrap;'>💳 融資 {m_usage:.0f}%</span>")

    # 三個分數，排序用的那個加框加 ★。**每一格都自己帶用途說明**，
    # 不要再出現「大數字旁邊一個孤零零的動作詞」——先前綜合評分的動作詞
    # （建議出場／偏多買進）緊貼在趨勢分右邊，數字卻在更右邊，
    # 使用者只看得到「趨勢 99 ★」配「⛔ 建議出場」，無從判斷該信哪個。
    cell_momentum = trend_cell(r.get("trend_score"),
                               primary=strategy in ("trend", "sectorhot", "limitup"))
    cell_sleeper  = potential_cell(pot_total, primary=(strategy == "contrarian"))
    cell_balanced = health_cell(r.get("fund_score"),
                                has_financials=bool(r.get("has_financials")),
                                total_score=r["total_score"])
    # 兩個分數差 15 分以上就直接解釋，不讓使用者自己猜
    diverge_html = divergence_note(r.get("trend_score"), r.get("fund_score"),
                                   bool(r.get("has_financials")))

    # 本益比（共用元件，三頁一致）
    pe_html = pe_badge(r.get("pe_ratio"), r.get("dividend_yield"),
                       highlight=(strategy == "lowpe"), stock_id=r.get("stock_id"))

    # 四格週期分數（共用元件）
    horizon_html = horizon_cells(r.get("horizon"), selected_key=horizon_key)
    # 風報比（共用元件）。先前上面另有一整段自己拼 HTML 的版本，
    # 算完立刻被這一行覆蓋掉——死碼，而且改了那份不會有任何效果。
    rr_html = rr_cell(r.get("rr"), r.get("stop_pct"), r.get("atr_pct"))

    card_border = "border:2px solid #7f1d1d;" if r.get("is_limit_up") else "border:1px solid #2d3548;"

    with st.container():
        st.markdown(f"""
<div class="stock-row" style="{card_border}">
  <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap;">
    <div style="min-width:46px;text-align:center;">
      <div style="font-size:22px;">{rank_emoji}</div>
    </div>
    <div style="min-width:150px;">
      <div style="font-size:17px;font-weight:900;">{r['stock_id']}
        <span style="font-size:13px;font-weight:600;color:#ccc;">{r['company_name']}</span></div>
      <div style="font-size:12px;">{overheat_badge(r.get("overheat"))}{lu_badge}{margin_badge}{prelim_badge}{news_badge}</div>
    </div>
    <div style="min-width:78px;">
      <div style="font-size:15px;font-weight:700;">TWD {current:.2f}</div>
      <div style="font-size:12px;color:{chg_color};">{chg:+.2f}%</div>
    </div>
    {cell_momentum}
    {cell_sleeper}
    {cell_balanced}
    <!-- 52w position + target -->
    <div style="min-width:150px;">
      <div style="font-size:11px;color:#90a4ae;">52週位置 {pos_val:.0f}%　<span style="color:#78909c;">{r60_str}</span></div>
      <div style="background:#2d3548;height:8px;border-radius:4px;position:relative;margin:3px 0;">
        <div style="position:absolute;left:{max(0,min(100,pos_val)):.0f}%;top:-2px;transform:translateX(-50%);
                    width:3px;height:12px;background:#7986cb;border-radius:2px;"></div>
      </div>
      <div style="font-size:12px;">目標 <span style="color:{up_color};font-weight:700;">{upside_str}</span></div>
    </div>
    {pe_html}
    {horizon_html}
    {rr_html}
    <!-- tech/fund/news mini -->
    <div style="min-width:120px;font-size:11px;color:#aaa;">
      <div>技 <span style="color:#74c0fc;font-weight:700;">{t_w}</span>
           基 <span style="color:#a9e34b;font-weight:700;">{f_w}</span>
           息 <span style="color:#ffd43b;font-weight:700;">{n_str}</span></div>
      <div style="display:flex;gap:2px;margin-top:3px;">
        <div style="background:#74c0fc;width:{t_w*1.2:.0f}px;height:5px;border-radius:2px;"></div>
        <div style="background:#a9e34b;width:{f_w*1.2:.0f}px;height:5px;border-radius:2px;"></div>
        <div style="background:#ffd43b;width:{n_bar:.0f}px;height:5px;border-radius:2px;"></div>
      </div>
    </div>
  </div>
  {diverge_html}
</div>""", unsafe_allow_html=True)

        # 出場條件 —— 使用者要「排序的同時也建議出場」。
        # 建議「跌破買進線才賣」，另外兩種當參考（第 9 步的產品決定）；
        # 實測站不站得住一律由 portfolio_sim.json 的數字判斷，見 ui.exit_plan。
        _xp = exit_plan(r.get("trend_score"), rank=rank)
        if _xp:
            st.caption(_xp)

        # Strategy-relevant "why" expander
        with st.expander(f"為什麼 {r['stock_id']} {r['company_name']}？", expanded=False):
            summary = p.get("summary", "")
            if summary:
                st.markdown(f"🌱 **潛力面**：{summary}")
            ec1, ec2 = st.columns(2)
            with ec1:
                st.markdown("**📰 話題（不計分，僅供參考）**")
                for x in p.get("buzz_reasons", []) or ["—"]:
                    st.markdown(f"　• {x}")
                st.markdown("**🚀 前瞻（成長）**")
                for x in p.get("prospect_reasons", []) or ["成長數據有限"]:
                    st.markdown(f"　• {x}")
            with ec2:
                st.markdown("**💰 潛力（目標空間）**")
                for x in p.get("upside_reasons", []) or ["目標價資料有限"]:
                    st.markdown(f"　• {x}")
                st.markdown("**🌱 低基期（是否還沒漲）**")
                for x in p.get("low_base_reasons", []) or ["—"]:
                    st.markdown(f"　• {x}")

        if st.button(f"📊 詳細分析 {r['stock_id']} {r['company_name']}",
                     key=f"smart_goto_{r['stock_id']}_{rank}"):
            st.session_state["stock_id"] = r["stock_id"]
            st.session_state["_nav_to"] = "📊 個股分析"
            st.rerun()


# ─── Cross-screen (交叉篩選) ─────────────────────────────────────────────────

def render_cross_screen_page():
    """
    多選策略 → 找出**同時**擠進每個策略前 N 名的股票。

    刻意共用智能選股的掃描快取（`smart_*`），所以不會重抓資料；
    沒掃過就請使用者先去掃一次，而不是在這裡再跑一輪全市場。
    """
    st.title("🔎 交叉篩選")
    st.markdown(
        "選好幾個策略，找出**每一個都排進前 N 名**的股票。"
        "同時被不同邏輯選中的股票，通常是訊號比較一致的。"
    )

    results = None
    for tag in ("full", "poplu", "pop"):
        cached = st.session_state.get(f"smart_{tag}")
        if cached:
            results, uni_tag = cached, tag
            break
    # 套用智能選股頁當下的流動性門檻——不然兩頁都說「沿用同一批掃描結果」，
    # 實際上這裡多了幾百檔選股頁根本不會顯示的低流動性股票。
    if results:
        _liq = st.session_state.get(f"smart_{uni_tag}_liq")
        if _liq:
            results = [r for r in results
                       if (r.get("turnover") or 0) >= _liq or r.get("turnover") is None]
        if st.session_state.get(f"smart_{uni_tag}_exotc"):
            results = [r for r in results if r.get("exchange") != "TPEX"]
    if not results:
        st.info("👈 請先到 **🎯 智能選股** 掃描一次（本頁直接沿用那份結果，不會重抓資料）。")
        if st.button("前往智能選股"):
            st.session_state["_nav_to"] = "🎯 智能選股"
            st.rerun()
        return

    st.caption(f"沿用智能選股的掃描結果：**{len(results)} 檔**"
               f"（{'全市場' if uni_tag == 'full' else '熱門股池'}"
               + ("、已排除上櫃"
                  if st.session_state.get(f"smart_{uni_tag}_exotc") else "") + "）。"
               "篩選條件（流動性門檻／排除上櫃）與智能選股頁同步。"
               "要更新資料請回智能選股重新掃描。")

    c1, c2 = st.columns([3, 1])
    with c1:
        picked = st.multiselect(
            "選擇策略（2 個以上才有交叉的意義）",
            options=[s["key"] for s in STRATEGIES],
            format_func=lambda k: next(s["label"] for s in STRATEGIES if s["key"] == k),
            default=["trend", "limitup"],
            key="cross_strats",
        )
    with c2:
        top_n = st.number_input("每個策略取前 N 名", min_value=5, max_value=100,
                                value=20, step=5, key="cross_topn",
                                help="預設前 20 名：交集的實證就是各取前 20 名量的；N 調越大交集越多但訊號越稀。")

    if len(picked) < 2:
        st.warning("請至少選 2 個策略。")
        return

    # 嚴格交集常常是空的（策略彼此重疊度本來就低），所以讓使用者自己決定
    # 「至少命中幾個」——K = 策略數 就是嚴格交集，K 調低則放寬成「多數共識」。
    # ⚠️ 只選 2 個策略時 K 只能是 2，此時不能畫滑桿：Streamlit 的 slider
    #    要求 min_value < max_value，min==max 會直接拋錯讓整頁掛掉。
    if len(picked) == 2:
        min_hits = 2
        st.caption("選了 2 個策略，門檻固定為「兩個都命中」。"
                   "多選幾個策略就能調整「至少命中幾個」。")
    else:
        min_hits = st.slider(
            "至少命中幾個策略", min_value=2, max_value=len(picked),
            value=len(picked), key="cross_minhits",
            help="等於策略數＝嚴格交集；調低就是「多數共識」。"
                 "交集越嚴格標的越少；有沒有因此更準請看下方那張表——"
                 "它跨次回測會變號，不要當成定論。",
        )

    # 標題刻意中性：交集到底較好較差會**跨次回測變號**，結論由 cross_evidence()
    # 從實證檔生成，標題不要先替它下判斷。
    with st.expander("⚠️ 先看這個：交集到底有沒有比單押更好", expanded=True):
        _ce = cross_evidence(picked, 60)
        if _ce:
            st.markdown(_ce)
        else:
            st.markdown("（這些組合尚未納入交集回測）")

    buy_bar = total_buy_threshold(get_market_regime().get("threshold_adj", 0))
    # 體質門檻與流動性／排除上櫃一樣，沿用智能選股頁當下的設定，
    # 否則兩頁都宣稱「同一批結果、同一套條件」卻不是同一套。
    _hb = st.session_state.get("smart_health_bar")
    _pb = st.session_state.get("smart_pe_bar")
    ctx = {"buy_bar": buy_bar, "horizon_key": None, "trend_bar": TREND_BUY_BAR,
           "health_bar": _hb, "pe_bar": _pb}
    if _hb:
        st.caption(f"⚠️ 已沿用智能選股頁的體質門檻（基本面分 ≥ {_hb}）。"
                   "下方各策略的實證數字**不含**這個條件——它無法回測。")
    if _pb is not None:
        st.caption(f"⚠️ 已沿用智能選股頁的估值門檻（本益比相對同業 ≤ {_pb:+.0f}%）。"
                   "下方各策略的實證數字**不含**這個條件；它單獨的影響見選股頁。")

    picks, ranks = {}, {}
    for k in picked:
        sdef = get_strategy(k)
        try:
            sel = strat_select(sdef, results, ctx)[:int(top_n)]
        except Exception:
            sel = []
        picks[k] = [r["stock_id"] for r in sel]
        for i, r in enumerate(sel, 1):
            ranks.setdefault(r["stock_id"], {})[k] = i

    label_of = {s["key"]: s["label"] for s in STRATEGIES}
    cols = st.columns(len(picked))
    for col, k in zip(cols, picked):
        with col:
            st.metric(label_of[k], f"{len(picks[k])} 檔", f"取前 {top_n}")

    by_id = {r["stock_id"]: r for r in results}
    qualified = [(sid, d) for sid, d in ranks.items() if len(d) >= min_hits]

    st.markdown("---")
    if qualified:
        st.success(
            f"✅ **{len(qualified)} 檔命中 ≥{min_hits} 個策略的前 {top_n} 名**"
            + ("（＝全部策略的嚴格交集）" if min_hits == len(picked) else "")
        )
    else:
        st.warning(
            f"沒有股票命中 ≥{min_hits} 個策略的前 {top_n} 名。"
            "可以調低「至少命中幾個」或調高 N——策略彼此重疊度低本來就是常態。"
        )

    # 依「命中幾個」→「趨勢分」排序。未達門檻的也列在後面供參考，
    # 不要在門檻嚴格時只給一片空白。
    rows_sorted = sorted(
        ranks.items(),
        key=lambda kv: (-len(kv[1]),
                        -(by_id.get(kv[0], {}).get("trend_score") or 0)),
    )
    shown = qualified or [(sid, d) for sid, d in rows_sorted if len(d) >= 2] \
        or rows_sorted[:20]

    st.markdown(f"#### 命中結果（{len(shown)} 檔）"
                + ("" if qualified else "　— 未達門檻，以下為命中數最多者供參考"))
    head = ["股票", "命中", "趨勢分"] + [label_of[k] for k in picked] + ["本益比", "警示"]
    lines = ["| " + " | ".join(head) + " |",
             "|" + "|".join(["---"] * len(head)) + "|"]
    for sid, d in shown[:60]:
        r = by_id.get(sid, {})
        ts = r.get("trend_score")
        cells = [f"**{sid}** {r.get('company_name', '')}",
                 f"{len(d)}/{len(picked)}",
                 f"{ts:.0f}" if ts is not None else "—"]
        for k in picked:
            cells.append(f"第 {d[k]} 名" if k in d else "—")
        pe = r.get("pe_ratio")
        cells.append(f"{pe:.1f}" if pe else "—")
        oh = r.get("overheat") or {}
        cells.append(("🔥 " + oh.get("short", "")) if oh else "")
        lines.append("| " + " | ".join(cells) + " |")
    st.markdown("\n".join(lines))

    if len(shown) > 60:
        st.caption(f"（只顯示前 60 筆，共 {len(shown)} 筆）")

    st.markdown("---")
    st.markdown("#### 各策略單獨的實證表現（同一次回測，可直接比）")
    st.markdown(strategy_table(60))
    with st.expander("這些數字是怎麼來的、哪裡不能盡信", expanded=False):
        st.markdown(backtest_method_note(60))


def _below_bar_note(bar):
    """買進線以下各分桶持有 1 個月的超額 —— 從分桶表判斷「全為負」，不寫死。"""
    rows = [r for r in ev_trend_rows(20) if r["hi"] <= bar]
    if not rows:
        return ""
    if all(r["excess"] < 0 for r in rows):
        return f"回測顯示低於 {bar:.0f} 分的各區間，持有1個月的超額報酬全為負。"
    neg = sum(1 for r in rows if r["excess"] < 0)
    return f"回測顯示低於 {bar:.0f} 分的 {len(rows)} 個區間裡，{neg} 個持有1個月的超額報酬為負。"


def _pe_help_evidence():
    """估值門檻選單的說明：「相對同業便宜」在同場回測的名次與超額 —— 從實證檔讀，不寫死。"""
    rank = [k for k, _ in ev_strategy_ranking(60)]
    lp = ev_strategy_stats("lowpe", 60)
    if not lp or "lowpe" not in rank:
        return "實際影響見下方選股頁的說明。"
    return (f"⚠️ 同場回測裡「相對同業便宜」持有3個月超額 {lp['excess']:+.2f}%（t={lp['t']:+.2f}，"
            + ("顯著" if lp.get("significant") else "未達顯著")
            + f"），在 {len(rank)} 個策略裡排第 {rank.index('lowpe') + 1}。"
            "疊在其他策略上的實際影響見下方選股頁的說明。")


# ─── Portfolio (我的持股) ─────────────────────────────────────────────────────

def render_portfolio_page():
    st.title("💼 我的持股")
    st.markdown(
        "把**實際持有的部位**和**系統評分**放在一起看：一眼掌握每檔的排名、評分、"
        "投資建議與未實現損益，並找出「你持有、但系統轉為偏空」的警訊部位。"
    )

    # 預設用趨勢結構分排名：App 的主訊號。它的實證與綜合評分的實證都從實證檔讀
    # （趨勢分＝strategy_comparison.json，官方快照、2005 起每天進場；綜合評分＝backtest_results 的 primary_run），
    # 名次、顯著與否都由數字決定，不寫在標籤上。
    # ⚠️ 這裡以前讀 backtest_results.json 的 "factor_3y" —— 修正前的舊 run，沒有任何腳本會再寫它，
    #    畫面因此一直顯示修正前的 t=2.21（第 8 步移除）。
    ev_total = ev_stats_model("綜合強勢(技術)", hold_days=20)
    _pf_trend_opt, _pf_total_opt = "📈 趨勢結構分", "綜合評分"
    rank_label = st.radio(
        "排名依據",
        [_pf_trend_opt, _pf_total_opt],
        horizontal=True, key="pf_rank_by",
        captions=[
            strategy_caption("trend", 60),
            (f"{ev_total.get('periods', '—')}期回測・持有1個月超額 "
             f"{ev_total['excess_return']:+.2f}%、t={ev_total['t_stat']:+.2f}"
             f"（{'顯著' if ev_total.get('significant') else '不顯著'}）"
             if ev_total else "四面向加權（尚未納入回測）"),
        ],
    )
    rank_by_long = rank_label == _pf_trend_opt
    with st.expander("📖 這些分數與門檻是什麼意思？（實證說明）", expanded=False):
        st.markdown(score_legend())
        with st.expander("🩺 體質分怎麼算的", expanded=False):
            st.markdown(health_explainer())
        st.markdown("""
---
**「趨勢結構分」怎麼算的？**
距季線幅度、MA60vsMA120、季線斜率三項，各自換算成**當日全市場的百分位**再平均。
所以分數本身就是「贏過幾 % 的股票」，80 分＝趨勢強度排在全市場前 20%。

**分數越高真的越好嗎？——這次是真的**
""" + bucket_table(60) + """

**買進線為什麼是 """ + f"{TREND_BUY_BAR:.0f}" + """？**
""" + threshold_note(20) + """
**分數越高、超額越高**（上表；各格是否顯著也在表裡）——這也是為什麼選股頁只取前 10 名，
而不是把所有及格的都列出來。

**「超額報酬」是什麼？為什麼看它而不是報酬率？**
超額報酬 =（這批股票的報酬）−（當天全市場等權平均報酬）。
多頭時什麼都在漲，看絕對報酬會誤以為模型很神；**只有贏過「隨便買」才證明選股有價值**。
上表最後一欄「絕對報酬」連最低分區間都是正的——因為期間本身是多頭。
**這正是必須看超額而非絕對報酬的理由。**

**為什麼建議抱 3 個月？**
""" + _hold_longer_note() + """
而且每次換股都要付 0.585% 的手續費與證交稅，短進短出會被成本吃掉。

⚠️ **限制**：""" + _limits_note() + """
""")

    holdings = load_holdings()

    # ── Add / edit form ───────────────────────────────────────────────────────
    with st.expander("➕ 新增／修改持股", expanded=not holdings):
        f1, f2, f3, f4 = st.columns([1.4, 1, 1, 0.8])
        with f1:
            in_query = st.text_input("股票代碼或中文名稱", placeholder="例如 2330 或 台積電",
                                     key="pf_query")
        with f2:
            in_shares = st.number_input("股數", min_value=0.0, step=1000.0, value=1000.0,
                                        key="pf_shares")
        with f3:
            in_cost = st.number_input("成本價 (TWD)", min_value=0.0, step=1.0, value=0.0,
                                      key="pf_cost")
        with f4:
            st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
            add_btn = st.button("儲存", type="primary", key="pf_add")

        if add_btn:
            res = resolve_query(in_query)
            if not res["matched"]:
                st.error(f"查無「{in_query}」，請確認代碼或名稱。")
            elif in_shares <= 0 or in_cost <= 0:
                st.error("股數與成本價都必須大於 0。")
            else:
                sid = res["stock_id"]
                upsert_holding(sid, display_name(sid), in_shares, in_cost)
                st.success(f"已儲存 {sid} {display_name(sid)}：{in_shares:,.0f} 股 @ {in_cost:,.2f}")
                st.rerun()

    # ── 自選股整合：把「觀察中」和「持有中」放在同一頁 ────────────────────────
    watch = [w for w in load_watchlist()
             if w["stock_id"] not in {h["stock_id"] for h in holdings}]
    if watch:
        with st.expander(f"⭐ 觀察中的自選股（{len(watch)} 檔，尚未持有）", expanded=False):
            st.caption("自選股只是追蹤清單；要納入損益與部位分析，請用下方「轉為持股」。")
            for w in watch:
                wc1, wc2, wc3 = st.columns([3, 1.2, 1])
                with wc1:
                    st.markdown(f"**{w['stock_id']} {w.get('name', '')}**")
                with wc2:
                    if st.button("📊 詳細分析", key=f"wl2_go_{w['stock_id']}"):
                        st.session_state["stock_id"] = w["stock_id"]
                        st.session_state["_nav_to"] = "📊 個股分析"
                        st.rerun()
                with wc3:
                    if st.button("➕ 轉為持股", key=f"wl2_add_{w['stock_id']}"):
                        st.session_state["pf_prefill"] = w["stock_id"]
                        st.rerun()
            pre = st.session_state.get("pf_prefill")
            if pre:
                st.info(f"請在上方「➕ 新增／修改持股」表單輸入 **{pre}** 的股數與成本價。")

    if not holdings:
        st.info("目前沒有持股紀錄。用上方表單新增第一筆吧！")
        return

    # ── Analyse each holding (cached until refresh) ───────────────────────────
    ids = ",".join(sorted(h["stock_id"] for h in holdings))
    cache_key = f"pf_scores_{ids}"
    c1, c2 = st.columns([1, 3])
    with c1:
        refresh = st.button("🔄 重新評分", key="pf_refresh")
    with c2:
        if f"{cache_key}_time" in st.session_state:
            st.caption(f"上次評分：{st.session_state[f'{cache_key}_time'].strftime('%H:%M:%S')}")

    if refresh:
        scores = {}
        prog = st.progress(0.0)
        status = st.empty()
        for i, h in enumerate(holdings):
            sid = h["stock_id"]
            status.markdown(f"⏳ 分析 **{sid} {h.get('name', '')}** ({i + 1}/{len(holdings)})")
            r = _analyze_one_stock(sid)
            if r:
                scores[sid] = r
                update_holding_name(sid, r["company_name"])
            prog.progress((i + 1) / len(holdings))
        prog.empty(); status.empty()
        st.session_state[cache_key] = scores
        # 記錄本次趨勢分，供下次比較「變強還是變弱」
        try:
            th_record({sid: (r or {}).get("trend_score")
                       for sid, r in scores.items()})
        except Exception:
            pass
        st.session_state[f"{cache_key}_time"] = datetime.datetime.now()

    scores = st.session_state.get(cache_key, {})
    if not scores:
        st.info(
            f"👆 **請按「🔄 重新評分」開始分析**（{len(holdings)} 檔約需 "
            f"{max(1, len(holdings) * 5 // 60)}–{len(holdings) * 8 // 60 + 1} 分鐘）。"
            "評分結果會保留，切換排名依據不會重跑。"
        )
        st.markdown("---")
        st.markdown("### 目前持股（尚未評分）")
        for h in holdings:
            st.markdown(f"- **{h['stock_id']} {h.get('name', '')}**　"
                        f"{float(h.get('shares') or 0):,.0f} 股 @ {float(h.get('cost') or 0):,.2f}")
        return

    # ── Build rows ────────────────────────────────────────────────────────────
    rows = []
    for h in holdings:
        sid = h["stock_id"]
        r = scores.get(sid)
        price = r["current_price"] if r else 0.0
        pos = compute_position(h, price)
        rows.append({"h": h, "r": r, "pos": pos})

    def _key_score(r):
        """The score used for ranking — long-horizon by default (evidence-backed)."""
        if not r:
            return -1
        if rank_by_long:
            # 連續趨勢分優先；沒有（舊快取）才退回離散長線分
            t = r.get("trend_score")
            if t is not None:
                return t
            return (r.get("horizon") or {}).get("long", {}).get("score",
                                                                r["total_score"])
        return r["total_score"]

    # 上一次的趨勢分快照——用來顯示每檔是變強還是變弱
    _prev_date, _prev_scores = th_previous()

    rows.sort(key=lambda x: _key_score(x["r"]), reverse=True)
    totals = portfolio_totals([x["pos"] for x in rows])
    # 綜合評分的門檻會隨大盤環境平移，畫線／判讀弱勢部位時要用同一個值
    regime_adj = get_market_regime().get("threshold_adj", 0) or 0

    # ── Portfolio summary ─────────────────────────────────────────────────────
    scored = [x for x in rows if x["r"]]
    avg_score = (sum(_key_score(x["r"]) for x in scored) / len(scored)) if scored else 0
    # Value-weighted score — what your money is actually exposed to
    mv_total = sum(x["pos"]["market_value"] for x in scored) or 1
    w_score = sum(_key_score(x["r"]) * x["pos"]["market_value"] for x in scored) / mv_total
    # 門檻要跟著「排名依據」走：趨勢分用買進線，綜合評分用觀望線。
    # 先前一律寫死 48（綜合評分量表），套在趨勢分上等於用錯尺。
    _weak_bar = (trend_buy_bar() if rank_by_long
                 else total_buy_threshold(regime_adj) - 10)
    weak = [x for x in scored if _key_score(x["r"]) < _weak_bar]

    pnl_color = "#f03e3e" if totals["pnl"] >= 0 else "#2f9e44"
    s1, s2, s3, s4, s5 = st.columns(5)
    with s1:
        st.metric("持股檔數", totals["count"])
    with s2:
        st.metric("總成本", f"{totals['cost_value']:,.0f}")
    with s3:
        st.metric("總市值", f"{totals['market_value']:,.0f}")
    with s4:
        st.metric("未實現損益", f"{totals['pnl']:+,.0f}",
                  f"{totals['pnl_pct']:+.2f}%" if totals["pnl_pct"] is not None else None)
    with s5:
        # 命名要與「排名依據」選單一致：全站的長期分數只有「趨勢結構分」一個
        score_name = "趨勢結構分" if rank_by_long else "綜合評分"
        st.metric(f"持股平均{score_name}", f"{avg_score:.0f}",
                  f"市值加權 {w_score:.0f}")

    # ── 用與選股頁相同的實證門檻判讀（避免兩頁標準不一致造成混亂）──────────────
    pf_thr = trend_buy_bar()
    if rank_by_long:
        below = [x for x in scored if _key_score(x["r"]) < pf_thr]
        above = [x for x in scored if _key_score(x["r"]) >= pf_thr]
        mv_below = sum(x["pos"]["market_value"] for x in below)
        pct_below = mv_below / mv_total * 100 if mv_total else 0
        st.markdown(f"""
<div style="background:#161b26;border-left:4px solid {'#f44336' if pct_below > 50 else '#ff9800' if pct_below > 20 else '#4caf50'};
            border-radius:6px;padding:10px 14px;margin:6px 0;">
  <span style="font-weight:700;">🎯 實證門檻檢視（趨勢結構分 {pf_thr:.0f} 分）</span>
  <span style="color:#cfd8dc;font-size:13px;">
    —— {len(above)} 檔達標、<b>{len(below)} 檔未達標</b>，
    未達標部位佔總市值 <b>{pct_below:.0f}%</b>。
    {_below_bar_note(pf_thr)}
  </span>
</div>""", unsafe_allow_html=True)

        # ── 橋接：未達標的部位 → 目前選股頁有哪些達標標的可替換 ──────────────
        if below:
            cands = []
            for k in list(st.session_state.keys()):
                if k.startswith("smart_") and not k.endswith(("_scanned", "_time")) \
                        and isinstance(st.session_state[k], list):
                    cands = st.session_state[k]
                    break
            held = {x["h"]["stock_id"] for x in rows}
            # ⚠️ 這裡原本讀 `horizon["long"]`（舊的離散長線分）再去比 pf_thr
            #    （趨勢分量表的門檻）——量表不同，等於張冠李戴；更糟的是
            #    深度分析過的那批 row 早就沒有 `horizon["long"]` 了
            #    （horizon_cards 只剩極短／短／中），一律拿到 0 分而被排除，
            #    於是「達標標的」剛好漏掉最該出現的那幾檔。改用趨勢結構分。
            alts = [c for c in cands
                    if c.get("stock_id") not in held
                    and (c.get("trend_score") or 0) >= pf_thr]
            alts.sort(key=lambda c: c.get("trend_score") or 0, reverse=True)
            with st.expander(
                    f"🔄 有 {len(below)} 檔未達標——看看選股頁目前有哪些達標標的？",
                    expanded=False):
                if alts:
                    st.markdown(
                        f"以下是**智能選股掃描結果中、你尚未持有、"
                        f"且趨勢結構分 ≥{pf_thr:.0f}** 的標的："
                    )
                    for c in alts[:8]:
                        lg = c.get("trend_score") or 0
                        pe = c.get("pe_ratio")
                        st.markdown(
                            f"- **{c['stock_id']} {c['company_name']}**　趨勢分 **{lg:.0f}**"
                            f"　綜合 {c.get('total_score', '—')}"
                            + (f"　本益比 {pe:.1f}" if pe else "")
                        )
                    st.caption("⚠️ 這只是「分數比較」，不是換股建議。換股要考慮稅費、"
                               "你的持有成本與稅務狀況，且回測顯示頻繁交易會侵蝕報酬。")
                elif cands:
                    st.info("目前掃描結果中沒有『你未持有且達標』的標的。")
                else:
                    st.info("尚未執行選股掃描。請先到「🎯 智能選股」頁按『重新掃描』，"
                            "再回來這裡就會列出可比較的達標標的。")

    if weak:
        st.warning(
            f"⚠️ **需留意的部位**（{score_name} < {_weak_bar:.0f}）："
            + "、".join(f"{x['h']['stock_id']} {x['r']['company_name']}"
                       f"（{_key_score(x['r'])}分）" for x in weak)
            + " — 建議檢視是否減碼或設好停損。"
        )

    # ── Holdings ranked table ─────────────────────────────────────────────────
    st.markdown("---")
    st.markdown(f"### 📊 持股排名（依{score_name}）")

    for rank, x in enumerate(rows, 1):
        h, r, pos = x["h"], x["r"], x["pos"]
        sid = h["stock_id"]
        name = (r["company_name"] if r else h.get("name", sid))
        rank_emoji = ["🥇", "🥈", "🥉"][rank - 1] if rank <= 3 else f"#{rank}"

        if r:
            # 綜合評分一律走 health_cell（體質等級），不再顯示它推導出來的買賣動作
            # ——與選股頁同一份實作，同一檔股票兩頁講法才會一致。
            total = r["total_score"]
            p = r.get("potential") or {}
            pot = p.get("total", 0)
            rr = r.get("rr")
            stop_pct = r.get("stop_pct")
            price = r["current_price"]
            t_w, f_w, n_w = r["tech_score"], r["fund_score"], r["news_score"]
            hz = r.get("horizon") or {}
            # 共用元件（與選股頁同一份實作）：長線格在依長線分排名時加框
            hz_html = horizon_cells(hz, show_legend=False, min_width=96)
            trend_html = trend_cell(r.get("trend_score"), primary=rank_by_long)
            rr_txt = (f"風報比 <b style='color:#fafafa;'>{rr:.2f}</b>　停損 {abs(stop_pct):.1f}%"
                      if rr is not None and stop_pct is not None else "")
            pe_txt = pe_inline(r.get("pe_ratio"), r.get("dividend_yield"),
                               stock_id=r.get("stock_id"))
            # 實證區間徽章（共用元件）
            # ⚠️ `evidence_badge()` 查的是**趨勢分**的分桶表，必須餵趨勢分。
            #    先前餵的是離散長線分（例：94），於是同一張卡片上「趨勢結構分」
            #    那格顯示 57、右邊徽章卻寫「趨勢分 94 落在 90-100 區間」，
            #    兩個都叫趨勢分卻互相矛盾。個股頁早就修好了，這頁漏掉。
            evid_html = evidence_badge(r.get("trend_score"))
            oh_html = overheat_badge(r.get("overheat"))
            trend_delta = th_delta(sid, r.get("trend_score"), _prev_scores)
            health_html = health_cell(r.get("fund_score"),
                                      has_financials=bool(r.get("has_financials")),
                                      total_score=total)
            pot_html = potential_cell(pot)
            diverge_html = divergence_note(r.get("trend_score"), r.get("fund_score"),
                                           bool(r.get("has_financials")))
        else:
            total, pot = 0, 0
            price, t_w, f_w, n_w = 0, 0, 0, 0
            hz_html, rr_txt, evid_html, pe_txt, oh_html, trend_html = "", "", "", "", "", ""
            health_html = ("<div style='min-width:88px;text-align:center;font-size:11px;"
                           "color:#666;'>尚無評分</div>")
            pot_html = diverge_html = ""
            trend_delta = None

        pl_color = "#f03e3e" if pos["pnl"] >= 0 else "#2f9e44"
        pnl_pct_txt = f"{pos['pnl_pct']:+.2f}%" if pos["pnl_pct"] is not None else "N/A"

        with st.container():
            st.markdown(f"""
<div class="stock-row" style="border:1px solid #2d3548;">
  <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap;">
    <div style="min-width:44px;text-align:center;font-size:20px;">{rank_emoji}</div>
    <div style="min-width:150px;">
      <div style="font-size:17px;font-weight:900;">{sid}
        <span style="font-size:13px;font-weight:600;color:#ccc;">{name}</span></div>
      <div style="font-size:11px;color:#90a4ae;">
        {pos['shares']:,.0f} 股　成本 {pos['cost']:,.2f}</div>
      <div style="margin-top:3px;">{oh_html}</div>
    </div>
    <div style="min-width:96px;">
      <div style="font-size:11px;color:#90a4ae;">現價</div>
      <div style="font-size:16px;font-weight:700;">{price:,.2f}</div>
    </div>
    <div style="min-width:130px;">
      <div style="font-size:11px;color:#90a4ae;">未實現損益</div>
      <div style="font-size:16px;font-weight:800;color:{pl_color};">{pos['pnl']:+,.0f}</div>
      <div style="font-size:12px;color:{pl_color};">{pnl_pct_txt}</div>
    </div>
    <div style="text-align:center;">{trend_html}
      {trend_delta_badge(trend_delta, _prev_date)}</div>
    {health_html}
    {pot_html}
    {hz_html}
    <div style="min-width:120px;font-size:11px;color:#aaa;">
      <div>技 <span style="color:#74c0fc;font-weight:700;">{t_w}</span>
           基 <span style="color:#a9e34b;font-weight:700;">{f_w}</span>
           息 <span style="color:#ffd43b;font-weight:700;">{n_w}</span></div>
      <div style="margin-top:3px;">{rr_txt}</div>
      <div style="margin-top:2px;">{pe_txt}</div>
    </div>
    {evid_html}
  </div>
  {diverge_html}
</div>""", unsafe_allow_html=True)

            # 「為什麼選股頁沒看到這檔？」——用與選股頁完全相同的條件逐條檢核
            if r:
                cands = []
                for k in list(st.session_state.keys()):
                    if k.startswith("smart_") and not k.endswith(("_scanned", "_time")) \
                            and isinstance(st.session_state[k], list):
                        cands = st.session_state[k]
                        break
                if cands:
                    _bb = trend_buy_bar()
                    # ⚠️ `trend_bar` 一定要傳：`_f_trend_bar` 沒收到就會退回
                    #    `scoring.BUY_BAR`，現在剛好同值所以看不出來，但選股頁與
                    #    交叉篩選頁都有傳，哪天買進線變成動態的這頁就會悄悄不一致。
                    _ctx = {"buy_bar": _bb, "horizon_key": None,
                            "trend_bar": TREND_BUY_BAR,
                            "health_bar": st.session_state.get("smart_health_bar"),
                            "pe_bar": st.session_state.get("smart_pe_bar")}
                    with st.expander(f"🔍 {sid} 在各選股策略中的入選情形", expanded=False):
                        st.caption("與智能選股頁**完全相同的條件**逐條檢核，"
                                   "所以這裡的結果一定和選股頁一致。")
                        for sd in STRATEGIES:
                            checks = strat_explain(sd, r, cands, _ctx)
                            passed = all(c["ok"] for c in checks)
                            head = f"{'✅ 入選' if passed else '❌ 未入選'}　**{sd['label']}**"
                            st.markdown(head)
                            for c in checks:
                                st.markdown(
                                    f"　　{'✅' if c['ok'] else '❌'} {c['detail']}")

            b1, b2, b3 = st.columns([1, 1, 4])
            with b1:
                if st.button("📊 詳細分析", key=f"pf_go_{sid}"):
                    st.session_state["stock_id"] = sid
                    st.session_state["_nav_to"] = "📊 個股分析"
                    st.rerun()
            with b2:
                if st.button("🗑 移除", key=f"pf_del_{sid}"):
                    remove_holding(sid)
                    st.session_state.pop(cache_key, None)
                    st.rerun()

    # ── Allocation chart ──────────────────────────────────────────────────────
    if len(rows) > 1 and totals["market_value"] > 0:
        st.markdown("---")
        st.markdown("### 🥧 持股配置與評分分佈")
        ac1, ac2 = st.columns(2)
        with ac1:
            fig_pie = go.Figure(go.Pie(
                labels=[f"{x['h']['stock_id']} {(x['r']['company_name'] if x['r'] else x['h'].get('name',''))}"
                        for x in rows],
                values=[x["pos"]["market_value"] for x in rows],
                hole=0.45, textinfo="label+percent", textfont=dict(size=11),
            ))
            fig_pie.update_layout(
                height=330, paper_bgcolor="#0e1117", plot_bgcolor="#0e1117",
                font=dict(color="#fafafa"), showlegend=False,
                margin=dict(l=10, r=10, t=30, b=10),
                title=dict(text="市值配置", font=dict(size=13, color="#aaa")),
            )
            st.plotly_chart(fig_pie, use_container_width=True)
        with ac2:
            sc = [x for x in rows if x["r"]]
            fig_b = go.Figure(go.Bar(
                x=[f"{x['h']['stock_id']}<br>{x['r']['company_name']}" for x in sc],
                y=[_key_score(x["r"]) for x in sc],
                marker_color=[x["r"]["color"] for x in sc],
                text=[_key_score(x["r"]) for x in sc],
                textposition="outside", textfont=dict(color="#fafafa"),
            ))
            # 參考線必須跟著「圖上畫的是哪個分數」走（先前寫死 58/48）
            _bar = (trend_buy_bar() if rank_by_long
                    else total_buy_threshold(regime_adj))
            fig_b.add_hline(y=_bar, line_dash="dot", line_color="#a9e34b",
                            annotation_text=f"買進線 {_bar:.0f}",
                            annotation_position="right")
            if not rank_by_long:
                fig_b.add_hline(y=_bar - 10, line_dash="dot", line_color="#ff9800",
                                annotation_text=f"觀望線 {_bar - 10:.0f}",
                                annotation_position="right")
            fig_b.update_layout(
                height=330, paper_bgcolor="#0e1117", plot_bgcolor="#0e1117",
                font=dict(color="#fafafa"), showlegend=False,
                yaxis=dict(range=[0, 105], showgrid=True, gridcolor="rgba(255,255,255,0.06)"),
                margin=dict(l=10, r=90, t=30, b=10),
                title=dict(text=f"各持股{score_name}", font=dict(size=13, color="#aaa")),
            )
            st.plotly_chart(fig_b, use_container_width=True)

    st.markdown("---")
    st.caption(
        "💾 持股資料存於專案目錄的 `holdings.json`，可自行備份或編輯。"
        "⚠️ 評分為量化模型輸出，不構成投資建議。"
    )


# ─── Individual Stock Analysis ───────────────────────────────────────────────

# (period→rows now lives in services/analysis.PERIOD_ROWS, shared by both pages)


def render_stock_analysis(stock_id: str, period: str, as_of_date=None):
    today = datetime.date.today()
    is_backtest = as_of_date is not None and as_of_date < today

    # Shared preparation: always uses a long history (2y / 5y in backtest) so
    # MA120 / Vol_MA60 / the true 52-week range are all valid. The 分析期間
    # selector only slices the CHART, never the scoring basis.
    with st.spinner(f"載入 {stock_id} 資料中..."):
        try:
            df, df_full, intraday, has_intraday = prepare_frame(
                stock_id, as_of_date=as_of_date if is_backtest else None
            )
            info = get_ticker_info(stock_id)
            financials = get_financials(stock_id)
        except Exception as e:
            st.error(f"載入資料失敗: {e}")
            return

    if df is None or df.empty:
        st.error(f"找不到股票代碼 {stock_id} 的資料，請確認代碼是否正確。")
        return
    if is_backtest and len(df) < 30:
        st.error(f"基準日 {as_of_date} 之前的資料不足，無法分析，請選擇較近的日期。")
        return

    # Chart-only slice (scoring still uses the full `df`)
    df_display = df.tail(PERIOD_ROWS.get(period, 252))

    company_name = resolve_company_name(stock_id, info)
    if len(company_name) > 20:
        company_name = company_name[:15] + "..."
    if not is_backtest:
        update_watchlist_name(stock_id, company_name)

    if is_backtest:
        st.warning(
            f"🕐 **回測模式** — 以下所有分析（技術、量價、融資、目標價、買賣建議）"
            f"均還原至基準日 **{as_of_date}**（最後交易日 {df.index[-1].date()}）的狀態。"
            "基本面、新聞、分析師目標價因免費資料源限制仍為『目前』數值，僅技術面與價量籌碼為當日還原。"
        )

    current_price = df["Close"].iloc[-1]
    prev_price = df["Close"].iloc[-2] if len(df) > 1 else current_price
    chg = current_price - prev_price
    chg_pct = chg / prev_price * 100 if prev_price else 0
    high_52w = df["High"].rolling(min(252, len(df))).max().iloc[-1]
    low_52w = df["Low"].rolling(min(252, len(df))).min().iloc[-1]
    avg_vol = int(df["Volume"].rolling(20).mean().iloc[-1])

    if is_backtest:
        price_label = f"基準日收盤 ({df.index[-1].date()})"
    else:
        price_label = "現價 (近即時)" if has_intraday else "現價 (日線收盤)"

    col1, col2, col3, col4, col5, col6, col7 = st.columns([2, 1.4, 1.6, 1.4, 1.4, 1.6, 1])
    with col1:
        st.metric("公司", company_name)
    with col2:
        st.metric("股票代碼", stock_id)
    with col3:
        st.metric(price_label, f"{current_price:.2f}", f"{chg:+.2f} ({chg_pct:+.2f}%)")
    with col4:
        st.metric("52週高點", f"{high_52w:.2f}")
    with col5:
        st.metric("52週低點", f"{low_52w:.2f}")
    with col6:
        st.metric("20日均量", f"{avg_vol:,}")
    with col7:
        st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
        if is_in_watchlist(stock_id):
            if st.button("★ 已自選", key="wl_toggle_main", use_container_width=True):
                remove_from_watchlist(stock_id)
                st.rerun()
        else:
            if st.button("☆ 加自選", key="wl_toggle_main", use_container_width=True):
                add_to_watchlist(stock_id, company_name)
                st.rerun()

    if is_backtest:
        st.caption(f"📅 回測基準日：{as_of_date}（顯示該日及以前的資料）")
    elif has_intraday:
        ts_str = intraday["timestamp"].strftime("%H:%M")
        st.caption(f"🔴 報價更新於 {ts_str}（每 60 秒重新整理，資料源 Yahoo Finance，非官方即時盤中報價）")
    else:
        st.caption("📅 目前顯示為最近一個交易日的日線收盤價（非盤中即時）")

    # Quick add/update this stock as a holding
    if not is_backtest:
        existing = get_holding(stock_id)
        exp_label = (f"💼 已持有 {existing['shares']:,.0f} 股 @ {existing['cost']:,.2f}"
                     f"（點此修改）" if existing else "💼 加入我的持股")
        with st.expander(exp_label, expanded=False):
            h1, h2, h3 = st.columns([1, 1, 0.6])
            with h1:
                q_shares = st.number_input(
                    "股數", min_value=0.0, step=1000.0,
                    value=float(existing.get("shares", 1000.0)) if existing else 1000.0,
                    key=f"hq_shares_{stock_id}")
            with h2:
                q_cost = st.number_input(
                    "成本價 (TWD)", min_value=0.0, step=1.0,
                    value=float(existing.get("cost", round(float(current_price), 2)))
                    if existing else round(float(current_price), 2),
                    key=f"hq_cost_{stock_id}")
            with h3:
                st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
                if st.button("儲存", key=f"hq_save_{stock_id}", use_container_width=True):
                    if q_shares > 0 and q_cost > 0:
                        upsert_holding(stock_id, company_name, q_shares, q_cost)
                        st.success(f"已存入持股：{q_shares:,.0f} 股 @ {q_cost:,.2f}")
                    else:
                        st.error("股數與成本價都必須大於 0。")
            if existing and st.button("🗑 從持股移除", key=f"hq_del_{stock_id}"):
                remove_holding(stock_id)
                st.rerun()

    st.markdown("---")

    tab1, tab2, tab3, tab4, tab5 = st.tabs([
        "📊 技術分析",
        "📰 新聞消息",
        "💹 基本面",
        "💰 目標價位",
        "🎯 投資建議",
    ])

    with tab1:
        render_technical_tab(df_display, stock_id, company_name)

    with tab2:
        render_news_tab(stock_id, company_name)

    with tab3:
        render_fundamental_tab(stock_id, info, financials)

    with tab4:
        fundamentals = analyze_fundamentals(info, financials, stock_id)
        render_target_price_tab(df, info, fundamentals, company_name)

    with tab5:
        render_recommendation_tab(
            df, stock_id, info, company_name, financials,
            as_of_date=as_of_date if is_backtest else None,
            df_full=df_full if is_backtest else None,
        )


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    # Process navigation requests BEFORE any widgets are instantiated.
    # Widgets "own" their session_state key once rendered; setting it afterwards
    # raises StreamlitAPIException. Intercepting here (pre-render) is safe.
    nav = st.session_state.pop("_nav_to", None)
    if nav in ("📊 個股分析", "🎯 智能選股", "🔎 交叉篩選", "💼 我的持股"):
        st.session_state["main_page"] = nav

    stock_id, period, page, as_of_date = render_sidebar()

    st.title("📈 台灣股票分析系統")

    if page == "🎯 智能選股":
        render_smart_screener_page()
    elif page == "🔎 交叉篩選":
        render_cross_screen_page()
    elif page == "💼 我的持股":
        render_portfolio_page()
    else:
        render_stock_analysis(stock_id, period, as_of_date)


if __name__ == "__main__":
    main()
