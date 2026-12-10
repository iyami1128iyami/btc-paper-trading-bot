"""
EUR/USD・GBP/USD での、別のボックス時間帯のブレイクアウト(P2: 損切り=ボックスの反対側・1分足)の検証。

事前に固定した2案だけを比べる(組み合わせの探索はしない):
 案A 欧州ボックス→NYブレイク: ロンドン開始〜NY開始(現地8:00)の高安 → NY開始から4時間、15分足の終値が抜けた方向に入り、NY引け(現地17:00)で決済
 案B 広域アジアボックス→ロンドンブレイク: 前日のNY引け(現地17:00。月曜は日曜の再開時刻)〜ロンドン開始の高安 → ロンドン開始から4時間監視し、ロンドン引けで決済
 損切りは、ボックスの反対側。エントリー・決済・損切りの1分足の扱いと、手数料(往復0.4pips)は、ドル円のP2と同じ(london_1min.py の_tradeをそのまま使う)。
 採用の基準(事前に固定): その案が、EUR/USDとGBP/USDの両方で、5条件(合算t≥2.5/FXCMとGMOの両方でプラス/前半・後半ともプラス/0.5pips悪化でもプラス/方向検定p<0.01)をすべて満たすこと。
 4つの検証(2案×2通貨)を、この1回で行う。結果を見てからの変更・追加はしない(探索の予算は、この1回)。

実装上の注意(ドル円の検証と違う点):
 - 1日の全時間(UTC 0:00〜24:00)と、前日の夕方のデータが必要。日をまたぐ窓は、絶対分(日付×1440+分)で扱う。
 - GMOの1分足は、日本時間6:00で日付が切り替わる(公式資料)。UTCの21:00〜24:00は、翌日の日付の取得に入っている。
   そのため、各営業日について、その日と翌日の2つの日付を取得して、UTCの日ごとに組み立てる。
 - NY引け(金曜は週の終わり)の1分足は存在しない。決済は、引け時刻の最初の1分足の始値、なければ(金曜)直前の15分内の最後の1分足の終値で行う(案Aのみ)。
 - FXCMは、日曜の夕方(再開)のデータも使う。GMOと重なる日は、FXCM側を除く。

限界: 1分足の中の順序は不明。手数料は、ドル円の前提の流用で、未確認。英国・米国の祝日は除外していない。日本の銀行営業日だけを対象にする。
使い方: LONDON_ALT_BOX_DAYS に1以上(最大1100)を設定して起動すると、別スレッドで1回だけ実行する(0なら無効。終わったら0に戻す)。
 FXCMの年数は LONDON_1MIN_FXCM_YEARS。他の検証フラグとは同時に使えない(メモリのため)。結果はRedisに保存する(再実行で短縮)。
"""

import json
import logging
import threading
import time
import zlib
from datetime import date, datetime, timedelta, timezone

import requests

from improved import nakane_fxcm as fxcm
from improved.jp_calendar import is_business_day
from improved.london_1min import (
    EURUSD, GBPUSD, Pair, _dec_trade, _enc_trade, _first, _fxcm_week, _last, _trade,
)
from improved.london_breakout import (
    BAR, MAX_CONSECUTIVE_FAILURES, MIN_BOX_RATIO, WATCH_MINUTES, london_open_close_utc, parse_week_full,
)
from improved.london_multi import evaluate_trades
from improved.nakane_compare import DATA_START, FETCH_SLEEP_SEC, PUBLIC_API, _redis_client
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

PAIRS: tuple[Pair, ...] = (EURUSD, GBPUSD)
PLAN_TITLES = {"A": "【案A】欧州ボックス(ロンドン開〜NY開) → NYブレイク(NY引けで決済)",
               "B": "【案B】広域アジアボックス(前日NY引け〜ロンドン開) → ロンドンブレイク(ロンドン引けで決済)"}
CACHE_TTL_SEC = 90 * 86400
CACHE_MAX_BYTES = 8_000_000


# ---------------------------------------------------------------- 時刻(NY・ロンドン)

def _nth_sunday(year: int, month: int, n: int) -> date:
    d = date(year, month, 1)
    return d + timedelta(days=(6 - d.weekday()) % 7 + (n - 1) * 7)


def _is_us_dst(day: date) -> bool:
    """米国の夏時間(3月の第2日曜〜11月の第1日曜の前日)。"""
    return _nth_sunday(day.year, 3, 2) <= day < _nth_sunday(day.year, 11, 1)


