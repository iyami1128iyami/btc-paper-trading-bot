"""
別ボックス時間帯(案A: 欧州ボックス→NYブレイク、案B: 広域アジア→ロンドンブレイク)の損益を、「価格の動き」と「コスト」に分けて見る診断(観察のみ)。

背景: 案Aは、EUR/USDで-2.2pips(t-3.5)、GBP/USDで-4.1pips(t-5.4)と、有意なマイナスだった。ただし方向検定のp値が0.52・0.73で、方向をランダムにしても同じくらい負ける
 (方向の読みが逆なのではなく、取引そのもののコストが重い可能性)。案Aの決済は、NY引け(日次のロールオーバー)の時刻で、呼値差が広がると考えられる(未確認)。
 そこで、すでに保存してある取引から、次の2つを分けて出す。新しい戦略は試さない。
  ・価格の動き: 売買の方向に沿った、中値の動き(pips) = 方向×(決済の中値-エントリーの中値)
  ・コスト: 呼値差(入口の半分+出口の半分)+手数料(往復0.4pips)。 平均損益 = 価格の動き - コスト
 案Bは、ロンドン引けで決済する(通常の時間帯)ので、比較の基準にする。

結果の読み方(結果を見る前に固定):
  動きの平均が、有意でない(|t|<2) → 価格の動きには偏りがなく、マイナスはコスト。逆張りは意味がない(ここで終わり)。
  動きの平均が、有意にマイナス(t≤-2) → 価格の動きが、順方向と逆。逆張りの余地があるので、ルールを正しく作り直して、1回だけ検証する。
  動きの平均が、有意にプラス(t≥+2) → 動きは順方向だが、コストで負けている。
 EUR/USDとGBP/USDは動きが似ているので、独立した2つの確認ではない。

使い方: LONDON_ALT_COST=1 で、起動後に1回実行する(終わったら0に戻す)。保存(Redis)があれば数分。なければ、データを取得し直す(約2時間)。
 保存してある期間から、新しい日が増えているぶん、前回の報告より取引数が少し増える。
"""

import logging
import statistics
import threading
import time

from improved.london_alt_box import PAIRS, PLAN_TITLES, collect_fxcm_alt, collect_gmo_alt, _plan_trades
from improved.nakane_compare import API_FEE_PIPS_PER_FILL, stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

FEE = 2 * API_FEE_PIPS_PER_FILL


def _pct(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, int(len(s) * q))] if s else float("nan")


def _decompose(label: str, trades: list[dict]) -> tuple[str, dict | None]:
    """取引のリストを、価格の動きとコストに分ける。戻り値: (1行, 集計)。"""
    if len(trades) < 30:
        return f"  {label}: 取引が少なく判定できません(n{len(trades)})", None
    nets = [t["net"] for t in trades]
    moves = [t["direction"] * t["mid_move"] for t in trades]
    costs = [t["cost"] for t in trades]
    sm, sn = stats(moves), stats(nets)
    spread_part = statistics.mean(costs) - FEE
    line = (f"  {label}: 平均損益{sn['mean']:+.1f} = 価格の動き{sm['mean']:+.1f}(t{sm['t']:+.1f}) - コスト{statistics.mean(costs):.1f}"
            f"(うち呼値差{spread_part:.1f}・手数料{FEE:.1f}。コストの中央値{statistics.median(costs):.1f}・上位10%点{_pct(costs, 0.9):.1f}) n{sn['n']}")
    return line, {"move_t": sm["t"], "move": sm["mean"], "cost": statistics.mean(costs), "net": sn["mean"]}


def _verdict(info: dict | None) -> str:
    if info is None:
        return "判定できません"
    if info["move_t"] <= -2:
        return "価格の動きが、順方向と逆(有意)。逆張りの余地あり(ルールを作り直して1回だけ検証)"
    if info["move_t"] >= 2:
        return "価格の動きは順方向。マイナスはコストが原因"
    return "価格の動きに有意な偏りなし。マイナスはコストが原因(逆張りは意味がない)"


def build_cost_report(per_pair: list[tuple[str, dict, dict]]) -> str:
    """per_pair: [(通貨ペア名, FXCMの結果, GMOの結果)]。"""
    lines = ["🔎 別ボックス時間帯の損益の分解(価格の動き と コスト。観察のみ)",
             "平均損益 = 価格の動き(方向に沿った中値の動き) - コスト(呼値差+手数料0.4pips)"]
    verdicts = []
    for name, fx, gmo in per_pair:
        lines += ["", f"■{name}"]
        for plan in ("A", "B"):
            t_fx, t_gmo = _plan_trades(fx, plan), _plan_trades(gmo, plan)
            lines.append(f" {PLAN_TITLES[plan]}")
            for label, trades in (("合算", t_fx + t_gmo), ("FXCM", t_fx), ("GMO", t_gmo)):
                line, info = _decompose(label, sorted(trades, key=lambda t: t["day"]))
                lines.append(line)
                if label == "合算" and plan == "A":
                    verdicts.append((name, info))
    lines += ["", "■案Aの判定(事前に固定した読み方)"]
    for name, info in verdicts:
        lines.append(f"  {name}: {_verdict(info)}")
    lines += ["※EUR/USDとGBP/USDは動きが似ているので、独立した2つの確認ではありません。",
              "※案Bは、通常の時間帯(ロンドン引け)での決済なので、コストの比較の基準です。"]
    return "\n".join(lines)


def run_alt_cost_diag(gmo_days: int = 1100, fxcm_years: int = 12):
    started = time.monotonic()
    notify("🔎 別ボックス時間帯の損益の分解(価格の動きとコスト)を開始します。保存があれば数分、なければデータを取得し直します(約2時間)。")
    per_pair = []
    for pair in PAIRS:
        fx, notes1, _ = collect_fxcm_alt(pair, fxcm_years)
        gmo, notes2, _ = collect_gmo_alt(pair, gmo_days)
        if gmo:                                                  # GMOと重なるFXCMの日は除く
            for d in [d for d in fx if d >= min(gmo)]:
                del fx[d]
        for note in notes1 + notes2:
            logger.info("[LONDON-ALT-COST] %s", note)
        per_pair.append((pair.label, fx, gmo))
    report = build_cost_report(per_pair) + f"\n(所要{time.monotonic() - started:.0f}秒)"
    for line in report.splitlines():
        logger.info("[LONDON-ALT-COST] %s", line)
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
        run_alt_cost_diag(gmo_days, fxcm_years)
    except Exception as exc:
        logger.exception("[LONDON-ALT-COST] 診断に失敗しました")
        notify(f"別ボックス時間帯の損益の分解に失敗しました: {_describe_error(exc)}", level="error")


def run_alt_cost_diag_in_background(gmo_days: int = 1100, fxcm_years: int = 12):
    threading.Thread(target=_safe_run, args=(gmo_days, fxcm_years), daemon=True, name="london-alt-cost").start()
