"""
設定ファイル

ボット全体で使用される定数をここで一元管理。
環境変数の値が不正な場合は、起動時にわかりやすいエラーメッセージで止める
(例: 数値のつもりが空文字列になっている、範囲外の値になっている等)。
"""

import os

from dotenv import load_dotenv

load_dotenv()


def _get_int(name: str, default: str) -> int:
    raw = os.getenv(name, default)
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"環境変数 {name} は整数で指定してください(現在の値: {raw!r})") from exc


def _get_float(name: str, default: str) -> float:
    raw = os.getenv(name, default)
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"環境変数 {name} は数値で指定してください(現在の値: {raw!r})") from exc


# ========== 価格取得API設定(CoinGecko) ==========
SYMBOL = os.getenv("SYMBOL", "BTCUSDT")
# INTERVAL: CoinGecko移行に伴い現在未使用(以前のBinance APIでの名残)。
# CoinGeckoはローソク足間隔を指定できず、取得期間に応じて自動で粒度が決まる。
INTERVAL = os.getenv("INTERVAL", "5m")

# ========== 売買パラメータ ==========
FETCH_INTERVAL_SEC = _get_int("FETCH_INTERVAL_SEC", "60")  # API呼び出し間隔(秒)
INITIAL_BALANCE_USDT = _get_float("INITIAL_BALANCE_USDT", "1000.0")  # 初期資金(USDT)
TRADE_RATIO = _get_float("TRADE_RATIO", "0.95")  # 1回の売買で使用する残高の割合(0.0〜1.0)

if FETCH_INTERVAL_SEC <= 0:
    raise RuntimeError(f"FETCH_INTERVAL_SEC は正の整数にしてください(現在の値: {FETCH_INTERVAL_SEC})")
if INITIAL_BALANCE_USDT <= 0:
    raise RuntimeError(f"INITIAL_BALANCE_USDT は正の数値にしてください(現在の値: {INITIAL_BALANCE_USDT})")
if not 0 < TRADE_RATIO <= 1:
    raise RuntimeError(f"TRADE_RATIO は0より大きく1以下にしてください(現在の値: {TRADE_RATIO})")

# ========== 戦略パラメータ ==========
SHORT_WINDOW = _get_int("SHORT_WINDOW", "5")  # 短期移動平均の期間
LONG_WINDOW = _get_int("LONG_WINDOW", "20")  # 長期移動平均の期間
RSI_PERIOD = _get_int("RSI_PERIOD", "14")  # RSIの計算期間
ADX_PERIOD = _get_int("ADX_PERIOD", "14")  # ADX(トレンド強度)の計算期間
ADX_THRESHOLD = _get_float("ADX_THRESHOLD", "25.0")  # この値未満はレンジ相場とみなし取引を見送る
CONFIRMATION_BARS = _get_int("CONFIRMATION_BARS", "2")  # シグナルが継続しているか確認する本数(ダマシ対策)
# 通常シグナルでの決済に必要な最低利益(%)。往復手数料で負けないための下限の目安。
# 多くの取引所のテイカー手数料(片道0.1〜0.15%程度)を踏まえ、往復分を確実に
# 上回るよう0.3%をデフォルトにしている。ストップロス/テイクプロフィット/
# トレーリングストップはこの値と独立して機能する(利益の有無を問わず発動する)。
MIN_PROFIT_PCT_TO_EXIT = _get_float("MIN_PROFIT_PCT_TO_EXIT", "0.3")

# トレーリングストップ: 含み益がTRAILING_STOP_ACTIVATION_PCTに達すると有効化され、
# 以降は「最高値からTRAILING_STOP_PCT下落」で自動決済する。伸びているトレンドには
# 乗り続けつつ、反転したら早めに利益を確定させるための仕組み。
TRAILING_STOP_ACTIVATION_PCT = _get_float("TRAILING_STOP_ACTIVATION_PCT", "1.0")
TRAILING_STOP_PCT = _get_float("TRAILING_STOP_PCT", "0.5")

if SHORT_WINDOW <= 0 or LONG_WINDOW <= 0:
    raise RuntimeError("SHORT_WINDOW / LONG_WINDOW は正の整数にしてください")
if ADX_PERIOD <= 0:
    raise RuntimeError(f"ADX_PERIOD は正の整数にしてください(現在の値: {ADX_PERIOD})")
