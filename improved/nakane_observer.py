"""
仲値後のドテン売りの観察ボット(売買しない。価格を記録するだけ)。USD/JPY。

目的: 過去データでは「ゴトー日の9:55に売り、10:30に買い戻す」が、手数料後に+1〜2.5pips前後(長期では+0.8pips)だった。
 実際に約定できたとして、この優位が残るかを、リアルタイムの価格で前向きに確かめる(判断まで約1年)。注文は一切出さない。

記録するもの(日本の銀行営業日ごと。ゴトー日と、それ以外(対照)の両方):
 - GMOコイン外国為替FXの公開API(認証不要)の最新レート(売値BID・買値ASK)を、1秒ごとに記録する。
   ・エントリー付近: 日本時間9:54:20〜9:56:30(UTC 0:54:20〜0:56:30)  ・決済付近: 日本時間10:29:20〜10:31:30(UTC 1:29:20〜1:31:30)
 - 仮想の取引: 9:55:00(+遅れ秒)以降の最初の記録でBIDで売り、10:30:00(+遅れ秒)以降の最初の記録でASKで買い戻す。
   遅れ秒は0・1・2・3・5秒の5通り(発注の遅れで、優位がどれだけ削られるかを見る)。手数料は往復0.4pips(1通貨あたり0.002円/約定)を引く。
 - 時刻は、このサーバーの時計で受信した時刻(NTP同期前提)。取引所の時刻との差(古いレートを受け取っていないか)も記録する。

通知(Telegram): ゴトー日の終了後に、その日の結果と累計(ゴトー日・それ以外)を1通送る。ゴトー日以外は通知しない(累計に含める)。
保存: Redis(REDIS_URL)。無料枠のRedisは再起動で消えるため、結果は通知にも全部入れる(通知が正本)。

限界: サーバーの再起動・デプロイ中の営業日は欠測になる。1秒ごとの記録なので、秒未満のずれは見えない。
 公開APIのレート制限は、ドキュメントに明記がない(1秒1回にとどめる)。実際の約定のスリッページ・拒否は、売買しないので測れない。
 結果をそのまま信じない。年約70回なので、少ない回数で結論を出さない。
"""

import json
import logging
import re
import statistics
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import requests

from improved.jp_calendar import gotobi_days, is_business_day
from improved.nakane_compare import API_FEE_PIPS_PER_FILL, PIP, _redis_client, stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

TICKER_URL = "https://forex-api.coin.z.com/public/v1/ticker"
SYMBOL_FX = "USD_JPY"
ENTRY = (54 * 60 + 20, 56 * 60 + 30)                 # UTCの0:54:20〜0:56:30(秒)
EXIT = (1 * 3600 + 29 * 60 + 20, 1 * 3600 + 31 * 60 + 30)
ENTRY_AT, EXIT_AT = 55 * 60, 1 * 3600 + 30 * 60      # 0:55:00 / 1:30:00(UTC)
LATENCIES = (0, 1, 2, 3, 5)
MAX_PICK_GAP_SEC = 1.6                              # 目標時刻から、これ以上遅れた記録は使わない(再起動・取得失敗の日は欠測にする)
POLL_SEC = 1.0
LOCK_TTL_SEC = 30
RESULTS_KEY = "nakane:obs:results"
RAW_KEY = "nakane:obs:raw:{d}"
LOCK_KEY = "nakane:obs:lock:{d}"
RAW_TTL_SEC = 400 * 86400
_INSTANCE_ID = uuid.uuid4().hex[:8]
_done: set[date] = set()

# テストで差し替えられるように、時計と待機は関数にしておく
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sleep(sec: float) -> None:
    time.sleep(sec)


# ---------------------------------------------------------------- レートの取得

def _parse_ts(text: str) -> float | None:
    """'2018-03-30T12:34:56.789671Z' → UTCのエポック秒。小数部は6桁に丸める。"""
    try:
        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z?$", text.strip())
        if not m:
            return None
        base = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        return base + (float("0." + m.group(2)) if m.group(2) else 0.0)
    except Exception:
        return None


def fetch_quote() -> dict:
    """USD_JPYの最新レート。戻り値: {recv: 受信時刻(エポック秒), ts: 取引所の時刻(エポック秒かNone), bid, ask, status}。"""
    resp = requests.get(TICKER_URL, timeout=4)
    recv = _now().timestamp()
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("status") != 0:
        raise ValueError(f"GMOコインAPIがエラーを返しました: {payload.get('messages')}")
    for row in payload.get("data", []):
        if row.get("symbol") == SYMBOL_FX:
            return {"recv": recv, "ts": _parse_ts(str(row.get("timestamp", ""))), "bid": float(row["bid"]),
                    "ask": float(row["ask"]), "status": str(row.get("status", ""))}
    raise ValueError("ティッカーにUSD_JPYがありません")


