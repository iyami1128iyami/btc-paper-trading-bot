"""
ロンドン・ブレイクアウト(東京ボックス)の、1分足での厳密検証。ドル円。

london_breakout.py(15分足の近似)と、ルールは同じ。事前に固定済みで、結果を見てから変えない。
 - ボックス: UTC 0:00〜6:00の中値の高値と安値。
 - 監視: ロンドン開始(UTC 7:00または8:00)から4時間。15分足の「終値」(中値)がボックスを抜けたら、その方向。1日1回まで。
 - エントリー: ブレイクした足の次の15分の、最初の1分足の始値(買いはASK、売りはBID)。
 - 決済: ロンドンクローズ(UTC 16:00または17:00)の最初の1分足の始値(買いはBID、売りはASK)。
 - 対象パターン(2通り): P1 損切りなし / P2 損切り=ボックスの反対側。P3(トレーリング)は、15分足で優位がなかったため対象外。
 - 15分足との違い: 損切りの判定を、15分足ではなく1分足の高値・安値で行う(足の中の順序の近似が消える)。
   損切りに触れた最初の1分で決済し、その1分の始値がすでに損切りを越えていれば始値で決済する(ギャップ)。
 - 手数料・5条件は、15分足の検証と同じ(合算t≥2.5/2期間ともプラス/前半後半ともプラス/0.5pips悪化でもプラス/方向検定p<0.01)。

メモリ節約: 1日ごとに取引結果を出して、1分足は捨てる(結果だけ残す)。結果はRedisにも保存し、再起動後は不足分だけ取得する。
同じ1分足から、15分足の結果(参考)も同時に出す。P1は、損切りがないので、15分足の結果と一致するはず(整合の確認)。

近似・限界: 1分足の中の順序は不明。英国の祝日は除外していない。FXCMのスプレッドは、最も狭い条件の口座に基づく参考値。
"""

import gc
import json
import logging
import statistics
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import requests

from improved import nakane_fxcm as fxcm
from improved.breakout_compare import direction_permutation_p
from improved.jp_calendar import is_business_day
from improved.london_breakout import (
    BAR, BOX_END, LAST_MINUTE, MAX_CONSECUTIVE_FAILURES, MIN_BOX_RATIO, MIN_DAYS_FOR_PARTIAL, WATCH_MINUTES,
    build_day, fetch_gmo_day, london_open_close_utc, parse_week_full, trade_day,
)
from improved.nakane_compare import API_FEE_PIPS_PER_FILL, DATA_START, PIP, _redis_client, bootstrap_ci, stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

CACHE_KEY_FXCM = "london:cache:v4:1min:fxcm"
CACHE_KEY_GMO = "london:cache:v4:1min:gmo"
CACHE_MAX_BYTES = 8_000_000
CACHE_TTL_SEC = 90 * 86400
KEYS = ("p1_15", "p2_15", "p1_1", "p2_1")
NEW_YEARS = (2019, 2022)                             # 前回の検証で空白だった期間(FXCMで埋める)。結果を別に表示する


@dataclass(frozen=True)
class Pair:
    """通貨ペアごとの違い(GMOの銘柄名・FXCMの銘柄名・1pipsの価格幅)。既定はドル円で、保存の名前も従来のまま。"""
    label: str = "USD/JPY"
    gmo_symbol: str = "USD_JPY"
    fxcm_symbol: str = "USDJPY"
    pip: float = PIP

    @property
    def key_fxcm(self) -> str:
        return CACHE_KEY_FXCM if self.fxcm_symbol == "USDJPY" else f"london:cache:v4:1min:{self.fxcm_symbol.lower()}:fxcm"

    @property
    def key_gmo(self) -> str:
        return CACHE_KEY_GMO if self.fxcm_symbol == "USDJPY" else f"london:cache:v4:1min:{self.fxcm_symbol.lower()}:gmo"