if not 0 <= ADX_THRESHOLD <= 100:
    raise RuntimeError(f"ADX_THRESHOLD は0〜100の範囲にしてください(現在の値: {ADX_THRESHOLD})")
if CONFIRMATION_BARS < 1:
    raise RuntimeError(f"CONFIRMATION_BARS は1以上の整数にしてください(現在の値: {CONFIRMATION_BARS})")
if MIN_PROFIT_PCT_TO_EXIT < 0:
    raise RuntimeError(f"MIN_PROFIT_PCT_TO_EXIT は0以上にしてください(現在の値: {MIN_PROFIT_PCT_TO_EXIT})")
if TRAILING_STOP_ACTIVATION_PCT < 0:
    raise RuntimeError(
        f"TRAILING_STOP_ACTIVATION_PCT は0以上にしてください(現在の値: {TRAILING_STOP_ACTIVATION_PCT})"
    )
if TRAILING_STOP_PCT <= 0:
    raise RuntimeError(f"TRAILING_STOP_PCT は正の数値にしてください(現在の値: {TRAILING_STOP_PCT})")
if SHORT_WINDOW >= LONG_WINDOW:
    raise RuntimeError(
        f"SHORT_WINDOW({SHORT_WINDOW})はLONG_WINDOW({LONG_WINDOW})より小さくしてください"
        f"(短期移動平均は長期移動平均より短い期間である必要があります)"
    )
if LONG_WINDOW < RSI_PERIOD:
    # 致命的ではないが、このままだとRSIが常にNoneになりBUY/SELLが一切発生しなくなるため、
    # 気づきにくい「無言の不具合」を防ぐために警告だけ出しておく。
    import logging

    logging.getLogger(__name__).warning(
        "LONG_WINDOW(%s)がRSI_PERIOD(%s)未満です。"
        "RSIが計算できる本数に達するまでシグナルが一切発生しません。",
        LONG_WINDOW, RSI_PERIOD,
    )

# ========== 取引モード ==========
# "paper": 内部シミュレーションのみ(今まで通り、実際の注文は出ない)
# "demo": Binance Testnet(仮想資金、実際にAPI経由で注文を出す)に接続する
TRADING_MODE = os.getenv("TRADING_MODE", "paper")
if TRADING_MODE not in ("paper", "demo"):
    raise RuntimeError(f"TRADING_MODE は 'paper' か 'demo' にしてください(現在の値: {TRADING_MODE!r})")

# ========== Binance Testnet(TRADING_MODE=demo の場合のみ使用) ==========
BINANCE_API_KEY = os.getenv("BINANCE_API_KEY")
BINANCE_API_SECRET = os.getenv("BINANCE_API_SECRET")
BINANCE_BASE_URL = os.getenv("BINANCE_BASE_URL", "https://testnet.binance.vision")

if TRADING_MODE == "demo" and not (BINANCE_API_KEY and BINANCE_API_SECRET):
    raise RuntimeError(
        "TRADING_MODE=demo には BINANCE_API_KEY と BINANCE_API_SECRET の両方が必要です"
    )

# デモトレードで「自分の持ち金」とみなす仮想の資金(USDT)。
# Binance Testnetの口座には多額のテスト用資金が自動付与されるため、それをそのまま
# 使うと本番運用の金額感と懸け離れてしまう。実際の注文はAPIで本物を出しつつ、
# 「いくら使うか」の計算だけはこの金額を基準にした自前の帳簿で行う。
DEMO_CAPITAL_USDT = _get_float("DEMO_CAPITAL_USDT", "100.0")
if TRADING_MODE == "demo" and DEMO_CAPITAL_USDT <= 0:
    raise RuntimeError(f"DEMO_CAPITAL_USDT は正の数値にしてください(現在の値: {DEMO_CAPITAL_USDT})")

# ========== 診断 ==========
# 1に設定して起動すると、起動時に1回だけ、国内取引所などの公開APIにこのサーバーから
# 到達できるかを確認してログ・Telegramに出す(口座開設前の確認用。通常は未設定のままにする)。
RUN_EXCHANGE_DIAG = os.getenv("RUN_EXCHANGE_DIAG") == "1"

