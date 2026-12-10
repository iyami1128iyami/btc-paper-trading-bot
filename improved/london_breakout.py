"""
ロンドン・ブレイクアウト(東京ボックスのブレイク)の検証。ドル円。

ルール(事前に固定。結果を見てから変えない):
 - ボックス: 東京時間の9:00〜15:00(日本時間)=UTCの0:00〜6:00の、中値の高値と安値。
 - 監視: ロンドンの開始(現地8:00。夏時間を考慮: UTC 7:00または8:00)から4時間のあいだの、15分足。
   15分足の「終値」(中値)がボックスを上に抜けたら買い、下に抜けたら売り。最初のブレイクだけを使う(1日1回まで)。
 - エントリー: ブレイクした足の次の15分足の始値(買いはASK、売りはBID)。
 - 決済: ロンドンクローズ(現地17:00)の15分足の始値(買いはBID、売りはASK)。
 - パターン(3通り): P1 損切りなし / P2 損切り=ボックスの反対側 / P3 P2+トレーリング(+5pipsで有効、幅5pips)。
   トレーリングは、各足の高値(売りは安値)で更新し、次の足から効く(足の中の順序は考えない)。
 - 対象日: 日本の銀行営業日(英国の祝日は除外していない)。
 - コスト: スプレッドは、BID/ASKの約定で自動的に入る。API手数料は、往復0.4pips(1通貨あたり0.002円/約定、最新は未確認)。

データ(2つの期間を、それぞれ別に集計し、合算もする):
 - FXCMの1分足(2012〜2018年。週ごとのCSV。1分足から15分足を作る)
 - GMOコインFXの公開API(1分足のBID/ASK。直近のN日=最大約3年。取得に約35分)

「候補」とみなす条件(5項目すべて。事前に固定):
 1. 合算のt値が2.5以上  2. 2つの期間の平均が、どちらもプラス
 3. 合算を古い順に前半・後半に分けて、両方の平均がプラス
 4. 片道0.5pips悪化(往復1.0pips)でも、合算の平均がプラス
 5. 方向の並べ替え検定(各取引の方向をランダムに入れ替えた平均との比較)で、合算がp<0.01

近似・限界: 15分足の中での値動きの順序は不明(損切りとトレーリングは、足の高値・安値で判定する近似)。
 夏時間の切り替え日は日単位で判定(ロンドンの開始時刻は、切り替え日の1時UTCの前後を区別しない)。
 FXCMのスプレッドは、最も狭い条件の口座に基づく参考値。結果をそのまま信じない。
"""

import csv
import gc
import gzip
import io
import json
import logging
import re
import statistics
import threading
import time
import zlib
from datetime import date, datetime, timedelta, timezone

import requests

import config
from improved import nakane_fxcm as fxcm
from improved.breakout_compare import direction_permutation_p
from improved.jp_calendar import is_business_day
from improved.nakane_compare import API_FEE_PIPS_PER_FILL, DATA_START, FETCH_SLEEP_SEC, PIP, PUBLIC_API, SYMBOL, _redis_client, bootstrap_ci, stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

BAR = 15
BOX_END = 6 * 60                       # UTC 6:00(日本時間15:00)
WATCH_MINUTES = 240
LAST_MINUTE = 17 * 60 + 14             # 17:00の足まで保存する
MIN_BOX_RATIO = 0.6
TRAIL_START_PIPS = 5.0
TRAIL_DISTANCE_PIPS = 5.0
MAX_CONSECUTIVE_FAILURES = 20
MIN_DAYS_FOR_PARTIAL = 120
PATTERNS = (("P1 損切りなし", False, False), ("P2 損切り=ボックス反対側", True, False), ("P3 P2+トレーリング5/5", True, True))


# ---------------------------------------------------------------- 夏時間