USDJPY = Pair()
EURUSD = Pair("EUR/USD", "EUR_USD", "EURUSD", 0.0001)
GBPUSD = Pair("GBP/USD", "GBP_USD", "GBPUSD", 0.0001)
EURJPY = Pair("EUR/JPY", "EUR_JPY", "EURJPY", PIP)
GBPJPY = Pair("GBP/JPY", "GBP_JPY", "GBPJPY", PIP)
AUDJPY = Pair("AUD/JPY", "AUD_JPY", "AUDJPY", PIP)
PAIRS_BY_KEY = {p.fxcm_symbol: p for p in (USDJPY, EURUSD, GBPUSD, EURJPY, GBPJPY, AUDJPY)}   # 環境変数 LONDON_MULTI_PAIRS で指定する名前


# ---------------------------------------------------------------- 1日ぶんの取引(1分足)

def _first(minutes: dict, start: int):
    for m in range(start, start + BAR):
        if m in minutes:
            return m, minutes[m]
    return None


def _last(minutes: dict, start: int):
    for m in range(start + BAR - 1, start - 1, -1):
        if m in minutes:
            return minutes[m]
    return None


def _trade(day, direction, entry_m, e_v, x_v, minutes, close_m, use_stop, stop_level, box_pips=None, delay_min=None, pip=PIP):
    entry = e_v[4] if direction > 0 else e_v[0]                          # 買い=ASK始値、売り=BID始値
    entry_mid = (e_v[0] + e_v[4]) / 2
    exit_price, exit_mid, stopped = (x_v[0] if direction > 0 else x_v[4]), (x_v[0] + x_v[4]) / 2, False
    if use_stop:
        for k in range(entry_m, close_m):
            b = minutes.get(k)
            if b is None:
                continue
            if direction > 0 and b[2] <= stop_level:                     # 買い: BIDの安値が損切りに触れた
                exit_price = b[0] if b[0] <= stop_level else stop_level
                exit_mid, stopped = exit_price + (b[4] - b[0]) / 2, True
                break
            if direction < 0 and b[5] >= stop_level:                     # 売り: ASKの高値が損切りに触れた
                exit_price = b[4] if b[4] >= stop_level else stop_level
                exit_mid, stopped = exit_price - (b[4] - b[0]) / 2, True
                break
    gross = direction * (exit_price - entry) / pip
    net = gross - 2 * API_FEE_PIPS_PER_FILL
    mid_move = (exit_mid - entry_mid) / pip
    return {"day": day, "direction": direction, "gross": gross, "net": net, "stopped": stopped,
            "mid_move": mid_move, "cost": direction * mid_move - net,
            "box_pips": box_pips, "delay_min": delay_min}                 # 負け原因の診断用(ボックス幅・ロンドン開始からの経過分)


# ---------------------------------------------------------------- 負けトレードの挙動(解剖)用の追加項目(P2のみ。事前固定の3案)
TIMEOUT_MINUTES = 60                                 # 案②: エントリーから60分で、含み益が下の値未満なら成行で撤退
TIMEOUT_MIN_PROFIT_PIPS = 3.0
BREAKEVEN_TRIGGER_PIPS = 10.0                        # 案③: 含み益がこの値に届いたら、逆指値を建て値へ引き上げる
ANATOMY_KEYS = ("mfe_pips", "pnl_30m", "pnl_60m", "reentered_box", "reentry_net", "timeout_net", "be_net")


def _mtm(direction, entry, row, pip):
    """その1分足の始値で即決済した場合の、手数料込みの損益(pips)。"""
    px = row[0] if direction > 0 else row[4]
    return direction * (px - entry) / pip - 2 * API_FEE_PIPS_PER_FILL


def _fav(direction, entry, row, pip):
    """その1分足の中の最大含み益(pips・手数料控除前)。買い=BID高値、売り=ASK安値。"""
    px = row[1] if direction > 0 else row[6]
    return direction * (px - entry) / pip


def _hit(direction, row, level):
    return (direction > 0 and row[2] <= level) or (direction < 0 and row[5] >= level)


def _stop_px(direction, row, level):
    """損切りに触れた足での約定価格(始値がすでに越えていれば始値)。"""
    return (row[0] if row[0] <= level else level) if direction > 0 else (row[4] if row[4] >= level else level)