def ny_open_close_utc(day: date) -> tuple[int, int]:
    """NY市場の開始(現地8:00)・引け(現地17:00)の、UTC 0:00からの分。"""
    offset = 4 if _is_us_dst(day) else 5
    return (8 + offset) * 60, (17 + offset) * 60


def _abs(day: date, minute: int) -> int:
    return day.toordinal() * 1440 + minute


# ---------------------------------------------------------------- 1日ぶんの判定(ドル円のP2と同じ仕組み)

def _p2_window(day, mm, box_start, box_end, watch_start, close_abs, pip, last_bar_fallback):
    box = [mm[k] for k in range(box_start, box_end) if k in mm]
    if len(box) < (box_end - box_start) * MIN_BOX_RATIO:
        return None
    hi = max((v[1] + v[5]) / 2 for v in box)
    lo = min((v[2] + v[6]) / 2 for v in box)
    for m in range(watch_start, watch_start + WATCH_MINUTES, BAR):
        last = _last(mm, m)
        if last is None:
            continue
        mid_close = (last[3] + last[7]) / 2
        if not (mid_close > hi or mid_close < lo):
            continue
        direction = 1 if mid_close > hi else -1
        entry_m = m + BAR
        if entry_m >= close_abs:
            return None
        e, x = _first(mm, entry_m), _first(mm, close_abs)
        x_v = x[1] if x else None
        if x_v is None and last_bar_fallback:                       # 金曜のNY引け(週の終わり): 直前の最後の1分足の終値
            lb = _last(mm, close_abs - BAR)
            if lb is not None:
                x_v = (lb[3],) * 4 + (lb[7],) * 4
        if e is None or x_v is None:
            return None
        return _trade(day, direction, e[0], e[1], x_v, mm, close_abs, True, lo if direction > 0 else hi,
                      (hi - lo) / pip, m - watch_start, pip)
    return None


def simulate_day(day: date, store: dict, pip: float):
    """1営業日の案A・案Bの取引(なければNone)。store: {UTCの日: {分: 8項目}}(前日と当日が入っていること)。"""
    mm = {}
    for d in (day - timedelta(days=1), day):
        for minute, row in store.get(d, {}).items():
            mm[_abs(d, minute)] = row
    ldn_open, ldn_close = london_open_close_utc(day)
    ny_open, ny_close = ny_open_close_utc(day)
    res_a = _p2_window(day, mm, _abs(day, ldn_open), _abs(day, ny_open), _abs(day, ny_open), _abs(day, ny_close), pip, True)
    prev = day - timedelta(days=1)
    res_b = _p2_window(day, mm, _abs(prev, ny_open_close_utc(prev)[1]), _abs(day, ldn_open), _abs(day, ldn_open), _abs(day, ldn_close), pip, False)
    return res_a, res_b


# ---------------------------------------------------------------- 保存(Redis。なくても動く)

def _enc(results: dict, empty) -> bytes:
    payload = {"r": {d.isoformat(): {"A": _enc_trade(v["A"]), "B": _enc_trade(v["B"])} for d, v in results.items()},
               "e": [d.isoformat() for d in empty]}
    return zlib.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"), 6)


def _dec(blob: bytes):
    raw = json.loads(zlib.decompress(blob).decode("utf-8"))
    return ({date.fromisoformat(d): {"A": _dec_trade(v["A"]), "B": _dec_trade(v["B"])} for d, v in raw["r"].items()},
            {date.fromisoformat(d) for d in raw.get("e", [])})


def _key(pair: Pair, kind: str) -> str:
    return f"london:alt:v1:{pair.fxcm_symbol.lower()}:{kind}"


def _load(key: str):
    try:
        client = _redis_client()
        blob = client.get(key) if client else None
        return _dec(blob) if blob else ({}, set())
    except Exception as exc:
        logger.warning("[LONDON-ALT] 保存済みの結果を読めませんでした(取得し直します): %s", _describe_error(exc))
        return {}, set()


def _save(key: str, results: dict, empty) -> None:
    try:
        client = _redis_client()
        if client is None:
            return
        blob = _enc(results, empty)
        if len(blob) <= CACHE_MAX_BYTES:
            client.set(key, blob, ex=CACHE_TTL_SEC)
    except Exception as exc:
        logger.warning("[LONDON-ALT] 結果を保存できませんでした(無視します): %s", _describe_error(exc))