# ---------------------------------------------------------------- 保存・排他(Redis。なくても動く)

def _claim(d: date) -> bool:
    """その日の記録を、このインスタンスが担当してよいか。短いロックを、記録中は更新し続ける。"""
    try:
        client = _redis_client()
        if client is None:
            return True
        key = LOCK_KEY.format(d=d)
        if client.set(key, _INSTANCE_ID, nx=True, ex=LOCK_TTL_SEC):
            return True
        return (client.get(key) or b"").decode() == _INSTANCE_ID and bool(client.expire(key, LOCK_TTL_SEC))
    except Exception as exc:
        logger.warning("[OBS] ロックを確認できませんでした(続行します): %s", _describe_error(exc))
        return True


def _save_raw(d: date, which: str, samples: list[dict]) -> None:
    try:
        client = _redis_client()
        if client is None:
            return
        client.hset(RAW_KEY.format(d=d), which, json.dumps([[s["recv"], s["ts"], s["bid"], s["ask"], s["status"]] for s in samples], separators=(",", ":")))
        client.expire(RAW_KEY.format(d=d), RAW_TTL_SEC)
    except Exception as exc:
        logger.warning("[OBS] 記録を保存できませんでした(無視します): %s", _describe_error(exc))


def _load_raw(d: date, which: str) -> list[dict]:
    try:
        client = _redis_client()
        blob = client.hget(RAW_KEY.format(d=d), which) if client else None
        if not blob:
            return []
        return [{"recv": r[0], "ts": r[1], "bid": r[2], "ask": r[3], "status": r[4]} for r in json.loads(blob)]
    except Exception:
        return []


def _has_result(d: date) -> bool:
    try:
        client = _redis_client()
        return bool(client and client.hexists(RESULTS_KEY, str(d)))
    except Exception:
        return False


def _save_result(d: date, result: dict) -> None:
    try:
        client = _redis_client()
        if client is not None:
            client.hset(RESULTS_KEY, str(d), json.dumps(result, separators=(",", ":")))
    except Exception as exc:
        logger.warning("[OBS] 結果を保存できませんでした(通知には入れます): %s", _describe_error(exc))


def _load_results() -> dict[str, dict]:
    try:
        client = _redis_client()
        raw = client.hgetall(RESULTS_KEY) if client else {}
        return {k.decode(): json.loads(v) for k, v in raw.items()}
    except Exception as exc:
        logger.warning("[OBS] 累計を読めませんでした: %s", _describe_error(exc))
        return {}


# ---------------------------------------------------------------- 1日の処理

def _midnight(d: date) -> float:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()


def poll_window(d: date, window: tuple[int, int], which: str) -> list[dict]:
    """windowの間、1秒ごとにレートを記録する。他のインスタンスが担当していたら、すぐ止める。"""
    start, end = _midnight(d) + window[0], _midnight(d) + window[1]
    samples = _load_raw(d, which)                                    # 再起動後は、前の記録に続ける
    failures = 0
    while _now().timestamp() < end:
        t0 = time.monotonic()
        if not _claim(d):
            logger.info("[OBS] 別のインスタンスが記録中のため、%sは記録しません", d)
            return samples
        if _now().timestamp() >= start:
            try:
                samples.append(fetch_quote())
            except Exception as exc:
                failures += 1
                if failures in (1, 10, 50):
                    logger.warning("[OBS] レートを取得できませんでした(%d回目): %s", failures, _describe_error(exc))
        _sleep(max(0.0, POLL_SEC - (time.monotonic() - t0)))
    _save_raw(d, which, samples)
    logger.info("[OBS] %s %s: %d件を記録(失敗%d回)", d, which, len(samples), failures)
    return samples


def _pick(samples: list[dict], target: float):
    for s in samples:                                                # 受信時刻順
        if s["recv"] >= target and s["status"] == "OPEN":
            return s if s["recv"] - target <= MAX_PICK_GAP_SEC else None
    return None


def summarize(d: date, entry_samples: list[dict], exit_samples: list[dict], is_gotobi: bool) -> dict:
    """仮想取引の結果。遅れ秒ごとの手数料後pips、呼値差、受信の遅れを出す。"""
    base = _midnight(d)
    result = {"gotobi": is_gotobi, "n_entry": len(entry_samples), "n_exit": len(exit_samples), "net": {}}
    for lat in LATENCIES:
        e, x = _pick(entry_samples, base + ENTRY_AT + lat), _pick(exit_samples, base + EXIT_AT + lat)
        if e is not None and x is not None:
            result["net"][str(lat)] = round((e["bid"] - x["ask"]) / PIP - 2 * API_FEE_PIPS_PER_FILL, 2)
            if lat == 0:
                result.update(entry_bid=e["bid"], exit_ask=x["ask"], entry_spread=round((e["ask"] - e["bid"]) / PIP, 2),
                              exit_spread=round((x["ask"] - x["bid"]) / PIP, 2))
    lags = [s["recv"] - s["ts"] for s in entry_samples + exit_samples if s.get("ts")]
    if lags:
        result["lag_median"] = round(statistics.median(lags), 2)
    return result