def anatomy_fields(direction, entry, e_m, nominal_m, close_m, minutes, stop_level, hi, lo, pip, default_exit):
    """P2の1取引について、含み益の最大(MFE)・30分/60分時点の損益・ボックス内回帰の有無と、3つの早期撤退案の結果(手数料込みpips)を出す。
    案①: エントリー後、15分足の終値がボックス内に戻ったら、次の1分足の始値で撤退 / 案②: 60分時点の含み益が+3pips未満なら撤退 / 案③: +10pips到達で逆指値を建て値へ。"""
    fee2 = 2 * API_FEE_PIPS_PER_FILL
    net = lambda px: direction * (px - entry) / pip - fee2
    # 基準(P2そのもの): MFEと、損切りに触れた分(なければNone)
    mfe, stop_k, base_exit = 0.0, None, default_exit
    for k in range(e_m, close_m):
        r = minutes.get(k)
        if r is None:
            continue
        mfe = max(mfe, _fav(direction, entry, r, pip))
        if _hit(direction, r, stop_level):
            base_exit, stop_k = _stop_px(direction, r, stop_level), k
            break
    base_net = net(base_exit)

    def at(offset):                                       # エントリー(名目)からoffset分後の、始値で決済した場合の損益
        t = nominal_m + offset
        if stop_k is not None and stop_k < t:
            return base_net
        return _mtm(direction, entry, minutes[t], pip) if (t in minutes and t < close_m) else base_net

    reentry_exit, reentered = default_exit, False
    for k in range(e_m, close_m):
        r = minutes.get(k)
        if r is not None and _hit(direction, r, stop_level):
            reentry_exit = _stop_px(direction, r, stop_level)
            break
        if (k - nominal_m + 1) % BAR == 0 and k + 1 < close_m:
            last = _last(minutes, k - BAR + 1)
            if last is not None and lo <= (last[3] + last[7]) / 2 <= hi:
                reentered = True
                nxt = minutes.get(k + 1)
                if nxt is not None:
                    reentry_exit = nxt[0] if direction > 0 else nxt[4]
                    break

    timeout_exit = default_exit
    for k in range(e_m, close_m):
        r = minutes.get(k)
        if r is None:
            continue
        if _hit(direction, r, stop_level):
            timeout_exit = _stop_px(direction, r, stop_level)
            break
        if k == nominal_m + TIMEOUT_MINUTES and _mtm(direction, entry, r, pip) < TIMEOUT_MIN_PROFIT_PIPS:
            timeout_exit = r[0] if direction > 0 else r[4]
            break

    be_exit, cur_stop, armed = default_exit, stop_level, False
    for k in range(e_m, close_m):
        r = minutes.get(k)
        if r is None:
            continue
        if _hit(direction, r, cur_stop):
            be_exit = _stop_px(direction, r, cur_stop)
            break
        if not armed and _fav(direction, entry, r, pip) >= BREAKEVEN_TRIGGER_PIPS:
            armed, cur_stop = True, entry

    return {"mfe_pips": mfe, "pnl_30m": at(30), "pnl_60m": at(60), "reentered_box": reentered,
            "reentry_net": net(reentry_exit), "timeout_net": net(timeout_exit), "be_net": net(be_exit), "base_net_check": base_net}


