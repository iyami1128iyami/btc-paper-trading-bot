"""
ロンドン・ブレイクアウト(東京ボックス)の前向き観察ボット(売買しない)。USD/JPY。

目的: 過去の検証(15分足・1分足とも、5条件を満たす候補なし。P1・P2とも手数料後+2.3pips、t+2.1・+2.3)で見えた弱い優位が、
 検証の後のデータ(FORWARD_START以降。ルールを固定したあとの、未使用の期間)でも出るかを、前向きに確かめる。注文は一切出さない。

やること: 毎営業日の終了後(UTC 17:30)に、GMOコイン外国為替FXの公開API(認証不要)から、その日の1分足(BID・ASK)を取得し、
 1分足での検証(london_1min.py)と同じルール・同じコードで、仮想取引を計算する。
   ルール: ボックス=UTC 0:00〜6:00の中値の高安。ロンドン開始(夏7:00・冬8:00 UTC)から4時間、15分足の終値がボックスを抜けたら、その方向。
          エントリー=次の15分の最初の1分足の始値(買いはASK、売りはBID)。決済=ロンドンクローズ(夏16:00・冬17:00 UTC)の最初の1分足の始値。
          P1=損切りなし / P2=損切り=ボックスの反対側(1分足の高値・安値で判定)。手数料は往復0.4pips。
 起動時・再起動時に、FORWARD_START以降で結果のない営業日を、さかのぼって取得する(再起動・デプロイで欠測にならない)。
 週の最終営業日の終了後に、その週の日別の結果と累計を1通、Telegramに通知する(通知が正本。Redisは無料枠だと再起動で消えるが、取得し直せる)。

限界: 実際の約定(スリッページ・拒否・損切りの滑り・通信の遅れ)は測れない。あくまで、新しいデータでの再計算である。
 英国の祝日は除外していない。年約150回なので、少ない回数で結論を出さない(判断は、取引数が150回前後、約1年以降)。
"""

import json
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone

from improved.jp_calendar import is_business_day
from improved.london_1min import _dec_trade, _enc_trade, day_results
from improved.london_breakout import fetch_gmo_day, london_open_close_utc
from improved.nakane_compare import _redis_client, stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

FORWARD_START = date(2026, 12, 8)                    # 起点(ルール固定後の最初の営業日)
RUN_AFTER_SEC = 17 * 3600 + 30 * 60                  # 毎営業日、UTC 17:30以降に、その日を処理する
BACKFILL_MAX_DAYS = 400
RETRY_SEC = 600
WEEKLY_RECENT_DAYS = 10                              # これより古い週の週報は、さかのぼって送らない
RESULTS_KEY = "london:fwd:results"
WEEKLY_KEY = "london:fwd:weekly:{d}"

_results: dict[date, dict] = {}
_next_try: dict[date, float] = {}
_weekly_sent: set[date] = set()
_failures: dict[date, int] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sleep(sec: float) -> None:
    time.sleep(sec)


# ---------------------------------------------------------------- 保存(Redis。なくても動く)

def _load_results() -> None:
    try:
        client = _redis_client()
        raw = client.hgetall(RESULTS_KEY) if client else {}
        for k, v in raw.items():
            d, r = date.fromisoformat(k.decode()), json.loads(v)
            _results[d] = {"status": r["status"], "p1": _dec_trade(r.get("p1")), "p2": _dec_trade(r.get("p2"))}
        if raw:
            logger.info("[LDN-OBS] 保存済みの結果を読み込みました(%d日)", len(raw))
    except Exception as exc:
        logger.warning("[LDN-OBS] 保存済みの結果を読めませんでした(取得し直します): %s", _describe_error(exc))


def _save_result(d: date, r: dict) -> None:
    try:
        client = _redis_client()
        if client is not None:
            client.hset(RESULTS_KEY, str(d), json.dumps({"status": r["status"], "p1": _enc_trade(r["p1"]), "p2": _enc_trade(r["p2"])}, separators=(",", ":")))
    except Exception as exc:
        logger.warning("[LDN-OBS] 結果を保存できませんでした(無視します): %s", _describe_error(exc))


def _claim_weekly(week_end: date) -> bool:
    if week_end in _weekly_sent:
        return False
    _weekly_sent.add(week_end)
    try:
        client = _redis_client()
        if client is not None:
            return bool(client.set(WEEKLY_KEY.format(d=week_end), "1", nx=True, ex=30 * 86400))
    except Exception as exc:
        logger.warning("[LDN-OBS] 週報の重複確認ができませんでした(続行します): %s", _describe_error(exc))
    return True


# ---------------------------------------------------------------- 1日の処理

def process_day(d: date, today: date):
    """dの1分足を取得して、仮想取引を計算し、結果を保存する。取得できなければNone(あとで再試行)。"""
    try:
        minutes = fetch_gmo_day(d)
    except Exception as exc:
        _failures[d] = _failures.get(d, 0) + 1
        if _failures[d] in (1, 5, 20):
            logger.warning("[LDN-OBS] %sの1分足を取得できませんでした(%d回目): %s", d, _failures[d], _describe_error(exc))
        return None
    _, close_m = london_open_close_utc(d)
    if not minutes or max(minutes) < close_m:
        if d >= today:
            return None                                   # 当日で、まだデータがそろっていない
        r = {"status": "missing", "p1": None, "p2": None}
    else:
        day = day_results(d, minutes)
        r = {"status": "nobox", "p1": None, "p2": None} if day is None else {"status": "ok", "p1": day["p1_1"], "p2": day["p2_1"]}
    _results[d] = r
    _save_result(d, r)
    logger.info("[LDN-OBS] %s %s P1=%s P2=%s", d, r["status"], None if r["p1"] is None else round(r["p1"]["net"], 2), None if r["p2"] is None else round(r["p2"]["net"], 2))
    return r


