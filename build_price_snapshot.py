"""
建立價格快照 —— 研究腳本的唯一資料來源（做法與格式見 services/price_snapshot.py）。

    python3 build_price_snapshot.py                    # 上市＋上櫃＋指數，完整歷史
    python3 build_price_snapshot.py --markets listed   # 只建上市
    python3 build_price_snapshot.py --with-margin 5    # 另把近 5 年每個交易日的資券抓進來（很慢）
    python3 build_price_snapshot.py --skip-margin      # 完全不抓資券（離線或趕時間）
    python3 build_price_snapshot.py --check            # 檢查預設那一份（最新的官方快照）有沒有被改過
    python3 build_price_snapshot.py --check --snapshot 20261021-1830
    python3 build_price_snapshot.py --source twse      # 改用證交所官方行情建（含已下市公司，只有上市）

建好之後，所有研究腳本預設讀最新的一份；要重現舊結果就加 --snapshot <id>。
快照放在 .pricesnap/（不進版控），每份約 150 MB，不會覆蓋舊的。

--source twse：先用 fetch_twse_history.py 把證交所的逐日行情與公司行動抓進 .twsecache/（約 8 小時），
再建一份官方快照（id 結尾是 -twse）。它含期間內已下市的公司，修掉 Yahoo 快照的生存者偏誤；
產業分類與上市日期沿用最新一份 Yahoo 快照（--template 指定別份）；資券一樣先把研究網格的日期抓齊。

資券（融資使用率等）只有 backtest_research.py 與 factor_model_research.py 的資券類模型用到。
建立時預設會把那兩支腳本**預設網格**要用的資券日期抓齊（約一兩百次請求，已快取的跳過），
其他網格要用 --with-margin。研究腳本開跑時還會再檢查一次命中率，不足九成就不輸出資券類模型。
"""

import argparse
import sys