def trades_1min(day: date, minutes: dict, pip: float = PIP):
    """1日ぶんの1分足から、1分足の結果(p1_1,p2_1)を出す。ボックスが作れない日はNone(日ごと除外)。"""
    box = [v for m, v in minutes.items() if m < BOX_END]
    if len(box) < BOX_END * MIN_BOX_RATIO:
        return None
    hi = max((v[1] + v[5]) / 2 for v in box)
    lo = min((v[2] + v[6]) / 2 for v in box)
    box_pips = (hi - lo) / pip
    open_m, close_m = london_open_close_utc(day)
    out = {"p1_1": None, "p2_1": None}
    for m in range(open_m, open_m + WATCH_MINUTES, BAR):
        last = _last(minutes, m)
        if last is None:
            continue
        mid_close = (last[3] + last[7]) / 2
        if not (mid_close > hi or mid_close < lo):
            continue
        direction = 1 if mid_close > hi else -1
        entry_m = m + BAR
        if entry_m >= close_m:
            return out
        e, x = _first(minutes, entry_m), _first(minutes, close_m)
        if e is None or x is None:
            return out
        stop_level = lo if direction > 0 else hi
        out["p1_1"] = _trade(day, direction, e[0], e[1], x[1], minutes, close_m, False, None, box_pips, m - open_m, pip)
        out["p2_1"] = _trade(day, direction, e[0], e[1], x[1], minutes, close_m, True, stop_level, box_pips, m - open_m, pip)
        entry_px = e[1][4] if direction > 0 else e[1][0]
        out["p2_1"].update({k: v for k, v in anatomy_fields(direction, entry_px, e[0], entry_m, close_m, minutes, stop_level, hi, lo, pip,
                                                            x[1][0] if direction > 0 else x[1][4]).items() if k in ANATOMY_KEYS})
        return out
    return out


def day_results(day: date, minutes: dict, pip: float = PIP):
    """1分足の結果と、同じデータの15分足の結果(参考。円ペアのみ)を、1日ぶん出す。ボックスが作れない日はNone。"""
    r1 = trades_1min(day, minutes, pip)
    if r1 is None:
        return None
    r = dict(r1)
    if pip == PIP:
        dd = build_day(minutes)
        r["p1_15"] = trade_day(day, dd, False, False) if dd else None
        r["p2_15"] = trade_day(day, dd, True, False) if dd else None
    else:                                                  # 15分足の参考計算は、円ペアの1pips=0.01を前提にしているため、他の通貨ペアでは出さない
        r["p1_15"] = r["p2_15"] = None
    return r


# ---------------------------------------------------------------- 保存(Redis)

def _enc_trade(t):
    return None if t is None else [t["day"].isoformat(), t["direction"], t["gross"], t["net"], 1 if t["stopped"] else 0, t["mid_move"], t["cost"],
                                   t.get("box_pips"), t.get("delay_min")] + [
        (None if t.get(k) is None else (1 if t[k] is True else 0 if t[k] is False else t[k])) for k in ANATOMY_KEYS]


def _dec_trade(v):
    return None if v is None else {"day": date.fromisoformat(v[0]), "direction": v[1], "gross": v[2], "net": v[3],
                                   "stopped": bool(v[4]), "mid_move": v[5], "cost": v[6],
                                   "box_pips": v[7] if len(v) > 7 else None, "delay_min": v[8] if len(v) > 8 else None,
                                   **{k: (v[9 + i] if len(v) > 9 + i else None) for i, k in enumerate(ANATOMY_KEYS)}}


def _encode(results: dict, empty) -> bytes:
    payload = {"r": {d.isoformat(): {k: _enc_trade(v[k]) for k in KEYS} for d, v in results.items()},
               "e": [d.isoformat() for d in empty]}
    return zlib.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"), 6)


def _decode(blob: bytes):
    raw = json.loads(zlib.decompress(blob).decode("utf-8"))
    return ({date.fromisoformat(d): {k: _dec_trade(v[k]) for k in KEYS} for d, v in raw["r"].items()},
            {date.fromisoformat(d) for d in raw.get("e", [])})


def load_cache(key: str):
    try:
        client = _redis_client()
        blob = client.get(key) if client else None
        if not blob:
            return {}, set()
        results, empty = _decode(blob)
        logger.info("[LONDON1] 保存済みの結果を読み込みました(%s: %d日)", key.rsplit(":", 1)[-1], len(results))
        return results, empty
    except Exception as exc:
        logger.warning("[LONDON1] 保存済みの結果を読めませんでした(無視して取得します): %s", _describe_error(exc))
        return {}, set()