def _cumulative(results: dict[str, dict], gotobi: bool, lat: str = "2") -> str:
    nets = [r["net"][lat] for r in results.values() if r.get("gotobi") == gotobi and lat in r.get("net", {})]
    st = stats(nets) if len(nets) >= 2 else None
    label = "ゴトー日" if gotobi else "ゴトー日以外(対照)"
    if st is None:
        return f"{label}: n{len(nets)}"
    return f"{label}: n{st['n']} 平均{st['mean']:+.1f}pips(勝率{st['win']:.0f}%,t{st['t']:+.1f})"


def format_message(d: date, r: dict, results: dict[str, dict]) -> str:
    kind = "ゴトー日" if r["gotobi"] else "ゴトー日以外"
    if not r["net"]:
        return (f"📝 仲値観察 {d}({kind}): 欠測(エントリー側{r['n_entry']}件・決済側{r['n_exit']}件)。"
                "再起動・取得失敗などで、仮想取引が成立しませんでした")
    nets = " / ".join(f"{lat}秒 {r['net'][str(lat)]:+.1f}" if str(lat) in r["net"] else f"{lat}秒 欠" for lat in LATENCIES)
    lines = [f"📝 仲値観察 {d}({kind})",
             f"9:55 売り(BID {r.get('entry_bid', float('nan')):.3f}) → 10:30 買い戻し(ASK {r.get('exit_ask', float('nan')):.3f})",
             f"手数料後pips(発注の遅れ別): {nets}",
             f"呼値差 9:55 {r.get('entry_spread', float('nan')):.1f} / 10:30 {r.get('exit_spread', float('nan')):.1f}pips、"
             f"受信の遅れ(中央値) {r.get('lag_median', float('nan')):.2f}秒",
             "累計(遅れ2秒・Redis保存分):", "  " + _cumulative(results, True), "  " + _cumulative(results, False)]
    return "\n".join(lines)


def finalize_day(d: date, entry_samples: list[dict], exit_samples: list[dict]) -> dict:
    is_g = d in gotobi_days(d, d)
    result = summarize(d, entry_samples, exit_samples, is_g)
    _save_result(d, result)
    results = _load_results()
    results[str(d)] = result                                         # Redisが空でも、今日のぶんは入れる
    if is_g:                                                          # ゴトー日以外は通知しない(欠測でも。累計に入る)
        notify(format_message(d, result, results))
    logger.info("[OBS] %s %s", d, json.dumps(result, ensure_ascii=False))
    return result


# ---------------------------------------------------------------- 常駐ループ

def _seconds_into_day(now: datetime) -> float:
    return now.timestamp() - _midnight(now.date())


def _tick() -> float:
    """1回ぶんの判断。次に起きるまでの秒数を返す。"""
    now = _now()
    d = now.date()
    if d in _done or not is_business_day(d):
        return 60.0
    if _has_result(d):
        _done.add(d)
        return 60.0
    sec = _seconds_into_day(now)
    if sec < ENTRY[0] - 10:
        return min(30.0, ENTRY[0] - sec - 5)
    if sec < ENTRY[1]:
        if not _claim(d):
            _done.add(d)
            return 60.0
        poll_window(d, ENTRY, "entry")
        return 1.0
    if sec < EXIT[0] - 10:
        return min(30.0, EXIT[0] - sec - 5)
    if sec < EXIT[1]:
        if not _claim(d):
            _done.add(d)
            return 60.0
        poll_window(d, EXIT, "exit")
        finalize_day(d, _load_raw(d, "entry") or [], _load_raw(d, "exit"))
        _done.add(d)
        return 1.0
    # 窓を過ぎた(再起動が遅れた)。記録が足りなければ、欠測として1回だけ残す
    if _claim(d):
        finalize_day(d, _load_raw(d, "entry"), _load_raw(d, "exit"))
    _done.add(d)
    return 60.0


def run_observer_forever() -> None:
    logger.info("[OBS] 仲値観察ボットを開始しました(売買はしません)")
    notify("📝 仲値の観察ボットを開始しました(売買はしません)。営業日の日本時間9:55と10:30付近の価格を記録し、ゴトー日の終了後に結果を通知します。")
    while True:
        try:
            wait = _tick()
        except Exception:
            logger.exception("[OBS] 観察ボットでエラーが起きました(30秒後に続けます)")
            wait = 30.0
        _sleep(wait)


def run_observer_in_background() -> threading.Thread:
    thread = threading.Thread(target=run_observer_forever, daemon=True, name="nakane-observer")
    thread.start()
    return thread