# 1以上にすると、起動後その分数のあいだ、国内取引所(bitFlyer/GMOコイン/bitbank)のBTC/JPYの
# 売買差(スプレッド)を測定し、結果をログ・Telegramに出す(口座開設前の比較用)。0なら無効。
SPREAD_PROBE_MINUTES = _get_int("SPREAD_PROBE_MINUTES", "0")
if not 0 <= SPREAD_PROBE_MINUTES <= 180:
    raise RuntimeError(f"SPREAD_PROBE_MINUTES は0〜180の整数にしてください(現在の値: {SPREAD_PROBE_MINUTES})")

# 1以上にすると、起動後その日数ぶんの5分足(国内取引所のBTC/JPY)で、損切り幅などの決済ルールを
# 比べるバックテストを1回実行し、結果をログ・Telegramに出す(戦略の見直し用)。0なら無効。
BACKTEST_COMPARE_DAYS = _get_int("BACKTEST_COMPARE_DAYS", "0")
if not 0 <= BACKTEST_COMPARE_DAYS <= 180:
    raise RuntimeError(f"BACKTEST_COMPARE_DAYS は0〜180の整数にしてください(現在の値: {BACKTEST_COMPARE_DAYS})")

# 1以上にすると、起動後その年数ぶんの日足(bitbankのJPY銘柄)で、「直近で上がった銘柄を買う」戦略の
# 検証を1回実行し、結果をログ・Telegramに出す。0なら無効。
MOMENTUM_BACKTEST_YEARS = _get_int("MOMENTUM_BACKTEST_YEARS", "0")
if not 0 <= MOMENTUM_BACKTEST_YEARS <= 8:
    raise RuntimeError(f"MOMENTUM_BACKTEST_YEARS は0〜8の整数にしてください(現在の値: {MOMENTUM_BACKTEST_YEARS})")

# 1以上にすると、起動後その日数ぶんの5分足と、8年ぶんの日足(bitbankのBTC/JPY)で、
# 「レンジは持たない・上昇はロング・下降はショート」の検証を1回実行し、結果をログ・Telegramに出す。0なら無効。
LONGSHORT_BACKTEST_DAYS = _get_int("LONGSHORT_BACKTEST_DAYS", "0")
if not 0 <= LONGSHORT_BACKTEST_DAYS <= 180:
    raise RuntimeError(f"LONGSHORT_BACKTEST_DAYS は0〜180の整数にしてください(現在の値: {LONGSHORT_BACKTEST_DAYS})")

# 1以上にすると、起動後その日数ぶんのUSD/JPY 1分足(GMOコインFXの公開API)で、仲値トレードの検証を1回実行し、
# 結果をログ・Telegramに出す(データ取得に約25〜40分)。0なら無効。
NAKANE_BACKTEST_DAYS = _get_int("NAKANE_BACKTEST_DAYS", "0")
if not 0 <= NAKANE_BACKTEST_DAYS <= 1100:
    raise RuntimeError(f"NAKANE_BACKTEST_DAYS は0〜1100の整数にしてください(現在の値: {NAKANE_BACKTEST_DAYS})")

# 仲値トレード検証の種類: "robust"=ゴトー日のドテン売りの頑健性の深掘り、"full"=最初の全体の検証
NAKANE_MODE = os.getenv("NAKANE_MODE", "robust")
if NAKANE_MODE not in ("robust", "full"):
    raise RuntimeError(f"NAKANE_MODE は robust か full にしてください(現在の値: {NAKANE_MODE})")

# 1以上にすると、起動後その日数ぶんのUSD/JPY 1分足(GMOコインFXの公開API)を5分足にまとめて、
# ブレイクアウト戦略(東京ボックス・オープニングレンジ・前日高安)の検証を1回実行し、結果をログ・Telegramに出す
# (データ取得に約35分)。0なら無効。
BREAKOUT_BACKTEST_DAYS = _get_int("BREAKOUT_BACKTEST_DAYS", "0")
if not 0 <= BREAKOUT_BACKTEST_DAYS <= 1100:
    raise RuntimeError(f"BREAKOUT_BACKTEST_DAYS は0〜1100の整数にしてください(現在の値: {BREAKOUT_BACKTEST_DAYS})")

# 1以上にすると、起動後、2023年10月27日から遡るその年数ぶんのUSD/JPYティック(Dukascopyの公開データ)で、
# 仲値後のドテン売りの再現性の検証を1回実行し、結果をログ・Telegramに出す。0なら無効。
NAKANE_LONG_YEARS = _get_int("NAKANE_LONG_YEARS", "0")
if not 0 <= NAKANE_LONG_YEARS <= 12:
    raise RuntimeError(f"NAKANE_LONG_YEARS は0〜12の整数にしてください(現在の値: {NAKANE_LONG_YEARS})")

