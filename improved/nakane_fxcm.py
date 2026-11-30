"""
仲値後のドテン売り(ゴトー日の9:55に売り、10:30に買い戻し)の再現性を、FXCMの公開ローソク足データ(1分足、BID/ASK、
週ごとの圧縮CSV)で確かめる検証。GMOコインのデータ期間(2023年10月28日〜)より前の期間を見る。

使い方: NAKANE_FXCM_YEARS に1以上(最大12)を設定して起動すると、起動後に別スレッドで1回だけ
 1. 2012年から数えてN年ぶんの週ごとのファイル(1年あたり最大53本)を、1本ずつ取得
    (最初に、公式の資料にある例の1本(2017年29週)で、形式を確認する。読めなければ、その場で原因を出して止まる)
 2. 日本時間9:50〜10:40(UTC 0:50〜1:40)の1分ごとの始値(BID/ASK)だけを取り出す
 3. nakane_long と同じ5項目の評価(事前に固定)で、結果をログ([NAKANE-FXCM])とTelegramに出す
を行う(0なら無効。終わったら0に戻すこと)。ライブの取引ロジックには一切手を入れない。

データ: https://candledata.fxcorporate.com/m1/USDJPY/{年}/{週番号}.csv.gz
 (FXCMの公式資料: 2012年1月1日以降、週ごと、時刻はUTC、個人利用でEULAに従う。資料に載っている年は2012〜2018年。
  それ以降のファイルの有無は未確認。404は「ファイルなし」として数える)
 CSVの列名・日時の形式は、資料に書かれていないため、ヘッダーから列を探し、日時の形式は、最初の行から自動で判定する。
 時刻のずれの確認として、ゴトー日の分ごとの平均の値幅が最大の分を出す(仲値の9:55付近になるはず)。

評価の5項目は nakane_long と同じ(ゴトー日の9:55売り→10:30、固定コスト0.8pips込み)。FXCMのスプレッドは参考値
(最も狭い条件の口座に基づく)で、GMOコインとは別の会社のレート。1つのルールの再現を見る検証。
"""

import csv
import gzip
import io
import logging
import threading
import time
from datetime import date, datetime, timedelta

import requests

from improved.jp_calendar import gotobi_days, is_business_day
from improved.nakane_long import (BASE_ENTRY, FIXED_COST_PIPS, M, MINUTES, REQUIRED_MINUTES, build_report, mid)
from improved.nakane_compare import PIP, classify, stats
from improved.notifier import notify
from improved.spread_probe import _describe_error

logger = logging.getLogger(__name__)

URL = "https://candledata.fxcorporate.com/m1/USDJPY/{year}/{week}.csv.gz"
FIRST_YEAR = 2012
PROBE = (2017, 29)                       # 公式の資料にある例の週
REQUEST_SLEEP_SEC = 0.5
RETRY_BACKOFF_SEC = (2, 5, 10)
MAX_CONSECUTIVE_FAILURES = 10            # 404以外の失敗が連続したら止める
MIN_DAYS_FOR_PARTIAL = 120
UTC_START_MIN, UTC_END_MIN = 50, 100     # UTCの0:50〜1:40(日本時間 9:50〜10:40)
DATETIME_FORMATS = ("%m/%d/%Y %H:%M:%S.%f", "%m/%d/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
                    "%d/%m/%Y %H:%M:%S.%f", "%d/%m/%Y %H:%M:%S", "%Y/%m/%d %H:%M:%S.%f", "%Y/%m/%d %H:%M:%S",
                    "%Y%m%d %H:%M:%S.%f", "%Y%m%d %H:%M:%S")


# ---------------------------------------------------------------- CSVの解析

def find_columns(header: list[str]) -> dict:
    """ヘッダーから、日時・BIDの始値・ASKの始値の列を探す。"""
    names = [h.strip().lower().replace(" ", "").replace("_", "") for h in header]
    def idx(*candidates):
        for c in candidates:
            if c in names:
                return names.index(c)
        return None
    cols = {"dt": idx("datetime", "date", "time", "timestamp"), "bid": idx("bidopen", "openbid", "bopen"),
            "ask": idx("askopen", "openask", "aopen")}
    if cols["dt"] is None:
        cols["dt"] = 0
    if cols["bid"] is None or cols["ask"] is None:
        raise ValueError(f"BID/ASKの始値の列が見つかりません(ヘッダー: {header})")
    return cols