def save_cache(key: str, results: dict, empty) -> None:
    try:
        client = _redis_client()
        if client is None:
            return
        blob = _encode(results, empty)
        if len(blob) > CACHE_MAX_BYTES:
            logger.warning("[LONDON1] 保存データが大きすぎるため保存しません(%d bytes)", len(blob))
            return
        client.set(key, blob, ex=CACHE_TTL_SEC)
        logger.info("[LONDON1] 結果を保存しました(%s: %d日、%d bytes)", key.rsplit(":", 1)[-1], len(results), len(blob))
    except Exception as exc:
        logger.warning("[LONDON1] 結果を保存できませんでした(無視します): %s", _describe_error(exc))


# ---------------------------------------------------------------- 取得(FXCMは週ごと、GMOは日ごと。取得したらすぐ結果に縮める)

def _fxcm_week(pair: Pair, year: int, week: int) -> bytes:
    """FXCMの週ごとのファイル。ドル円は既存の取得関数、それ以外はURLの銘柄名だけ差し替える。"""
    if pair.fxcm_symbol == "USDJPY":
        return fxcm.fetch_week_retry(year, week)
    url = fxcm.URL.replace("USDJPY", pair.fxcm_symbol).format(year=year, week=week)
    last_exc = None
    for attempt in range(len(fxcm.RETRY_BACKOFF_SEC) + 1):
        try:
            resp = requests.get(url, timeout=60)
            if resp.status_code == 404:
                raise fxcm.NotFound(f"{pair.fxcm_symbol} {year}年{week}週")
            resp.raise_for_status()
            return resp.content
        except fxcm.NotFound:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < len(fxcm.RETRY_BACKOFF_SEC):
                time.sleep(fxcm.RETRY_BACKOFF_SEC[attempt])
    raise last_exc


def fetch_fxcm_results(years: int = 7, pair: Pair = USDJPY):
    cached, empty = load_cache(pair.key_fxcm)
    last_year = fxcm.FIRST_YEAR + years - 1
    if cached and max(cached) >= date(last_year, 12, 1):
        return cached, [f"FXCM {pair.label}: 保存済みの結果を使用、営業日{len(cached)}日"], False
    fmt = fxcm.probe_format()
    results: dict = {}
    empty = set()
    raw_days: dict[date, dict[int, tuple]] = {}
    failures, missing, ok, consecutive, partial = [], 0, 0, 0, False

    def finalize(before):
        for d in sorted(k for k in raw_days if before is None or k < before):
            r = day_results(d, raw_days.pop(d), pair.pip)
            if r is None:
                empty.add(d)
            else:
                results[d] = r

    for year in range(fxcm.FIRST_YEAR, fxcm.FIRST_YEAR + years):
        for week in range(1, 54):
            try:
                raw = _fxcm_week(pair, year, week)
                consecutive = 0
                part, _, _ = parse_week_full(raw, fmt)
                del raw
                for day, minutes in part.items():
                    raw_days.setdefault(day, {}).update({m: v for m, v in minutes.items() if m not in raw_days.get(day, {})})
                if part:
                    finalize(max(part) - timedelta(days=7))
                del part
                ok += 1
            except fxcm.NotFound:
                missing += 1
            except Exception as exc:
                failures.append(f"{year}年{week}週: {_describe_error(exc)}")
                consecutive += 1
                if consecutive >= fxcm.MAX_CONSECUTIVE_FAILURES:
                    partial = True
                    break
            time.sleep(fxcm.REQUEST_SLEEP_SEC)
        gc.collect()
        logger.info("[LONDON1] FXCM %s %d年まで取得(ファイル%d本、なし%d本、失敗%d件、結果%d日)", pair.label, year, ok, missing, len(failures), len(results))
        if partial:
            break
    finalize(None)
    gc.collect()
    notes = [f"FXCM {pair.label}: ファイル{ok}本(なし{missing}本)、営業日{len(results)}日" + ("、連続失敗のため途中で停止" if partial else "")] + failures[:3]
    if not partial:
        save_cache(pair.key_fxcm, results, empty)
    return results, notes, partial