# 1以上にすると、起動後、2012年から数えてその年数ぶんのUSD/JPY 1分足(FXCMの公開データ、週ごとのファイル)で、
# 仲値後のドテン売りの再現性の検証を1回実行し、結果をログ・Telegramに出す。0なら無効。
NAKANE_FXCM_YEARS = _get_int("NAKANE_FXCM_YEARS", "0")
if not 0 <= NAKANE_FXCM_YEARS <= 12:
    raise RuntimeError(f"NAKANE_FXCM_YEARS は0〜12の整数にしてください(現在の値: {NAKANE_FXCM_YEARS})")

# 1以上にすると、起動後、ロンドン・ブレイクアウト(東京ボックスのブレイク)の検証を1回実行する。
# 値は、GMOコインの1分足を取得する日数(最大1100)。FXCMの2012〜2018年と合わせて検証し、結果をログ・Telegramに出す
# (取得に約40分)。0なら無効。
LONDON_BREAKOUT_DAYS = _get_int("LONDON_BREAKOUT_DAYS", "0")
if not 0 <= LONDON_BREAKOUT_DAYS <= 1100:
    raise RuntimeError(f"LONDON_BREAKOUT_DAYS は0〜1100の整数にしてください(現在の値: {LONDON_BREAKOUT_DAYS})")

# 1以上にすると、起動後、ロンドン・ブレイクアウトの「1分足での厳密検証」を1回実行する(損切りを1分足で判定。P1・P2のみ)。
# 値は、GMOコインの1分足を取得する日数(最大1100)。FXCMの2012〜2018年と合わせて検証する(約40分)。0なら無効。
# LONDON_BREAKOUT_DAYSと同時に有効にしない(メモリが足りなくなる)。
# LONDON_1MIN_FXCM_YEARS は、FXCMを2012年から数えて何年ぶん使うか(既定12=2012〜2023年。前回の空白だった2019〜2022年を含む)。GMOと重なる日は自動で除外する。
LONDON_1MIN_FXCM_YEARS = _get_int("LONDON_1MIN_FXCM_YEARS", "12")
if not 1 <= LONDON_1MIN_FXCM_YEARS <= 12:
    raise RuntimeError(f"LONDON_1MIN_FXCM_YEARS は1〜12の整数にしてください(現在の値: {LONDON_1MIN_FXCM_YEARS})")
LONDON_1MIN_DAYS = _get_int("LONDON_1MIN_DAYS", "0")
if not 0 <= LONDON_1MIN_DAYS <= 1100:
    raise RuntimeError(f"LONDON_1MIN_DAYS は0〜1100の整数にしてください(現在の値: {LONDON_1MIN_DAYS})")
if LONDON_1MIN_DAYS > 0 and LONDON_BREAKOUT_DAYS > 0:
    raise RuntimeError("LONDON_1MIN_DAYS と LONDON_BREAKOUT_DAYS は同時に有効にできません。どちらかを0にしてください")

# 1にすると、仲値後のドテン売りの「観察ボット」を常駐させる(売買はしない。USD/JPYの価格を記録するだけ)。
# 営業日の日本時間9:55と10:30付近のBID/ASKを1秒ごとに記録し、ゴトー日の終了後にTelegramへ結果と累計を通知する。0なら無効。
NAKANE_OBSERVE = _get_int("NAKANE_OBSERVE", "0")
if NAKANE_OBSERVE not in (0, 1):
    raise RuntimeError(f"NAKANE_OBSERVE は0か1にしてください(現在の値: {NAKANE_OBSERVE})")

# 1以上にすると、起動後、ロンドン・ブレイクアウト(P2)の負け原因の診断(ボックス幅別・曜日別・時間帯別・ゴトー日別)を1回実行する(観察のみ)。
# 値はGMOコインの1分足を取得する日数(最大1100)。FXCMの年数は LONDON_1MIN_FXCM_YEARS を使う。0なら無効。
# LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYSと同時に有効にしない(メモリが足りなくなる)。
LONDON_DIAG_DAYS = _get_int("LONDON_DIAG_DAYS", "0")
if not 0 <= LONDON_DIAG_DAYS <= 1100:
    raise RuntimeError(f"LONDON_DIAG_DAYS は0〜1100の整数にしてください(現在の値: {LONDON_DIAG_DAYS})")
