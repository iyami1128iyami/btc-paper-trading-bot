"""
他の通貨ペア(既定はEUR/USD・GBP/USD。環境変数 LONDON_MULTI_PAIRS で、円クロスのEUR/JPY・GBP/JPY・AUD/JPYなどにも変えられる)での、ロンドン・ブレイクアウト(P2: 損切り=東京ボックス反対側・1分足)の検証(別の通貨ペアでの再現確認)。

目的: ドル円で見えたP2の弱い優位が、同じルールを「別の通貨ペア」に当てても出るかを見る。ルールは、ドル円と完全に同一(結果を見てからの変更はしない)。
 検証するのはP2だけ(1通貨ペアにつき1つの仮説)。事前に決めた5条件も、ドル円と同じ:
  合算t≥2.5 / FXCM期間とGMO期間の両方で平均がプラス / 前半・後半ともプラス / 0.5pips悪化(往復1.0pips)でもプラス / 方向検定p<0.01。

データと計算は、ドル円の1分足検証(london_1min.py)と同じ関数・同じ保存を使う(通貨ペアと1pipsの幅だけを差し替える)。
 FXCMは2012年から数えてLONDON_1MIN_FXCM_YEARS年ぶん(既定12=2012〜2023年)、GMOは直近N日。GMOと重なるFXCMの日は除く。
 結果はRedisに通貨ペアごとに保存される(再実行で短縮)。1日ごとに結果へ縮めるので、メモリは少ない。

読み方(結果を見る前に決めておく):
 - 2通貨とも達成: ドル円の優位を支持する材料(ただしドル円・EUR/USD・GBP/USDは米ドルの共通要因で動くため、完全に独立ではない)。
 - 片方だけ達成: 材料は混在。
 - 達成なし: ドル円のP2は偶然の可能性が高まる。実売買には進まず、前向き観察のみ続ける。
 - 検証は2つ増えるので、片方だけの達成は、偶然でも起こりやすい。

限界: 手数料は、ドル円の前提(1約定あたり0.2pips)をそのまま流用した未確認の仮定。スプレッドはデータ(FXCMの売値・買値/GMOの売値・買値)に含まれる。
 実際の約定のずれは測れない。英国の祝日は除外していない。日本の銀行営業日だけを対象にしている。
 LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYS・LONDON_DIAG_DAYSと同時には使えない(メモリのため)。
"""

import logging
import statistics
import threading
import time

from improved.breakout_compare import direction_permutation_p
from improved.london_1min import EURUSD, GBPUSD, PAIRS_BY_KEY, Pair, _line, _trades, collect_results
from improved.london_loss_anatomy import _p2_trades, scenario_lines
from improved.nakane_compare import API_FEE_PIPS_PER_FILL, bootstrap_ci, stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

PAIRS: tuple[Pair, ...] = (EURUSD, GBPUSD)
MIN_TRADES = 30


def evaluate_trades(t_fx: list[dict], t_gmo: list[dict], fx_label: str = "FXCM", gmo_label: str = "GMO") -> tuple[list[str], bool]:
    """P2の取引リストを、事前に決めた5条件で評価する。戻り値: (行のリスト, 5条件をすべて満たしたか)。"""
    pooled = sorted(t_fx + t_gmo, key=lambda t: t["day"])
    lines = ["  " + _line(fx_label, t_fx), "  " + _line(gmo_label, t_gmo), "  " + _line("合算", pooled)]
    if len(pooled) < MIN_TRADES:
        lines.append("  取引が少なく判定できません")
        return lines, False
    nets = [t["net"] for t in pooled]
    st = stats(nets)
    half = len(nets) // 2
    worse = statistics.mean(x - 1.0 for x in nets)
    p = direction_permutation_p(pooled)
    lo, hi = bootstrap_ci(nets, 3000)
    by_year: dict[int, list[float]] = {}
    for t in pooled:
        by_year.setdefault(t["day"].year, []).append(t["net"])
    lines.append("  年別: " + " ".join(f"{y}:{statistics.mean(v):+.1f}" for y, v in sorted(by_year.items())))
    lines.append(f"  95%信頼区間[{lo:+.1f},{hi:+.1f}] 0.5pips悪化時{worse:+.1f} 方向検定p={p:.3f} "
                 f"損切り{sum(1 for t in pooled if t['stopped']) / len(pooled) * 100:.0f}%")
    lines.append(f"  手数料なしの平均{st['mean'] + 2 * API_FEE_PIPS_PER_FILL:+.1f}pips(手数料は往復{2 * API_FEE_PIPS_PER_FILL:.1f}pips分を引いた値が上の数字)")
    checks = [
        ("合算t≥2.5", st["t"] >= 2.5),
        ("2期間とも平均がプラス", bool(t_fx) and bool(t_gmo) and stats([t["net"] for t in t_fx])["mean"] > 0 and stats([t["net"] for t in t_gmo])["mean"] > 0),
        ("前半後半ともプラス", statistics.mean(nets[:half]) > 0 and statistics.mean(nets[half:]) > 0),
        ("0.5pips悪化でもプラス", worse > 0),
        ("方向検定p<0.01", p < 0.01),
    ]
    ng = [name for name, ok in checks if not ok]
    lines.append("  " + ("5項目すべて達成" if not ng else "未達: " + "、".join(ng)))
    return lines, not ng