# ---------------------------------------------------------------- FXCM(週ごと。取得したら、すぐ1日ぶんの結果に縮める)

def collect_fxcm_alt(pair: Pair, years: int = 12):
    cached, empty = _load(_key(pair, "fxcm"))
    last_year = fxcm.FIRST_YEAR + years - 1
    if cached and max(cached) >= date(last_year, 12, 1):
        return cached, [f"FXCM {pair.label}: 保存済みの結果を使用、{len(cached)}日"], False
    fmt = fxcm.probe_format()
    results: dict = {}
    store: dict[date, dict[int, tuple]] = {}
    processed: set[date] = set()
    failures, missing, ok, consecutive, partial = [], 0, 0, 0, False

    def finalize(before):
        for d in sorted(k for k in store if (before is None or k < before) and k not in processed):
            processed.add(d)
            if d.weekday() >= 5 or not is_business_day(d):
                continue
            a, b = simulate_day(d, store, pair.pip)
            results[d] = {"A": a, "B": b}
        horizon = (before or date.max) - timedelta(days=2) if before else None
        for k in [k for k in store if horizon is not None and k < horizon]:
            del store[k]

    for year in range(fxcm.FIRST_YEAR, fxcm.FIRST_YEAR + years):
        for week in range(1, 54):
            try:
                raw = _fxcm_week(pair, year, week)
                consecutive = 0
                part, _, _ = parse_week_full(raw, fmt, last_minute=1439, business_only=False)
                del raw
                for day, minutes in part.items():
                    cur = store.setdefault(day, {})
                    for m, v in minutes.items():
                        cur.setdefault(m, v)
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
        logger.info("[LONDON-ALT] FXCM %s %d年まで取得(ファイル%d本、なし%d本、失敗%d件、結果%d日)", pair.label, year, ok, missing, len(failures), len(results))
        if partial:
            break
    finalize(None)
    notes = [f"FXCM {pair.label}: ファイル{ok}本(なし{missing}本)、営業日{len(results)}日" + ("、連続失敗のため途中で停止" if partial else "")] + failures[:3]
    if not partial:
        _save(_key(pair, "fxcm"), results, empty)
    return results, notes, partial


# ---------------------------------------------------------------- GMOコイン(日本時間6:00で日付が切り替わる。UTCの日ごとに組み立てる)

def _fetch_gmo_block(symbol: str, trading_date: date) -> dict:
    """指定した日付(日本時間6:00区切り)の1分足。{(UTCの日, UTCの分): 8項目}。"""
    sides = {}
    for side in ("BID", "ASK"):
        resp = requests.get(PUBLIC_API, params={"symbol": symbol, "priceType": side, "interval": "1min", "date": f"{trading_date:%Y%m%d}"}, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("status") != 0:
            raise ValueError(f"GMOコインAPIエラー({symbol}): {payload.get('messages')}")
        rows = {}
        for row in payload.get("data", []):
            t = datetime.fromtimestamp(int(row["openTime"]) / 1000, timezone.utc)
            rows[(t.date(), t.hour * 60 + t.minute)] = (float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]))
        sides[side] = rows
        time.sleep(FETCH_SLEEP_SEC)
    return {k: sides["BID"][k] + sides["ASK"][k] for k in sides["BID"] if k in sides["ASK"]}


def collect_gmo_alt(pair: Pair, days: int, today: date | None = None):
    today = today or datetime.now(timezone.utc).date()
    end = today - timedelta(days=1)
    start = max(DATA_START, end - timedelta(days=days - 1))
    all_targets = [d for d in (start + timedelta(days=i) for i in range((end - start).days + 1)) if d.weekday() < 5 and is_business_day(d)]
    cached, empty = _load(_key(pair, "gmo"))
    out = {d: v for d, v in cached.items() if d >= start}
    targets = [d for d in all_targets if d not in out and d not in empty]
    blocks: dict[date, dict] = {}
    failures, consecutive, partial, fetched = [], 0, False, 0

    def block(r: date) -> dict:
        if r not in blocks:
            blocks[r] = _fetch_gmo_block(pair.gmo_symbol, r)
        return blocks[r]

    for i, day in enumerate(targets):
        try:
            store: dict[date, dict[int, tuple]] = {}
            for r in (day, day + timedelta(days=1)):             # 前日の夕方(21:00〜)は当日の取得に、当日のNY引けは翌日の取得に入っている
                for (d, minute), row in block(r).items():
                    store.setdefault(d, {})[minute] = row
            a, b = simulate_day(day, store, pair.pip)
            consecutive = 0
            fetched += 1
            out[day] = {"A": a, "B": b}
        except Exception as exc:
            failures.append(f"{day}: {_describe_error(exc)}")
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES or len(failures) > max(10, len(targets) * 0.25):
                partial = True
                break
        for r in [r for r in blocks if r < day - timedelta(days=2)]:
            del blocks[r]
        if (i + 1) % 100 == 0:
            logger.info("[LONDON-ALT] GMO %s %d/%d日(取得%d・失敗%d)", pair.label, i + 1, len(targets), fetched, len(failures))
            _save(_key(pair, "gmo"), out, sorted(empty))
    _save(_key(pair, "gmo"), out, sorted(empty))
    notes = [f"GMO {pair.label}: 営業日{len(all_targets)}日中{len(out)}日(新規取得{fetched}日)" + ("、連続失敗のため途中で停止" if partial else "")] + failures[:3]
    return out, notes, partial