# ---------------------------------------------------------------- 週報

def _next_business_day(d: date) -> date:
    n = d + timedelta(days=1)
    while not is_business_day(n):
        n += timedelta(days=1)
    return n


def _fwd_line(key: str) -> str:
    trades = [r[key] for _, r in sorted(_results.items()) if r["status"] == "ok" and r[key] is not None]
    nets = [t["net"] for t in trades]
    name = "P1(損切りなし)" if key == "p1" else "P2(損切り=ボックス反対側)"
    if len(nets) < 2:
        return f"  {name}: n{len(nets)}"
    st = stats(nets)
    extra = f"、損切り{sum(1 for t in trades if t['stopped']) / len(trades) * 100:.0f}%" if key == "p2" else ""
    return f"  {name}: n{st['n']} 平均{st['mean']:+.1f}pips(勝率{st['win']:.0f}%,t{st['t']:+.1f}){extra}"


def _day_line(d: date) -> str:
    r = _results.get(d)
    label = f"{d.month}/{d.day}"
    if r is None or r["status"] in ("missing", "nobox"):
        return f"{label} 欠測"
    if r["p1"] is None:
        return f"{label} 取引なし"
    side = "買い" if r["p1"]["direction"] > 0 else "売り"
    p2 = r["p2"]
    stop = "(損切り)" if p2 is not None and p2["stopped"] else ""
    return f"{label} {side} P1 {r['p1']['net']:+.1f} / P2 {p2['net']:+.1f}{stop}" if p2 else f"{label} {side} P1 {r['p1']['net']:+.1f}"


def send_weekly(week_end: date) -> None:
    days = _week_days(week_end)
    lines = [f"📝 ロンドン観察(週報) {days[0]}〜{week_end}", "日別(手数料後pips): " + " | ".join(_day_line(d) for d in days),
             "累計(前向き・FORWARD_START以降):", _fwd_line("p1"), _fwd_line("p2"),
             "参考(過去検証2012〜2026): P1・P2とも+2.3pips(t+2.1・+2.3)。事前基準t≥2.5には届いていない",
             "※売買はしていません。実際の約定のずれは測れません。判断は取引150回前後(約1年)から"]
    notify("\n".join(lines))


# ---------------------------------------------------------------- 常駐ループ

def _week_days(week_end: date) -> list[date]:
    monday = week_end - timedelta(days=week_end.weekday())
    return [d for d in (monday + timedelta(days=i) for i in range(7)) if FORWARD_START <= d <= week_end and is_business_day(d)]


def _maybe_weekly(today: date) -> None:
    """週の最終営業日の結果がそろった週について、週報を1回だけ送る。取得に何度も失敗している日は、欠測として待たずに送る。"""
    for d in sorted(_results):
        if (today - d).days > WEEKLY_RECENT_DAYS or _next_business_day(d).isocalendar()[:2] == d.isocalendar()[:2]:
            continue
        if any(x not in _results and _failures.get(x, 0) < 3 for x in _week_days(d)):
            continue                                       # 同じ週に、まだ取得中の日がある
        if _claim_weekly(d):
            send_weekly(d)


def _cycle() -> float:
    now = _now()
    today = now.date()
    sec = now.timestamp() - datetime(today.year, today.month, today.day, tzinfo=timezone.utc).timestamp()
    last = today if sec >= RUN_AFTER_SEC else today - timedelta(days=1)
    first = max(FORWARD_START, last - timedelta(days=BACKFILL_MAX_DAYS))
    todo = [d for d in (first + timedelta(days=i) for i in range((last - first).days + 1))
            if is_business_day(d) and d not in _results and _next_try.get(d, 0.0) <= now.timestamp()]
    for d in todo:
        if process_day(d, today) is None:
            _next_try[d] = _now().timestamp() + RETRY_SEC
    _maybe_weekly(today)
    return 60.0


def run_observer_forever() -> None:
    logger.info("[LDN-OBS] ロンドン観察ボットを開始しました(売買はしません)")
    notify(f"📝 ロンドン・ブレイクアウトの前向き観察を開始しました(売買はしません)。起点は{FORWARD_START}。"
           "毎営業日の終了後(UTC 17:30)にその日の1分足で仮想取引を計算し、週の最終営業日に週報を通知します。")
    _load_results()
    while True:
        try:
            wait = _cycle()
        except Exception:
            logger.exception("[LDN-OBS] 観察ボットでエラーが起きました(60秒後に続けます)")
            wait = 60.0
        _sleep(wait)


def run_observer_in_background() -> threading.Thread:
    thread = threading.Thread(target=run_observer_forever, daemon=True, name="london-observer")
    thread.start()
    return thread