def _last_sunday(year: int, month: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def uk_is_bst(day: date) -> bool:
    """英国の夏時間(3月最終日曜〜10月最終日曜)か。日単位の判定。"""
    return _last_sunday(day.year, 3) <= day < _last_sunday(day.year, 10)


def london_open_close_utc(day: date) -> tuple[int, int]:
    """ロンドンの現地8:00と17:00を、UTCの分に直す。"""
    return (7 * 60, 16 * 60) if uk_is_bst(day) else (8 * 60, 17 * 60)


# ---------------------------------------------------------------- 日ごとのデータ(1分足 → ボックスと15分足)

def build_day(minutes: dict[int, tuple]):
    """minutes: {UTCの分: (BID始, BID高, BID安, BID終, ASK始, ASK高, ASK安, ASK終)}。
    戻り値: {"box": (高値, 安値), "bars": {15分足の開始分: 同じ8項目}} または None。"""
    box = [v for m, v in minutes.items() if m < BOX_END]
    if len(box) < BOX_END * MIN_BOX_RATIO:
        return None
    hi = max((v[1] + v[5]) / 2 for v in box)
    lo = min((v[2] + v[6]) / 2 for v in box)
    bars = {}
    for start in range(BOX_END, LAST_MINUTE + 1, BAR):
        rows = [minutes[m] for m in range(start, start + BAR) if m in minutes]
        if not rows:
            continue
        bars[start] = (rows[0][0], max(r[1] for r in rows), min(r[2] for r in rows), rows[-1][3],
                       rows[0][4], max(r[5] for r in rows), min(r[6] for r in rows), rows[-1][7])
    return {"box": (hi, lo), "bars": bars}



# ---------------------------------------------------------------- 縮小したデータの保存(Redis)
# メモリ節約のため、FXCMは週ごとに「ボックス高安+15分足」へ縮め、元の1分足はすぐ捨てる。
# 縮めた結果はRedis(REDIS_URL)にも保存し、再起動後は不足分だけ取得する(失敗しても無視)。
CACHE_KEY_FXCM = "london:cache:v1:fxcm"
CACHE_KEY_GMO = "london:cache:v1:gmo"
CACHE_MAX_BYTES = 8_000_000
CACHE_TTL_SEC = 90 * 86400


def _encode_days(days: dict, empty: list | None = None) -> bytes:
    payload = {"days": {d.isoformat(): {"box": list(v["box"]), "bars": {str(m): list(b) for m, b in v["bars"].items()}} for d, v in days.items()},
               "empty": [d.isoformat() for d in (empty or [])]}
    return zlib.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"), 6)


def _decode_days(blob: bytes):
    raw = json.loads(zlib.decompress(blob).decode("utf-8"))
    days = {date.fromisoformat(d): {"box": tuple(v["box"]), "bars": {int(m): tuple(b) for m, b in v["bars"].items()}} for d, v in raw["days"].items()}
    return days, {date.fromisoformat(d) for d in raw.get("empty", [])}


def load_days_cache(key: str):
    try:
        client = _redis_client()
        blob = client.get(key) if client else None
        if not blob:
            return {}, set()
        days, empty = _decode_days(blob)
        logger.info("[LONDON] 保存済みのデータを読み込みました(%s: %d日)", key.rsplit(":", 1)[-1], len(days))
        return days, empty
    except Exception as exc:
        logger.warning("[LONDON] 保存済みデータを読めませんでした(無視して取得します): %s", _describe_error(exc))
        return {}, set()


def save_days_cache(key: str, days: dict, empty: list | None = None) -> None:
    try:
        client = _redis_client()
        if client is None:
            return
        blob = _encode_days(days, empty)
        if len(blob) > CACHE_MAX_BYTES:
            logger.warning("[LONDON] 保存データが大きすぎるため保存しません(%d bytes)", len(blob))
            return
        client.set(key, blob, ex=CACHE_TTL_SEC)
        logger.info("[LONDON] データを保存しました(%s: %d日、%d bytes)", key.rsplit(":", 1)[-1], len(days), len(blob))
    except Exception as exc:
        logger.warning("[LONDON] データを保存できませんでした(無視します): %s", _describe_error(exc))


# ---------------------------------------------------------------- FXCM(週ごとのCSV)

def _norm(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def find_ohlc_columns(header: list[str]) -> dict:
    names = {_norm(h): i for i, h in enumerate(header)}
    need = ("bidopen", "bidhigh", "bidlow", "bidclose", "askopen", "askhigh", "asklow", "askclose")
    missing = [n for n in need if n not in names]
    if missing:
        raise ValueError(f"必要な列がありません({missing})。ヘッダー: {header}")
    dt = next((names[n] for n in ("datetime", "date", "time", "timestamp") if n in names), 0)
    return {"dt": dt, "ohlc": [names[n] for n in need]}


def parse_week_full(raw: bytes, fmt_hint: str | None = None, last_minute: int = LAST_MINUTE, business_only: bool = True):
    """週ファイル(gzip)から、{UTCの日: {UTCの分: 8項目}}を返す。既定はUTC 0:00〜17:14・日本の営業日のみ(last_minute・business_onlyで広げられる)。"""
    text = gzip.decompress(raw).decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        return {}, fmt_hint, 0
    cols = find_ohlc_columns(header)
    rows = [r for r in reader if len(r) > max(cols["ohlc"] + [cols["dt"]])]
    if not rows:
        return {}, fmt_hint, 0
    fmt = fmt_hint
    if fmt is None or not fxcm._parses(rows[0][cols["dt"]], fmt):
        fmt = fxcm.detect_datetime_format([r[cols["dt"]] for r in rows[:200]])
    out: dict[date, dict[int, tuple]] = {}
    for r in rows:
        try:
            t = datetime.strptime(r[cols["dt"]].strip(), fmt)
        except ValueError:
            continue
        minute = t.hour * 60 + t.minute
        if minute > last_minute or (business_only and not is_business_day(t.date())):
            continue
        try:
            vals = tuple(float(r[i]) for i in cols["ohlc"])
        except ValueError:
            continue
        out.setdefault(t.date(), {}).setdefault(minute, vals)
    return out, fmt, len(rows)


def fetch_fxcm(years: int = 7):
    """FXCMの2012年から数えてyears年ぶん。戻り値: ({UTCの日: build_dayの結果}, メモ, 途中で止まったか)。
    メモリ節約: 1分足は、直近の約1週間ぶんだけ保持し、それより古い日はbuild_dayで縮めて元データを捨てる。"""
    cached, _ = load_days_cache(CACHE_KEY_FXCM)
    last_year = fxcm.FIRST_YEAR + years - 1
    if cached and max(cached) >= date(last_year, 12, 1):
        return cached, [f"FXCM: 保存済みデータを使用、営業日{len(cached)}日"], False
    fmt = fxcm.probe_format()
    days: dict = {}
    raw_days: dict[date, dict[int, tuple]] = {}
    failures, missing, ok, consecutive, partial = [], 0, 0, 0, False

    def finalize(before: date | None):
        for d in sorted(k for k in raw_days if before is None or k < before):
            bd = build_day(raw_days.pop(d))
            if bd is not None:
                days[d] = bd

    for year in range(fxcm.FIRST_YEAR, fxcm.FIRST_YEAR + years):
        for week in range(1, 54):
            try:
                raw = fxcm.fetch_week_retry(year, week)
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
        logger.info("[LONDON] FXCM %d年まで取得(ファイル%d本、なし%d本、失敗%d件、縮小済み%d日)", year, ok, missing, len(failures), len(days))
        if partial:
            break
    finalize(None)
    gc.collect()
    notes = [f"FXCM: ファイル{ok}本(なし{missing}本)、営業日{len(days)}日" + ("、連続失敗のため途中で停止" if partial else "")] + failures[:3]
    if not partial:
        save_days_cache(CACHE_KEY_FXCM, days)
    return days, notes, partial


# ---------------------------------------------------------------- GMOコイン(公開API)

def fetch_gmo_day(day: date, symbol: str = SYMBOL):
    """UTCの日dayについて、{UTCの分: 8項目}を返す。GMOのdayファイルは日本時間6:00〜翌5:59で、UTCの同じ日の0:00〜20:59を含む。"""
    sides = {}
    for side in ("BID", "ASK"):
        resp = requests.get(PUBLIC_API, params={"symbol": symbol, "priceType": side, "interval": "1min", "date": f"{day:%Y%m%d}"}, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("status") != 0:
            raise ValueError(f"GMOコインAPIがエラーを返しました: {payload.get('messages')}")
        rows = {}
        for row in payload.get("data", []):
            t = datetime.fromtimestamp(int(row["openTime"]) / 1000, timezone.utc)
            minute = t.hour * 60 + t.minute
            if t.date() == day and minute <= LAST_MINUTE:
                rows[minute] = (float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]))
        sides[side] = rows
        time.sleep(FETCH_SLEEP_SEC)
    return {m: sides["BID"][m] + sides["ASK"][m] for m in sides["BID"] if m in sides["ASK"]}


def fetch_gmo(days: int):
    today = datetime.now(timezone.utc).date()
    end = today - timedelta(days=1)
    start = max(DATA_START, end - timedelta(days=days - 1))
    all_targets = [d for d in (start + timedelta(days=i) for i in range((end - start).days + 1)) if is_business_day(d)]
    cached, empty = load_days_cache(CACHE_KEY_GMO)
    out = {d: v for d, v in cached.items() if d >= start}
    targets = [d for d in all_targets if d not in out and d not in empty]
    failures, consecutive, partial, fetched = [], 0, False, 0
    for i, day in enumerate(targets):
        try:
            bd = build_day(fetch_gmo_day(day))
            consecutive = 0
            fetched += 1
            if bd is not None:
                out[day] = bd
            else:
                empty.add(day)
        except Exception as exc:
            failures.append(f"{day}: {_describe_error(exc)}")
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES or len(failures) > max(10, len(targets) * 0.25):
                partial = True
                break
        if (i + 1) % 100 == 0:
            logger.info("[LONDON] GMO %d/%d日(取得%d・失敗%d)", i + 1, len(targets), fetched, len(failures))
            save_days_cache(CACHE_KEY_GMO, out, sorted(empty))
    save_days_cache(CACHE_KEY_GMO, out, sorted(empty))
    notes = [f"GMO: 営業日{len(all_targets)}日中{len(out)}日(新規取得{fetched}日)" + ("、連続失敗のため途中で停止" if partial else "")] + failures[:3]
    return out, notes, partial


# ---------------------------------------------------------------- 売買

def trade_day(day: date, dd: dict, use_stop: bool, use_trail: bool):
    hi, lo = dd["box"]
    bars = dd["bars"]
    open_m, close_m = london_open_close_utc(day)
    for m in range(open_m, open_m + WATCH_MINUTES, BAR):
        bar = bars.get(m)
        if bar is None:
            continue
        mid_close = (bar[3] + bar[7]) / 2
        if not (mid_close > hi or mid_close < lo):
            continue
        direction = 1 if mid_close > hi else -1
        entry_m = m + BAR
        if entry_m >= close_m:
            return None
        e_bar, x_bar = bars.get(entry_m), bars.get(close_m)
        if e_bar is None or x_bar is None:
            return None
        entry = e_bar[4] if direction > 0 else e_bar[0]                  # 買い=ASK始値、売り=BID始値
        entry_mid = (e_bar[0] + e_bar[4]) / 2
        exit_price, exit_mid, stopped = (x_bar[0] if direction > 0 else x_bar[4]), (x_bar[0] + x_bar[4]) / 2, False
        stop = (lo if direction > 0 else hi) if use_stop else None
        best = entry
        for k in range(entry_m, close_m, BAR):
            b = bars.get(k)
            if b is None:
                continue
            if stop is not None:
                if direction > 0 and b[2] <= stop:
                    exit_price = b[0] if b[0] <= stop else stop
                    exit_mid, stopped = exit_price + (b[4] - b[0]) / 2, True
                    break
                if direction < 0 and b[5] >= stop:
                    exit_price = b[4] if b[4] >= stop else stop
                    exit_mid, stopped = exit_price - (b[4] - b[0]) / 2, True
                    break
            if use_trail:                                                 # 足の高値(売りは安値)で更新し、次の足から効く
                if direction > 0:
                    best = max(best, b[1])
                    if best - entry >= TRAIL_START_PIPS * PIP:
                        stop = max(stop if stop is not None else -1e9, best - TRAIL_DISTANCE_PIPS * PIP)
                else:
                    best = min(best, b[6])
                    if entry - best >= TRAIL_START_PIPS * PIP:
                        stop = min(stop if stop is not None else 1e9, best + TRAIL_DISTANCE_PIPS * PIP)
        gross = direction * (exit_price - entry) / PIP
        net = gross - 2 * API_FEE_PIPS_PER_FILL
        mid_move = (exit_mid - entry_mid) / PIP
        return {"day": day, "direction": direction, "gross": gross, "net": net, "stopped": stopped,
                "mid_move": mid_move, "cost": direction * mid_move - net}
    return None


def run_pattern(days: dict, use_stop: bool, use_trail: bool) -> list[dict]:
    out = []
    for day in sorted(days):
        t = trade_day(day, days[day], use_stop, use_trail)
        if t is not None:
            out.append(t)
    return out


# ---------------------------------------------------------------- 評価・報告

def _line(label: str, trades: list[dict]) -> str:
    nets = [t["net"] for t in trades]
    st = stats(nets)
    if st["n"] < 2:
        return f"{label}: n{st['n']}"
    half = len(nets) // 2
    return (f"{label}: {st['mean']:+.1f}pips(勝率{st['win']:.0f}%,t{st['t']:+.1f},n{st['n']}) "
            f"前半/後半 {statistics.mean(nets[:half]):+.1f}/{statistics.mean(nets[half:]):+.1f}")


def build_report(fxcm_days: dict, gmo_days: dict, header: str) -> str:
    lines = [header,
             f"営業日: FXCM {len(fxcm_days)}日・GMO {len(gmo_days)}日 / 表記: 手数料込みの平均pips(勝率,t値,取引数)",
             f"ロンドン開始(UTC): 夏時間7:00・冬時間8:00 / 例 2024-07-01={london_open_close_utc(date(2024, 7, 1))} 2024-01-08={london_open_close_utc(date(2024, 1, 8))}"]
    candidates = []
    for name, use_stop, use_trail in PATTERNS:
        t_fx, t_gmo = run_pattern(fxcm_days, use_stop, use_trail), run_pattern(gmo_days, use_stop, use_trail)
        pooled = sorted(t_fx + t_gmo, key=lambda t: t["day"])
        lines += ["", f"■{name}", "  " + _line("2012-18(FXCM)", t_fx), "  " + _line("2023-(GMO)", t_gmo), "  " + _line("合算", pooled)]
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
    lines += ["", "■事前に決めた5条件をすべて満たした候補: " + (", ".join(candidates) if candidates else "なし"),
              "※3パターン×2期間を見た結果。達成しても偶然の可能性は残る。15分足の近似。英国の祝日は除外していない。"]
    return "\n".join(lines)


def run_london(gmo_days: int):
    started = time.monotonic()
    notify(f"🧪 ロンドン・ブレイクアウトの検証を開始します(FXCM 2012〜2018年と、GMO直近{gmo_days}日)。取得に約40分かかります。")
    fxcm_days, notes1, partial1 = fetch_fxcm(7)
    gmo, notes2, partial2 = fetch_gmo(gmo_days)
    for note in notes1 + notes2:
        logger.info("[LONDON] %s", note)
    if len(fxcm_days) < MIN_DAYS_FOR_PARTIAL or len(gmo) < MIN_DAYS_FOR_PARTIAL:
        raise RuntimeError(f"取得できた営業日が少なすぎます(FXCM {len(fxcm_days)}日・GMO {len(gmo)}日): " + " / ".join(notes1 + notes2)[:300])
    report = build_report(fxcm_days, gmo, "USD/JPY ロンドン・ブレイクアウト(東京ボックス)")
    if partial1 or partial2:
        report += "\n※取得が途中で止まった期間があります: " + " / ".join(n for n in notes1 + notes2 if "途中で停止" in n)
    report += f"\n(所要{time.monotonic() - started:.0f}秒)"
    for line in report.splitlines():
        logger.info("[LONDON] %s", line)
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


def _safe_run(gmo_days: int):
    try:
        run_london(gmo_days)
    except Exception as exc:
        logger.exception("[LONDON] 検証に失敗しました")
        notify(f"ロンドン・ブレイクアウトの検証に失敗しました: {_describe_error(exc)}", level="error")


def run_london_in_background(gmo_days: int):
    threading.Thread(target=_safe_run, args=(gmo_days,), daemon=True, name="london-breakout").start()