def fetch_gmo_results(days: int, pair: Pair = USDJPY):
    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    start = max(DATA_START, end - timedelta(days=days - 1))
    all_targets = [d for d in (start + timedelta(days=i) for i in range((end - start).days + 1)) if is_business_day(d)]
    cached, empty = load_cache(pair.key_gmo)
    out = {d: v for d, v in cached.items() if d >= start}
    targets = [d for d in all_targets if d not in out and d not in empty]
    failures, consecutive, partial, fetched = [], 0, False, 0
    for i, day in enumerate(targets):
        try:
            minutes = fetch_gmo_day(day) if pair.gmo_symbol == "USD_JPY" else fetch_gmo_day(day, pair.gmo_symbol)
            r = day_results(day, minutes, pair.pip)
            consecutive = 0
            fetched += 1
            if r is None:
                empty.add(day)
            else:
                out[day] = r
        except Exception as exc:
            failures.append(f"{day}: {_describe_error(exc)}")
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES or len(failures) > max(10, len(targets) * 0.25):
                partial = True
                break
        if (i + 1) % 100 == 0:
            logger.info("[LONDON1] GMO %s %d/%d日(取得%d・失敗%d)", pair.label, i + 1, len(targets), fetched, len(failures))
            save_cache(pair.key_gmo, out, sorted(empty))
    save_cache(pair.key_gmo, out, sorted(empty))
    notes = [f"GMO {pair.label}: 営業日{len(all_targets)}日中{len(out)}日(新規取得{fetched}日)" + ("、連続失敗のため途中で停止" if partial else "")] + failures[:3]
    return out, notes, partial


# ---------------------------------------------------------------- 評価・報告

def _trades(results: dict, key: str) -> list[dict]:
    return [results[d][key] for d in sorted(results) if results[d][key] is not None]


def _line(label: str, trades: list[dict]) -> str:
    nets = [t["net"] for t in trades]
    st = stats(nets)
    if st["n"] < 2:
        return f"{label}: n{st['n']}"
    half = len(nets) // 2
    return (f"{label}: {st['mean']:+.1f}pips(勝率{st['win']:.0f}%,t{st['t']:+.1f},n{st['n']}) "
            f"前半/後半 {statistics.mean(nets[:half]):+.1f}/{statistics.mean(nets[half:]):+.1f}")


def build_report(fx: dict, gmo: dict, header: str) -> str:
    lines = [header, f"営業日: FXCM {len(fx)}日・GMO {len(gmo)}日 / 表記: 手数料込みの平均pips(勝率,t値,取引数)"]
    candidates = []
    for name, k15, k1 in (("P1 損切りなし", "p1_15", "p1_1"), ("P2 損切り=ボックス反対側", "p2_15", "p2_1")):
        t_fx, t_gmo = _trades(fx, k1), _trades(gmo, k1)
        pooled = sorted(t_fx + t_gmo, key=lambda t: t["day"])
        ref = sorted(_trades(fx, k15) + _trades(gmo, k15), key=lambda t: t["day"])
        fx_label = f"{min(fx).year}-{max(fx).year}(FXCM)" if fx else "FXCM"
        gmo_label = f"{min(gmo).year}-(GMO)" if gmo else "GMO"
        lines += ["", f"■{name}(1分足)", "  " + _line(fx_label, t_fx), "  " + _line(gmo_label, t_gmo), "  " + _line("合算", pooled)]
        t_new = [t for t in t_fx if NEW_YEARS[0] <= t["day"].year <= NEW_YEARS[1]]
        if t_new:
            lines.append("  " + _line(f"うち{NEW_YEARS[0]}-{str(NEW_YEARS[1])[2:]}(今回追加)", t_new))
        lines.append("  " + _line("参考:15分足の合算", ref))
        if k1 == "p1_1":
            same = len(ref) == len(pooled) and all(abs(a["net"] - b["net"]) < 1e-9 for a, b in zip(ref, pooled))
            lines.append("  整合確認(P1は15分足と一致するはず): " + ("一致" if same else "不一致(要調査)"))
        if len(pooled) < 30:
            lines.append("  取引が少なく判定できません")
            continue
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
        lines.append(f"  95%信頼区間[{lo:+.1f},{hi:+.1f}] 0.5pips悪化時{worse:+.1f} 方向検定p={p:.3f} 損切り{sum(1 for t in pooled if t['stopped']) / len(pooled) * 100:.0f}%")
        checks = [
            ("合算t≥2.5", st["t"] >= 2.5),
            ("2期間とも平均がプラス", bool(t_fx) and bool(t_gmo) and stats([t['net'] for t in t_fx])["mean"] > 0 and stats([t['net'] for t in t_gmo])["mean"] > 0),
            ("前半後半ともプラス", statistics.mean(nets[:half]) > 0 and statistics.mean(nets[half:]) > 0),
            ("0.5pips悪化でもプラス", worse > 0),
            ("方向検定p<0.01", p < 0.01),
        ]
        ng = [n for n, ok in checks if not ok]
        lines.append("  " + ("5項目すべて達成" if not ng else "未達: " + "、".join(ng)))
        if not ng:
            candidates.append(name)
    lines += ["", "■事前に決めた5条件をすべて満たした候補(1分足): " + (", ".join(candidates) if candidates else "なし"),
              "※2パターン×2期間を見た結果。達成しても偶然の可能性は残る。1分足の中の順序は不明。英国の祝日は除外していない。"]
    return "\n".join(lines)


