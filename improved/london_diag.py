"""
ロンドン・ブレイクアウト(P2: 損切り=ボックス反対側・1分足)の、負け原因の診断(観察のみ)。

後出しで条件を足して成績を良く見せる前に、「どこで勝ち、どこで負けているか」の内訳を、事実として見る。
 診断する4つの切り口(事前に固定):
  1. 東京ボックス幅別(pips): 20未満 / 20〜35 / 35〜55 / 55以上
  2. 曜日別: 月〜金
  3. ブレイク時間帯別(ロンドン開始からの経過): 0〜60分 / 60〜120分 / 120〜180分 / 180〜240分
  4. ゴトー日 / ゴトー日以外(仲値の需給との重なり)

データと取引は、1分足での厳密検証(london_1min.py)と同じものを使う(FXCM 2012年〜+GMO。重なる日は除外、同じ関数・同じ保存)。
 そのため、全体の成績は、1分足検証のP2と一致する。省メモリ(1日ごとに結果へ縮める)で、結果はRedisにも保存される。
使い方: LONDON_DIAG_DAYS に1以上(最大1100)を設定して起動すると、別スレッドで1回だけ実行する(0なら無効。終わったら0に戻す)。
 FXCMの年数は LONDON_1MIN_FXCM_YEARS(既定12)。LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYSと同時には使えない(メモリのため)。

注意: 区分は合計17個あり、偶然でも、1〜2個は|t|が2を超えやすい。結果を見てから条件を足すと、偶然に合わせすぎる(過剰最適化)。
 絞り込みを採用する場合は、別のデータ(前向き観察など)で検証すること。標準誤差(±)の範囲に収まる差は、偶然と区別できない。
"""

import logging
import statistics
import threading
import time

from improved.jp_calendar import gotobi_days
from improved.london_1min import collect_results
from improved.nakane_compare import stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

WEEKDAY_NAMES = "月火水木金"
BOX_WIDTH_BINS = (("20pips未満", 0.0, 20.0), ("20〜35pips", 20.0, 35.0), ("35〜55pips", 35.0, 55.0), ("55pips以上", 55.0, 1e9))
DELAY_BINS = (("開始0〜60分", 0, 60), ("開始60〜120分", 60, 120), ("開始120〜180分", 120, 180), ("開始180〜240分", 180, 240))


def _collect(fx: dict, gmo: dict) -> list[dict]:
    """P2の1分足の取引に、データの出どころ(FXCM/GMO)を付けて、日付順に並べる。"""
    out = []
    for source, results in (("FXCM", fx), ("GMO", gmo)):
        for day in sorted(results):
            t = results[day].get("p2_1")
            if t is not None:
                out.append({**t, "source": source, "weekday": day.weekday()})
    return sorted(out, key=lambda t: t["day"])


def _fmt_bucket(label: str, rows: list[dict]) -> str:
    if not rows:
        return f"  {label}: n0"
    nets = [r["net"] for r in rows]
    if len(nets) < 2:
        return f"  {label}: n{len(nets)}"
    st = stats(nets)
    se = statistics.stdev(nets) / len(nets) ** 0.5
    stop_rate = sum(1 for r in rows if r["stopped"]) / len(rows) * 100
    fx_nets = [r["net"] for r in rows if r["source"] == "FXCM"]
    gmo_nets = [r["net"] for r in rows if r["source"] == "GMO"]
    fx_str = f"{statistics.mean(fx_nets):+.1f}" if fx_nets else "-"
    gmo_str = f"{statistics.mean(gmo_nets):+.1f}" if gmo_nets else "-"
    return (f"  {label}: {st['mean']:+.1f}±{se:.1f}pips(勝{st['win']:.0f}%,t{st['t']:+.1f},n{st['n']}) "
            f"損切{stop_rate:.0f}% [FXCM {fx_str}/GMO {gmo_str}]")