from services.price_snapshot import build, build_official, open_snapshot, verify_files


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", default="listed,otc",
                    help="要建的市場，逗號分隔：listed（上市）、otc（上櫃）")
    ap.add_argument("--chunk", type=int, default=100, help="每批下載幾檔")
    ap.add_argument("--allow-missing", action="store_true",
                    help="下載不到的代號超過容許值（max(5 檔, 0.5%%)）時仍然建立")
    ap.add_argument("--with-margin", type=float, default=0.0, metavar="YEARS",
                    help="除了研究網格，再把近 YEARS 年每個交易日的證交所資券抓進來（很慢）")
    ap.add_argument("--skip-margin", action="store_true", help="不抓任何資券")
    ap.add_argument("--check", action="store_true",
                    help="只檢查快照：檔案集合、大小、sha256 與內容雜湊")
    ap.add_argument("--snapshot", default=None, help="搭配 --check：要檢查哪一份（預設：最新的官方快照，沒有才用最新的一份）")
    ap.add_argument("--source", choices=("yahoo", "twse"), default="yahoo",
                    help="yahoo（預設）：即時下載 Yahoo；twse：用 .twsecache/ 的證交所官方行情")
    ap.add_argument("--asof", default=None, help="搭配 --source twse：資料截止日（預設快取裡最後一個有行情的交易日）")
    ap.add_argument("--template", default=None,
                    help="搭配 --source twse：沿用哪一份 Yahoo 快照的產業分類與上市日期（預設最新）。"
                         "--markets／--chunk／--allow-missing 對 --source twse 沒有作用")
    args = ap.parse_args()

    if args.check:
        snap = open_snapshot(args.snapshot, activate=False)
        bad = verify_files(snap)
        print(f"快照 {snap.id}：" + ("完整，沒有被改過" if not bad else f"有問題：{bad}"))
        return 1 if bad else 0

    status = 0
    if args.source == "twse":
        snap = build_official(asof=args.asof, template=args.template, skip_margin=args.skip_margin,
                              margin_years=args.with_margin)
        m = snap.manifest
        v = m["markets"]["listed"]
        adj = v["adjustments"]
        print(f"\n快照 {snap.id}　建立 {m['built_at']}　資料截止 {m['asof']}")
        print(f"  上市：{v['n_with_data']} 檔（其中已下市 {len(v['delisted'])} 檔）、{v['rows']:,} 列")
        print(f"  公司行動：" + "、".join(f"{k} {n}" for k, n in adj["by_kind"].items()))
        print(f"  沒有官方紀錄、從跳動估計的：{len(adj['estimated'])} 筆"
              f"（{adj.get('estimated_by_method')}；清單在 manifest）")
        if v["industry_missing"]:
            status = 2
            print(f"  ⚠️ {len(v['industry_missing'])} 檔查不到產業別：{v['industry_missing'][:20]}"
                  + (" …" if len(v["industry_missing"]) > 20 else ""))
            print("     已下市的用代號前兩碼也對不到時才會列在這裡（price_snapshot.CODE_PREFIX_INDUSTRY），"
                  "這些股票進不了族群策略、算不出相對同業本益比")
        if v["code_split"]["renamed"]:
            print(f"  代號被另一家公司重新使用、已拆成兩檔：{v['code_split']['renamed']}")
        mp = m.get("margin_prefetch", {})
        if mp.get("skipped"):
            print("  資券：略過（--skip-margin）")
        else:
            print(f"  資券預抓：{mp.get('days', 0)} 個交易日，新抓 {mp.get('fetched', 0)}、失敗 {mp.get('failed', 0)}")
        for c in m.get("research_grid_coverage", []):
            print(f"  研究網格 {c['grid']}：{c['dates']} 期，資券命中 {c['mgn_hits']}，估值命中 {c['val_hits']}")
        return status

    markets = tuple(m.strip() for m in args.markets.split(",") if m.strip())
    snap = build(markets=markets, chunk=args.chunk, allow_missing=args.allow_missing,
                 margin_years=args.with_margin, skip_margin=args.skip_margin)
    m = snap.manifest
    print(f"\n快照 {snap.id}　建立 {m['built_at']}　資料截止 {m['asof']}")
    status = 0
    for k, v in m["markets"].items():
        print(f"  {k}: 有資料 {v['n_with_data']}/{v['n_requested']} 檔、{v['rows']:,} 列；"
              f"上市日期 {len(v['listing_date'])} 檔；"
              f"不在大盤日曆的日期 {v['calendar_extra_days']['n']} 個；"
              f"最後一筆早於截止日 {v['behind_asof']['n']} 檔")
        if v["missing"]:
            status = 2
            print(f"    ⚠️ 下載不到 {len(v['missing'])} 檔：{', '.join(v['missing'][:20])}"
                  + (" …" if len(v["missing"]) > 20 else ""))
    if m.get("bench_behind_asof"):
        print(f"  ⚠️ 指數／ETF 最後一筆早於截止日：{', '.join(m['bench_behind_asof'])}")
    hc = m.get("histcache", {})
    print(f"  指數／ETF：{', '.join(m['bench'])}；產業分類 {m['industry']['n']} 筆；"
          f"凍結的快取：" + "、".join(f"{k} {v['n']} 份" for k, v in hc.items()))
    mp = m.get("margin_prefetch", {})
    if mp.get("skipped"):
        print("  資券：略過（--skip-margin）")
    else:
        print(f"  資券預抓：{mp.get('days', 0)} 個交易日，新抓 {mp.get('fetched', 0)}、"
              f"失敗 {mp.get('failed', 0)}")
        if mp.get("days") and mp.get("failed", 0) > 0.1 * mp["days"]:
            status = status or 3
            print("  ⚠️ 資券有一成以上的日期抓不到（多半是證交所限流），過一陣子再建一次")
    for c in m.get("research_grid_coverage", []):
        print(f"  研究網格 {c['grid']}：{c['dates']} 期，資券命中 {c['mgn_hits']}，"
              f"估值命中 {c['val_hits']}")
    return status


if __name__ == "__main__":
    sys.exit(main())