if LONDON_DIAG_DAYS > 0 and (LONDON_1MIN_DAYS > 0 or LONDON_BREAKOUT_DAYS > 0):
    raise RuntimeError("LONDON_DIAG_DAYS は LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYS と同時に有効にできません。どれか1つだけにしてください")

# 1以上にすると、起動後、EUR/USD・GBP/USDでのロンドン・ブレイクアウト(P2・1分足。ドル円と同一ルール)の検証を1回実行する。
# 値はGMOコインの1分足を取得する日数(最大1100)。FXCMの年数は LONDON_1MIN_FXCM_YEARS を使う。0なら無効。
# LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYS・LONDON_DIAG_DAYSと同時に有効にしない(メモリが足りなくなる)。
LONDON_MULTI_DAYS = _get_int("LONDON_MULTI_DAYS", "0")
if not 0 <= LONDON_MULTI_DAYS <= 1100:
    raise RuntimeError(f"LONDON_MULTI_DAYS は0〜1100の整数にしてください(現在の値: {LONDON_MULTI_DAYS})")
# LONDON_MULTI_PAIRS は、検証する通貨ペア(カンマ区切り。既定 EURUSD,GBPUSD)。使える名前: EURUSD, GBPUSD, EURJPY, GBPJPY, AUDJPY。
_LONDON_MULTI_ALLOWED = ("EURUSD", "GBPUSD", "EURJPY", "GBPJPY", "AUDJPY")
LONDON_MULTI_PAIRS = tuple(x.strip().upper() for x in os.getenv("LONDON_MULTI_PAIRS", "EURUSD,GBPUSD").split(",") if x.strip())
if not LONDON_MULTI_PAIRS or any(x not in _LONDON_MULTI_ALLOWED for x in LONDON_MULTI_PAIRS):
    raise RuntimeError(f"LONDON_MULTI_PAIRS は {', '.join(_LONDON_MULTI_ALLOWED)} をカンマ区切りで指定してください(現在の値: {LONDON_MULTI_PAIRS})")
if LONDON_MULTI_DAYS > 0 and (LONDON_1MIN_DAYS > 0 or LONDON_BREAKOUT_DAYS > 0 or LONDON_DIAG_DAYS > 0):
    raise RuntimeError("LONDON_MULTI_DAYS は LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYS・LONDON_DIAG_DAYS と同時に有効にできません。どれか1つだけにしてください")

# 1以上にすると、起動後、ロンドン・ブレイクアウト(P2・1分足)の負けトレードの解剖(含み益の推移と、早期撤退3案の比較)を1回実行する(観察のみ)。
# 値はGMOコインの1分足を取得する日数(最大1100)。FXCMの年数は LONDON_1MIN_FXCM_YEARS を使う。0なら無効。
# LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYS・LONDON_DIAG_DAYS・LONDON_MULTI_DAYSと同時に有効にしない(メモリが足りなくなる)。
LONDON_ANATOMY_DAYS = _get_int("LONDON_ANATOMY_DAYS", "0")
if not 0 <= LONDON_ANATOMY_DAYS <= 1100:
    raise RuntimeError(f"LONDON_ANATOMY_DAYS は0〜1100の整数にしてください(現在の値: {LONDON_ANATOMY_DAYS})")
if LONDON_ANATOMY_DAYS > 0 and (LONDON_1MIN_DAYS > 0 or LONDON_BREAKOUT_DAYS > 0 or LONDON_DIAG_DAYS > 0 or LONDON_MULTI_DAYS > 0):
    raise RuntimeError("LONDON_ANATOMY_DAYS は LONDON_1MIN_DAYS・LONDON_BREAKOUT_DAYS・LONDON_DIAG_DAYS・LONDON_MULTI_DAYS と同時に有効にできません。どれか1つだけにしてください")

# 1以上にすると、起動後、EUR/USD・GBP/USDの別ボックス時間帯(案A:欧州→NY / 案B:広域アジア→ロンドン)のブレイクアウト検証(P2・1分足)を1回実行する。
# 値はGMOコインの1分足を取得する日数(最大1100)。FXCMの年数は LONDON_1MIN_FXCM_YEARS を使う。0なら無効。
# 他の LONDON_*_DAYS と同時に有効にしない(メモリが足りなくなる)。
LONDON_ALT_BOX_DAYS = _get_int("LONDON_ALT_BOX_DAYS", "0")
if not 0 <= LONDON_ALT_BOX_DAYS <= 1100:
    raise RuntimeError(f"LONDON_ALT_BOX_DAYS は0〜1100の整数にしてください(現在の値: {LONDON_ALT_BOX_DAYS})")