# ---------------------------------------------------------------- 実行・報告

def _plan_trades(results: dict, plan: str) -> list[dict]:
    return [results[d][plan] for d in sorted(results) if results[d][plan] is not None]


def run_london_alt_box(gmo_days: int, fxcm_years: int = 12):
    started = time.monotonic()
    notify(f"🧭 EUR/USD・GBP/USDの別ボックス時間帯(案A:欧州→NY / 案B:広域アジア→ロンドン)の1分足検証を開始します(FXCM {fxcm_years}年ぶん+GMO直近{gmo_days}日)。約2時間かかります(保存があれば短縮)。")
    sections = ["🧭 EUR/USD・GBP/USD 別ボックス時間帯のブレイクアウト(P2・1分足。手数料込みの平均pips)",
                "採用の基準(事前に固定): その案が、EUR/USDとGBP/USDの両方で、5条件をすべて満たす。検証は2案×2通貨=4つで、探索はこの1回だけ。"]
    passed = {"A": [], "B": []}
    for pair in PAIRS:
        fx, notes1, partial1 = collect_fxcm_alt(pair, fxcm_years)
        gmo, notes2, partial2 = collect_gmo_alt(pair, gmo_days)
        if gmo:                                                   # GMOと重なるFXCMの日は除く
            for d in [d for d in fx if d >= min(gmo)]:
                del fx[d]
        for note in notes1 + notes2:
            logger.info("[LONDON-ALT] %s", note)
        sections += ["", f"■{pair.label} 営業日: FXCM {len(fx)}日・GMO {len(gmo)}日"]
        for plan in ("A", "B"):
            lines, ok = evaluate_trades(_plan_trades(fx, plan), _plan_trades(gmo, plan),
                                        f"{min(fx).year}-{max(fx).year}(FXCM)" if fx else "FXCM", f"{min(gmo).year}-(GMO)" if gmo else "GMO")
            sections += [f" {PLAN_TITLES[plan]}"] + lines
            if ok:
                passed[plan].append(pair.label)
        if partial1 or partial2:
            sections.append("  ※取得が途中で止まった期間があります: " + " / ".join(n for n in notes1 + notes2 if "途中で停止" in n))
    both = [p for p in ("A", "B") if len(passed[p]) == len(PAIRS)]
    sections += ["", "■両方の通貨で5条件を満たした案: " + (", ".join(f"案{p}" for p in both) if both else "なし"),
                 f"  案A: {', '.join(passed['A']) or '達成なし'} / 案B: {', '.join(passed['B']) or '達成なし'}",
                 "※EUR/USDとGBP/USDは動きが似ているので、独立した2つの確認ではありません。達成しても偶然の可能性は残ります。",
                 "※手数料(往復0.4pips)は、ドル円の前提の流用で、未確認の仮定。", f"(所要{time.monotonic() - started:.0f}秒)"]
    report = "\n".join(sections)
    for line in report.splitlines():
        logger.info("[LONDON-ALT] %s", line)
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
        run_london_alt_box(gmo_days, fxcm_years)
    except Exception as exc:
        logger.exception("[LONDON-ALT] 検証に失敗しました")
        notify(f"別ボックス時間帯の検証に失敗しました: {_describe_error(exc)}", level="error")


def run_london_alt_box_in_background(gmo_days: int, fxcm_years: int = 12):
    threading.Thread(target=_safe_run, args=(gmo_days, fxcm_years), daemon=True, name="london-alt-box").start()
