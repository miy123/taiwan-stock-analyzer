"""
新聞事件類型的風險提醒 —— 只講「這類消息要注意什麼」，不給任何數字。

第 9 步的產品決定（使用者，2026-12-22）：這裡原本有每種事件的「股價反應」「營收影響」
「毛利率影響」「反映時間」等範圍（例如重大訂單「宣布後 1–2 週平均 +3%~+8%」），
那些是寫死的「行業慣例」，沒有出處、也不是本專案量的，畫面上雖然標了方向性估算，
看起來仍像有根據的數據。所以數字全部拿掉，只留事件類型與風險提醒。
⚠️ 不要再把數字加回來；要給數字，先在本專案用事件研究量過、從實證檔讀。
"""

IMPACT_TABLE = {
    "tech_breakthrough": {
        "title": "技術突破", "emoji": "🔬", "color": "#7b61ff",
        "risk_note": "量產良率不穩定是最大不確定性；宣布 ≠ 量產",
    },
    "new_order": {
        "title": "重大訂單", "emoji": "📦", "color": "#4caf50",
        "risk_note": "訂單可能被取消或延遲；出貨時間不確定",
    },
    "strategic_partnership": {
        "title": "策略合作", "emoji": "🤝", "color": "#29b6f6",
        "risk_note": "合作深度因案而異；MOU ≠ 正式合約",
    },
    "capacity_expansion": {
        "title": "擴產佈局", "emoji": "🏭", "color": "#26a69a",
        "risk_note": "建廠期間景氣變化、資本支出超支是主要風險",
    },
    "legal_risk": {
        "title": "法律/監管風險", "emoji": "⚖️", "color": "#ef5350",
        "risk_note": "訴訟結果不確定，最壞情境需考量倒閉或停業",
    },
    "competition": {
        "title": "競爭壓力", "emoji": "🥊", "color": "#ff7043",
        "risk_note": "競爭格局可能持續惡化，需追蹤市佔率數據",
    },
    "operational_issue": {
        "title": "營運問題", "emoji": "⚠️", "color": "#ffa726",
        "risk_note": "連鎖供應鏈影響難以預估",
    },
}


def get_catalyst_impact(category_key: str) -> dict:
    """回傳某類新聞的 {title, emoji, color, risk_note}；沒有這一類就回 None。"""
    return IMPACT_TABLE.get(category_key)