def detect_datetime_format(samples: list[str]) -> str:
    """最初の行から、日時の形式を判定する。すべての行が読めて、時刻が増えていく形式を選ぶ。"""
    for fmt in DATETIME_FORMATS:
        try:
            parsed = [datetime.strptime(s.strip(), fmt) for s in samples]
        except ValueError:
            continue
        if all(a <= b for a, b in zip(parsed, parsed[1:])):
            return fmt
    raise ValueError(f"日時の形式を判定できません(例: {samples[:3]})")


def parse_week_file(raw: bytes, fmt_hint: str | None = None):
    """週ファイルのバイト列(gzip)から、{日本時間の日: {日本時間の分: (BID始値, ASK始値)}} を返す。
    戻り値: (データ, 日時の形式, 行数)。"""
    text = gzip.decompress(raw).decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        return {}, fmt_hint, 0
    cols = find_columns(header)
    rows = [r for r in reader if len(r) > max(cols.values())]
    if not rows:
        return {}, fmt_hint, 0
    fmt = fmt_hint
    if fmt is None or not _parses(rows[0][cols["dt"]], fmt):
        fmt = detect_datetime_format([r[cols["dt"]] for r in rows[:200]])
    out: dict[date, dict[int, tuple]] = {}
    for r in rows:
        try:
            t = datetime.strptime(r[cols["dt"]].strip(), fmt)
        except ValueError:
            continue
        minute_utc = t.hour * 60 + t.minute
        if not UTC_START_MIN <= minute_utc <= UTC_END_MIN:
            continue
        day = t.date()                                     # UTC 0時台=日本時間9時台。日付は同じ
        if not is_business_day(day):
            continue
        try:
            bid, ask = float(r[cols["bid"]]), float(r[cols["ask"]])
        except ValueError:
            continue
        out.setdefault(day, {}).setdefault(minute_utc + 9 * 60, (bid, ask))   # 同じ分が重複したら、最初の行を採用
    return out, fmt, len(rows)


def _parses(s: str, fmt: str) -> bool:
    try:
        datetime.strptime(s.strip(), fmt)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------- 取得

class NotFound(Exception):
    """ファイルがない(404)。"""


def fetch_week(year: int, week: int) -> bytes:
    resp = requests.get(URL.format(year=year, week=week), timeout=60)
    if resp.status_code == 404:
        raise NotFound(f"{year}年{week}週")
    resp.raise_for_status()
    return resp.content


def fetch_week_retry(year: int, week: int) -> bytes:
    last_exc = None
    for attempt in range(len(RETRY_BACKOFF_SEC) + 1):
        try:
            return fetch_week(year, week)
        except NotFound:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < len(RETRY_BACKOFF_SEC):
                time.sleep(RETRY_BACKOFF_SEC[attempt])
    raise last_exc


def probe_format():
    """形式の確認: 公式の資料にある例の1本を読み、先頭を記録する。"""
    year, week = PROBE
    raw = fetch_week_retry(year, week)
    text = gzip.decompress(raw).decode("utf-8", errors="replace")
    head = text[:400].replace("\n", " | ")
    logger.info("[NAKANE-FXCM] 形式の確認 %d年%d週: %dバイト 先頭=%s", year, week, len(raw), head)
    try:
        data, fmt, n_rows = parse_week_file(raw)
    except Exception as exc:
        raise RuntimeError(f"ファイルの形式を読めませんでした({_describe_error(exc)})。先頭: {head[:200]}") from exc
    if not data:
        raise RuntimeError(f"形式は読めましたが、日本時間9:50〜10:40の営業日のデータがありません(行数{n_rows})。先頭: {head[:200]}")
    sample_day = sorted(data)[0]
    logger.info("[NAKANE-FXCM] 形式OK 日時形式=%s 行数=%d 例 %s 9:55=%s", fmt, n_rows, sample_day, data[sample_day].get(M(9, 55)))
    return fmt