def build_diag_report(trades: list[dict], fx_days: int, gmo_days: int) -> str:
    if not trades:
        return "P2の取引が0件のため、診断できません。"
    days = [t["day"] for t in trades]
    gotobi = gotobi_days(min(days), max(days))
    st = stats([t["net"] for t in trades])
    stop_all = sum(1 for t in trades if t["stopped"]) / len(trades) * 100
    lines = ["🔍 ロンドン・ブレイクアウト(P2・1分足) 負け原因の診断(観察のみ)",
             f"期間 {min(days)}〜{max(days)} / 営業日 FXCM {fx_days}日・GMO {gmo_days}日",
             f"全体: {st['mean']:+.1f}pips(勝率{st['win']:.0f}%,t{st['t']:+.1f},n{st['n']}) 損切り{stop_all:.0f}%(1分足検証のP2と同じ集計)",
             "表記: 平均±標準誤差pips(勝率,t値,取引数) 損切り率 [出どころ別の平均]", "",
             "【1】東京ボックス幅別"]
    known = [t for t in trades if t.get("box_pips") is not None and t.get("delay_min") is not None]
    if len(known) < len(trades):
        lines.append(f"  ※ボックス幅・経過時間が不明の{len(trades) - len(known)}件は、【1】【3】から除く")
    for label, lo, hi in BOX_WIDTH_BINS:
        lines.append(_fmt_bucket(label, [t for t in known if lo <= t["box_pips"] < hi]))
    lines += ["", "【2】曜日別"]
    for wd in range(5):
        lines.append(_fmt_bucket(f"{WEEKDAY_NAMES[wd]}曜", [t for t in trades if t["weekday"] == wd]))
    lines += ["", "【3】ブレイク時間帯別(ロンドン開始からの経過)"]
    for label, lo, hi in DELAY_BINS:
        lines.append(_fmt_bucket(label, [t for t in known if lo <= t["delay_min"] < hi]))
    lines += ["", "【4】ゴトー日 / ゴトー日以外", _fmt_bucket("ゴトー日", [t for t in trades if t["day"] in gotobi]),
              _fmt_bucket("ゴトー日以外", [t for t in trades if t["day"] not in gotobi]), "",
              "※観察用です。区分は17個あり、偶然でも1〜2個は|t|>2になりやすい。±の範囲に収まる差は、偶然と区別できません。",
              "  結果を見てから条件を足すと、偶然に合わせすぎます。採用するなら、別データ(前向き観察など)で検証してください。"]
    return "\n".join(lines)


def run_london_diag(gmo_days: int, fxcm_years: int = 12):
    started = time.monotonic()
    notify(f"🔍 ロンドン・ブレイクアウト(P2)の負け原因の診断を開始します(GMO直近{gmo_days}日+FXCM {fxcm_years}年ぶん)。約45分かかります(保存があれば短縮)。")
    fx, gmo, notes1, notes2, partial1, partial2 = collect_results(gmo_days, fxcm_years)
    for note in notes1 + notes2:
        logger.info("[LONDON-DIAG] %s", note)
    report = build_diag_report(_collect(fx, gmo), len(fx), len(gmo))
    if partial1 or partial2:
        report += "\n※取得が途中で止まった期間があります: " + " / ".join(n for n in notes1 + notes2 if "途中で停止" in n)
    report += f"\n(所要{time.monotonic() - started:.0f}秒)"
    for line in report.splitlines():
        logger.info("[LONDON-DIAG] %s", line)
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
        run_london_diag(gmo_days, fxcm_years)
    except Exception as exc:
        logger.exception("[LONDON-DIAG] 診断に失敗しました")
        notify(f"ロンドン・ブレイクアウトの診断に失敗しました: {_describe_error(exc)}", level="error")


def run_london_diag_in_background(gmo_days: int, fxcm_years: int = 12):
    threading.Thread(target=_safe_run, args=(gmo_days, fxcm_years), daemon=True, name="london-diag").start()
