"""
ロンドン・ブレイクアウト(P2・1分足)の、負けトレードの挙動の解剖と、3つの早期撤退案の事前シミュレーション(観察のみ)。

【A】負けトレードの指紋: 最大含み益(MFE)の分布 / 15分足の終値がボックス内に戻ったか / エントリー後30分・60分時点の損益別の最終成績。
【B】早期撤退の3案(パラメータは事前に固定。探索はしない):
   案① ボックス内回帰: エントリー後、15分足の終値が東京ボックス内に戻ったら、次の1分足の始値で撤退
   案② 60分停滞: エントリーから60分で、含み益が+3pips未満なら成行で撤退
   案③ 建て値ストップ: 含み益が+10pipsに届いたら、逆指値を建て値へ引き上げる
 基準(元のP2)との「同じ取引での差(対応のある差)」と、その95%信頼区間・FXCM/GMO別を出す(平均どうしを別々に比べない)。

データと取引は、1分足の厳密検証(london_1min.py)と同じもの(同じ関数・保存)。全体の成績は、1分足検証のP2と一致する。
 追加の項目(MFEや案の結果)は、同じ1日の計算の中で出し、保存(Redis)にも入る。使い方: LONDON_ANATOMY_DAYS に1以上(最大1100)を設定する(0なら無効。終わったら0に戻す)。
 FXCMの年数は LONDON_1MIN_FXCM_YEARS。LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYS・LONDON_DIAG_DAYS・LONDON_MULTI_DAYSと同時には使えない(メモリのため)。

注意(重要): これは、すでに見たデータ(ドル円の15年・2,500回)を使った仮説づくりである。ここで良く見える案があっても、採用の根拠にならない。
 採用を検討する最低条件(事前に固定): ①差の95%信頼区間の下限が0より上 ②FXCM期間とGMO期間の両方で差がプラス
 ③まだ使っていない別データ(EUR/USD・GBP/USDの追試。london_multiの結果に同じ案の差が出る)でも差がプラス ④それでも、前向き観察で確かめてから。
 案は3つなので、偶然でも1つは良く見えやすい。【A】の「負けた取引の含み益」は、結果で選んだ集団を見ているため、動きが大きい日ほど高く出る(それ自体は、撤退案の根拠にならない)。
"""

import logging
import statistics
import threading
import time

from improved.london_1min import collect_results
from improved.nakane_compare import bootstrap_ci, stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

SCENARIOS = (("案① ボックス内回帰で撤退", "reentry_net"), ("案② 60分停滞(+3pips未満)で撤退", "timeout_net"), ("案③ +10pipsで建て値ストップ", "be_net"))


def _p2_trades(fx: dict, gmo: dict) -> list[dict]:
    out = []
    for source, results in (("FXCM", fx), ("GMO", gmo)):
        for day in sorted(results):
            t = results[day].get("p2_1")
            if t is not None and t.get("reentry_net") is not None:      # 追加項目がある取引だけ(新しい保存形式)
                out.append({**t, "source": source})
    return sorted(out, key=lambda t: t["day"])


def _mean(values: list[float]) -> str:
    return f"{statistics.mean(values):+.1f}" if values else "-"


def scenario_lines(trades: list[dict], indent: str = "  ") -> list[str]:
    """基準(元のP2)と、3案の比較。差は、同じ取引ごとの(案−基準)で、平均・95%信頼区間・FXCM/GMO別を出す。"""
    if len(trades) < 30:
        return [f"{indent}取引が少なく比較できません"]
    base = [t["net"] for t in trades]
    sb = stats(base)
    lines = [f"{indent}基準(元のP2): {sb['mean']:+.1f}pips(勝{sb['win']:.0f}%,t{sb['t']:+.1f},n{sb['n']})"]
    for label, key in SCENARIOS:
        vals = [t[key] for t in trades]
        diffs = [v - b for v, b in zip(vals, base)]
        st = stats(vals)
        lo, hi = bootstrap_ci(diffs, 3000)
        changed = sum(1 for d in diffs if abs(d) > 1e-9)
        d_fx = [d for d, t in zip(diffs, trades) if t["source"] == "FXCM"]
        d_gmo = [d for d, t in zip(diffs, trades) if t["source"] == "GMO"]
        lines.append(f"{indent}{label}: {st['mean']:+.1f}pips(勝{st['win']:.0f}%,t{st['t']:+.1f}) 基準との差 {statistics.mean(diffs):+.2f}[{lo:+.2f},{hi:+.2f}] "
                     f"(変わった取引{changed}件、差 FXCM {_mean(d_fx)}/GMO {_mean(d_gmo)})")
    return lines