def collect_results(gmo_days: int, fxcm_years: int, pair: Pair = USDJPY):
    """FXCM(2012年から数えてfxcm_years年)とGMO(直近gmo_days日)の1日ごとの結果を集める。GMOと重なるFXCMの日は除く。"""
    fx, notes1, partial1 = fetch_fxcm_results(fxcm_years, pair)
    gmo, notes2, partial2 = fetch_gmo_results(gmo_days, pair)
    if gmo:                                            # 重複を避ける: GMOの最初の日以降のFXCMの日は使わない
        dup = [d for d in fx if d >= min(gmo)]
        for d in dup:
            del fx[d]
        if dup:
            notes1.append(f"FXCMのうちGMOと重なる{len(dup)}日は除外")
    return fx, gmo, notes1, notes2, partial1, partial2


def run_london_1min(gmo_days: int, fxcm_years: int = 12):
    started = time.monotonic()
    last_year = fxcm.FIRST_YEAR + fxcm_years - 1
    notify(f"🧪 ロンドン・ブレイクアウトの1分足での厳密検証を開始します(FXCM {fxcm.FIRST_YEAR}〜{last_year}年と、GMO直近{gmo_days}日)。約45分かかります。")
    fx, gmo, notes1, notes2, partial1, partial2 = collect_results(gmo_days, fxcm_years)
    for note in notes1 + notes2:
        logger.info("[LONDON1] %s", note)
    if len(fx) < MIN_DAYS_FOR_PARTIAL or len(gmo) < MIN_DAYS_FOR_PARTIAL:
        raise RuntimeError(f"取得できた営業日が少なすぎます(FXCM {len(fx)}日・GMO {len(gmo)}日): " + " / ".join(notes1 + notes2)[:300])
    report = build_report(fx, gmo, "USD/JPY ロンドン・ブレイクアウト(東京ボックス)1分足での厳密検証")
    if partial1 or partial2:
        report += "\n※取得が途中で止まった期間があります: " + " / ".join(n for n in notes1 + notes2 if "途中で停止" in n)
    report += f"\n(所要{time.monotonic() - started:.0f}秒)"
    for line in report.splitlines():
        logger.info("[LONDON1] %s", line)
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
        run_london_1min(gmo_days, fxcm_years)
    except Exception as exc:
        logger.exception("[LONDON1] 検証に失敗しました")
        notify(f"ロンドン・ブレイクアウト(1分足)の検証に失敗しました: {_describe_error(exc)}", level="error")


def run_london_1min_in_background(gmo_days: int, fxcm_years: int = 12):
    threading.Thread(target=_safe_run, args=(gmo_days, fxcm_years), daemon=True, name="london-1min").start()