def fetch_all(years: int, sleep_sec: float = REQUEST_SLEEP_SEC):
    """2012年から数えてyears年ぶんを、1本ずつ取得。戻り値: (データ, メモ, 開始年, 終了年, 途中で止まったか)。"""
    fmt = probe_format()
    first, last = FIRST_YEAR, FIRST_YEAR + years - 1
    data: dict[date, dict] = {}
    failures, missing, files_ok, consecutive, partial = [], 0, 0, 0, False
    total = 0
    for year in range(first, last + 1):
        for week in range(1, 54):
            total += 1
            try:
                raw = fetch_week_retry(year, week)
                consecutive = 0
                part, _, _ = parse_week_file(raw, fmt)
                for day, opens in part.items():
                    data.setdefault(day, {}).update({m: v for m, v in opens.items() if m not in data.get(day, {})})
                files_ok += 1
            except NotFound:
                missing += 1
            except Exception as exc:
                failures.append(f"{year}年{week}週: {_describe_error(exc)}")
                consecutive += 1
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    partial = True
                    break
            time.sleep(sleep_sec)
        logger.info("[NAKANE-FXCM] %d年まで取得(ファイル%d本、なし%d本、失敗%d件、営業日%d日)", year, files_ok, missing, len(failures), len(data))
        if partial:
            break
    data = {d: o for d, o in data.items() if len(o) >= len(MINUTES) * 0.8 and all(m in o for m in REQUIRED_MINUTES)}
    if not data:
        raise RuntimeError(f"使えるデータが1日分もありません(ファイル{files_ok}本、なし{missing}本、失敗{len(failures)}件)"
                           + (": " + " / ".join(failures[:2]) if failures else ""))
    notes = [f"{first}〜{last}年の{total}本中、取得{files_ok}本、ファイルなし{missing}本、失敗{len(failures)}件、使える営業日{len(data)}日"
             + ("、連続失敗のため途中で停止" if partial else "")] + failures[:5]
    return data, notes, first, last, partial


# ---------------------------------------------------------------- 時刻の確認と分析

def alignment_check(data) -> str:
    """ゴトー日の、分ごとの平均の値幅(中値の1分あたりの変化の絶対値、pips)が最大の分を返す。
    仲値(9:55)付近なら、時刻(UTCと日本時間)のずれがないと確認できる。"""
    days = sorted(data)
    g_days = [d for d in days if d in gotobi_days(days[0], days[-1])]
    best = {}
    for minute in range(M(9, 51), M(10, 40) + 1):
        vals = [abs(mid(data[d], minute) - mid(data[d], minute - 1)) / PIP for d in g_days
                if minute in data[d] and minute - 1 in data[d]]
        if vals:
            best[minute] = sum(vals) / len(vals)
    if not best:
        return "確認できませんでした"
    top = sorted(best, key=best.get, reverse=True)[:3]
    return "ゴトー日の1分あたり平均の値幅が大きい分: " + ", ".join(f"{m // 60}:{m % 60:02d}({best[m]:.1f}pips)" for m in top)


def run_nakane_fxcm(years: int):
    started = time.monotonic()
    notify(f"🧪 仲値後のドテン売りの長期検証(FXCM)を開始します(2012年から{years}年ぶん)。最初に形式を確認し、1本ずつ取得します。")
    data, notes, first, last, partial = fetch_all(years)
    for note in notes:
        logger.info("[NAKANE-FXCM] %s", note)
    if partial and len(data) < MIN_DAYS_FOR_PARTIAL:
        raise RuntimeError(f"取得が途中で止まり、分析に必要な{MIN_DAYS_FOR_PARTIAL}日に届きませんでした(取得{len(data)}日): "
                           + " / ".join(notes[1:3]))
    days = sorted(data)
    header = f"USD/JPY 1分足(FXCM) {days[0]}〜{days[-1]} 取得{len(data)}日" + ("【途中で停止。取れた分だけの分析】" if partial else "")
    report = build_report(data, header, source_label="FXCM")
    report += "\n■時刻の確認: " + alignment_check(data)
    if len(notes) > 1:
        report += "\n※取得の問題: " + " / ".join(notes[1:])[:300]
    report += f"\n(所要{time.monotonic() - started:.0f}秒)"
    for line in report.splitlines():
        logger.info("[NAKANE-FXCM] %s", line)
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


def _safe_run(years: int):
    try:
        run_nakane_fxcm(years)
    except Exception as exc:
        logger.exception("[NAKANE-FXCM] 検証に失敗しました")
        notify(f"仲値の長期検証(FXCM)に失敗しました: {_describe_error(exc)}", level="error")


def run_nakane_fxcm_in_background(years: int):
    threading.Thread(target=_safe_run, args=(years,), daemon=True, name="nakane-fxcm").start()