def build_report(trades: list[dict], fx_days: int, gmo_days: int) -> str:
    if not trades:
        return "追加項目のあるP2の取引が0件のため、解剖できません(保存が古い形式の可能性)。"
    losses = [t for t in trades if t["net"] <= 0]
    wins = [t for t in trades if t["net"] > 0]
    rate = lambda rows, thr: (sum(1 for t in rows if t["mfe_pips"] >= thr) / len(rows) * 100) if rows else float("nan")
    med = lambda rows: statistics.median(t["mfe_pips"] for t in rows) if rows else float("nan")

    def split(flag):
        yes = [t["net"] for t in trades if flag(t)]
        no = [t["net"] for t in trades if not flag(t)]
        f = lambda v: f"n{len(v)} 勝率{stats(v)['win']:.0f}% 平均{stats(v)['mean']:+.1f}pips" if len(v) >= 2 else f"n{len(v)}"
        return f(yes), f(no)

    re_y, re_n = split(lambda t: t["reentered_box"])
    n30_y, n30_n = split(lambda t: t["pnl_30m"] <= 0)
    n60_y, n60_n = split(lambda t: t["pnl_60m"] <= 0)
    lines = ["🔬 ロンドン・ブレイクアウト(P2・1分足) 負けトレードの解剖(観察のみ)",
             f"営業日: FXCM {fx_days}日・GMO {gmo_days}日 / 取引n{len(trades)}(勝{len(wins)}・負{len(losses)}。1分足検証のP2と同じ集計)", "",
             "【A】負けトレードの指紋",
             f"  1. 最大含み益(MFE)が、+5pips以上/+10pips以上/+15pips以上だった割合",
             f"     負けた取引(n{len(losses)}): {rate(losses, 5):.0f}% / {rate(losses, 10):.0f}% / {rate(losses, 15):.0f}%(中央値{med(losses):.1f}pips)",
             f"     勝った取引(n{len(wins)}): {rate(wins, 5):.0f}% / {rate(wins, 10):.0f}% / {rate(wins, 15):.0f}%(中央値{med(wins):.1f}pips)",
             "  2. 15分足の終値が、ボックス内に戻ったか(最終成績)",
             f"     戻った: {re_y}", f"     戻らない: {re_n}",
             "  3. エントリー後30分・60分時点の損益(最終成績)",
             f"     30分時点マイナス: {n30_y}", f"     30分時点プラス: {n30_n}",
             f"     60分時点マイナス: {n60_y}", f"     60分時点プラス: {n60_n}", "",
             "【B】早期撤退の3案(同じ取引での、基準との差。平均[95%信頼区間])"] + scenario_lines(trades) + ["",
             "※ドル円のすでに見たデータでの、仮説づくりです。採用の最低条件: 差の信頼区間の下限が0より上/FXCMとGMOの両方で差がプラス/別通貨(EUR/USD・GBP/USD)の追試でも差がプラス。それでも前向き観察で確認してから。",
             "※案は3つで、偶然でも1つは良く見えやすい。負けた取引だけの含み益は、動きの大きい日ほど高く出ます。",
             "※「ボックス内に戻った」は、損切り(ボックスの反対側)に近づいた状態なので、負けと結びつくのは当然で、撤退の根拠にはなりにくい。"]
    return "\n".join(lines)


def run_london_anatomy(gmo_days: int, fxcm_years: int = 12):
    started = time.monotonic()
    notify(f"🔬 ロンドン・ブレイクアウト(P2)の負けトレードの解剖を開始します(GMO直近{gmo_days}日+FXCM {fxcm_years}年ぶん)。約45分かかります(保存があれば短縮)。")
    fx, gmo, notes1, notes2, partial1, partial2 = collect_results(gmo_days, fxcm_years)
    for note in notes1 + notes2:
        logger.info("[LONDON-ANATOMY] %s", note)
    report = build_report(_p2_trades(fx, gmo), len(fx), len(gmo))
    if partial1 or partial2:
        report += "\n※取得が途中で止まった期間があります: " + " / ".join(n for n in notes1 + notes2 if "途中で停止" in n)
    report += f"\n(所要{time.monotonic() - started:.0f}秒)"
    for line in report.splitlines():
        logger.info("[LONDON-ANATOMY] %s", line)
    chunk, chunks = [], []
    for line in report.splitlines():
        if sum(len(x) + 1 for x in chunk) + len(line) > 1500:
            chunks.append("\n".join(chunk))
            chunk = []
        chunk.append(line)
    chunks.append("\n".join(chunk))
    for text in chunks:
        notify(text)
        time.sleep(1.0)


def _safe_run(gmo_days: int, fxcm_years: int):
    try:
        run_london_anatomy(gmo_days, fxcm_years)
    except Exception as exc:
        logger.exception("[LONDON-ANATOMY] 解剖に失敗しました")
        notify(f"ロンドン・ブレイクアウトの負けトレードの解剖に失敗しました: {_describe_error(exc)}", level="error")


def run_london_anatomy_in_background(gmo_days: int, fxcm_years: int = 12):
    threading.Thread(target=_safe_run, args=(gmo_days, fxcm_years), daemon=True, name="london-anatomy").start()