def evaluate_pair(pair: Pair, fx: dict, gmo: dict) -> tuple[str, bool]:
    t_fx, t_gmo = _trades(fx, "p2_1"), _trades(gmo, "p2_1")
    lines = [f"■{pair.label} P2(1分足) 営業日: FXCM {len(fx)}日・GMO {len(gmo)}日"]
    body, ok = evaluate_trades(t_fx, t_gmo, f"{min(fx).year}-{max(fx).year}(FXCM)" if fx else "FXCM", f"{min(gmo).year}-(GMO)" if gmo else "GMO")
    lines += body
    if len(t_fx) + len(t_gmo) >= MIN_TRADES:
        lines.append("  追試(ドル円の解剖で見た早期撤退3案を、そのまま当てる。基準との差。平均[95%信頼区間]):")
        lines += scenario_lines(_p2_trades(fx, gmo), indent="    ")
    return "\n".join(lines), ok


def _pairs_from_names(names) -> tuple[Pair, ...]:
    if not names:
        return PAIRS
    return tuple(PAIRS_BY_KEY[n.strip().upper()] for n in names if n.strip())


def _reading_guide(pairs: tuple[Pair, ...]) -> list[str]:
    """通貨ペアの種類に合わせた、結果を見る前に決めておいた読み方。"""
    jpy = [p for p in pairs if p.label.endswith("/JPY")]
    if len(jpy) == len(pairs) and len(pairs) >= 2:
        return ["読み方(事前に固定): 円クロスの過半(3通貨なら2つ以上、2通貨なら両方)が5条件を達成 → 円ペア全般に優位がある材料(ただし円の共通要因で動くため、独立した確認ではない)。",
                "達成なし → ドル円のP2は偶然の可能性がさらに高まる。実売買には進まず、前向き観察のみ続ける。"]
    return ["読み方(事前に固定): 全通貨が達成 → 支持材料 / 一部のみ → 混在 / なし → ドル円のP2は偶然の可能性が高まる(実売買には進まない)。"]


def run_london_multi(gmo_days: int, fxcm_years: int = 12, pair_names=None):
    started = time.monotonic()
    pairs = _pairs_from_names(pair_names)
    labels = "・".join(p.label for p in pairs)
    notify(f"🌍 {labels}でのロンドン・ブレイクアウト(P2・1分足)の検証を開始します(FXCM {fxcm_years}年ぶん+GMO直近{gmo_days}日)。約{45 * len(pairs)}分かかります(保存があれば短縮)。")
    sections = [f"🌍 他の通貨ペアでのロンドン・ブレイクアウト(P2・1分足。ドル円と同一ルール): {labels}",
                "表記: 手数料込みの平均pips(勝率,t値,取引数)", "参考(ドル円・過去の検証): +2.2pips(勝率49%,t+2.6,n2500)"] + _reading_guide(pairs)
    passed = []
    for pair in pairs:
        fx, gmo, notes1, notes2, partial1, partial2 = collect_results(gmo_days, fxcm_years, pair)
        for note in notes1 + notes2:
            logger.info("[LONDON-MULTI] %s", note)
        section, ok = evaluate_pair(pair, fx, gmo)
        if partial1 or partial2:
            section += "\n  ※取得が途中で止まった期間があります: " + " / ".join(n for n in notes1 + notes2 if "途中で停止" in n)
        sections += ["", section]
        if ok:
            passed.append(pair.label)
    common = []
    if any(p.label.endswith("/USD") for p in pairs):
        common.append("ドル円とは米ドルの共通要因があり、完全に独立ではない。")
    if any(p.label.endswith("/JPY") for p in pairs):
        common.append("ドル円とは円の共通要因があり、独立した確認ではない。")
    sections += ["", "■5条件をすべて満たした通貨ペア: " + (", ".join(passed) if passed else "なし"),
                 "※ルールは、ドル円と同一。結果を見てからの変更はしない。" + "".join(common),
                 "※手数料(往復0.4pips)は、ドル円の前提の流用で、未確認の仮定。円クロスは、呼値差がドル円より広い傾向がある(呼値差は、データの売値・買値に含まれる)。",
                 f"(所要{time.monotonic() - started:.0f}秒)"]
    report = "\n".join(sections)
    for line in report.splitlines():
        logger.info("[LONDON-MULTI] %s", line)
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


def _safe_run(gmo_days: int, fxcm_years: int, pair_names=None):
    try:
        run_london_multi(gmo_days, fxcm_years, pair_names)
    except Exception as exc:
        logger.exception("[LONDON-MULTI] 検証に失敗しました")
        notify(f"他の通貨ペアのロンドン・ブレイクアウト検証に失敗しました: {_describe_error(exc)}", level="error")


def run_london_multi_in_background(gmo_days: int, fxcm_years: int = 12, pair_names=None):
    threading.Thread(target=_safe_run, args=(gmo_days, fxcm_years, pair_names), daemon=True, name="london-multi").start()