if LONDON_ALT_BOX_DAYS > 0 and (LONDON_1MIN_DAYS > 0 or LONDON_BREAKOUT_DAYS > 0 or LONDON_DIAG_DAYS > 0 or LONDON_MULTI_DAYS > 0 or LONDON_ANATOMY_DAYS > 0):
    raise RuntimeError("LONDON_ALT_BOX_DAYS は他の LONDON_*_DAYS と同時に有効にできません。どれか1つだけにしてください")

# 1にすると、起動後、別ボックス時間帯(案A・案B)の損益を「価格の動き」と「コスト」に分ける診断を1回実行する(観察のみ)。0なら無効。
# 保存(Redis)があれば数分、なければデータを取得し直す(約2時間。その間は他の LONDON_*_DAYS と同時に使わない)。
LONDON_ALT_COST = _get_int("LONDON_ALT_COST", "0")
if LONDON_ALT_COST not in (0, 1):
    raise RuntimeError(f"LONDON_ALT_COST は0か1にしてください(現在の値: {LONDON_ALT_COST})")
if LONDON_ALT_COST == 1 and (LONDON_1MIN_DAYS > 0 or LONDON_BREAKOUT_DAYS > 0 or LONDON_DIAG_DAYS > 0 or LONDON_MULTI_DAYS > 0 or LONDON_ANATOMY_DAYS > 0 or LONDON_ALT_BOX_DAYS > 0):
    raise RuntimeError("LONDON_ALT_COST は他の LONDON_*_DAYS と同時に有効にできません。どれか1つだけにしてください")

# 1にすると、ロンドン・ブレイクアウトの「前向き観察ボット」を常駐させる(売買はしない)。
# 毎営業日の終了後(UTC 17:30)にその日の1分足を取得して仮想取引を計算し、週の最終営業日に週報をTelegramへ通知する。0なら無効。
LONDON_OBSERVE = _get_int("LONDON_OBSERVE", "0")
if LONDON_OBSERVE not in (0, 1):
    raise RuntimeError(f"LONDON_OBSERVE は0か1にしてください(現在の値: {LONDON_OBSERVE})")

# 日足モメンタム検証の種類: "diag"=負けた原因の診断(銘柄別の寄与・分布・損切りの効果・データの異常)、
# "compare"=戦略のパターン比較
MOMENTUM_MODE = os.getenv("MOMENTUM_MODE", "diag")
if MOMENTUM_MODE not in ("diag", "compare"):
    raise RuntimeError(f"MOMENTUM_MODE は diag か compare にしてください(現在の値: {MOMENTUM_MODE})")

# 比較の種類: "bc"=時間軸(5分/15分/1時間/4時間)と下落中の買い停止の比較、"exit"=損切り幅などの決済ルールの比較、
# "regime"=買いをレンジ型(RSI逆張り)とトレンド型(移動平均クロス)に分けた成績の比較、
# "range"=レンジ型の買いの条件(反転確認・ADXの境目除外・上位足フィルター)を変えた場合の比較
BACKTEST_COMPARE_MODE = os.getenv("BACKTEST_COMPARE_MODE", "range")
if BACKTEST_COMPARE_MODE not in ("bc", "exit", "regime", "range"):
    raise RuntimeError(f"BACKTEST_COMPARE_MODE は bc / exit / regime / range のいずれかにしてください(現在の値: {BACKTEST_COMPARE_MODE})")

# ========== 永続化 ==========
# 設定すると、state(残高・ポジション)をローカルファイルの代わりにRender Key Value(Redis)
# に保存する。Renderは再デプロイのたびにディスクを初期化するため、これを設定しないと
# デプロイのたびにポジションが失われてしまう。未設定ならローカルファイルにフォールバックする。
REDIS_URL = os.getenv("REDIS_URL")

# ========== ファイルパス ==========
# ペアごとに状態・ログを分離する(切り替え時に別ペアの残高と混ざらないようにするため)
LOG_FILE = os.getenv("LOG_FILE", f"trade_log_{SYMBOL}.csv")
STATE_FILE = os.getenv("STATE_FILE", f"state_{SYMBOL}.json")
