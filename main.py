"""
币安信号监控主程序。

作用：
1. 读取 config.yaml
2. 用币安公开接口拉取小时 K 线
3. 按每个标的自己的阈值检查信号
4. 把检查结果和信号打印到屏幕

本程序只看行情，不会下单，也不需要 API Key。
默认把结果打印到屏幕并写入信号日志；只有配置了 webhook_url 时才会发送通知。
信号仅供观察，不构成投资建议。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml


# 程序所在目录。配置、状态文件都放在这里，避免从别的目录启动时找不到文件。
ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
STATE_PATH = ROOT / "state.json"
SIGNAL_LOG_PATH = ROOT / "signals.log"

# 控制台里把内部状态换成更容易看懂的中文。
STATUS_TEXT = {
    "idle": "空闲",
    "monitoring": "监测中",
    "signaled": "已发信号",
}

# 小时线一根的长度，用来判断“这一根是否已经收盘”。
HOUR_MS = 60 * 60 * 1000


def now_text() -> str:
    """返回本地时间文字，方便看日志。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_config(path: Path) -> dict:
    """读取 YAML 配置，并补上缺省值。"""
    if not path.exists():
        raise FileNotFoundError(f"找不到配置文件：{path}")

    with path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    market = str(raw.get("market", "futures")).strip().lower()
    if market not in ("futures", "spot"):
        raise ValueError("config.yaml 里的 market 只能是 futures 或 spot")

    base_urls = raw.get("base_urls") or {}
    default_urls = {
        "futures": "https://fapi.binance.com",
        "spot": "https://api.binance.com",
    }
    base_url = str(base_urls.get(market) or default_urls[market]).rstrip("/")

    symbols = raw.get("symbols") or []
    if not symbols:
        raise ValueError("config.yaml 里至少要有一个标的")

    parsed_symbols = []
    for item in symbols:
        symbol = str(item.get("symbol", "")).strip().upper()
        if not symbol:
            raise ValueError("有一个标的没有填写 symbol")

        parsed_symbols.append(
            {
                "symbol": symbol,
                # 配置里写的是百分数，程序内部改成小数，例如 10 -> 0.10
                "pullback_threshold": float(item.get("pullback_threshold_pct", 10)) / 100,
                "near_low_range": float(item.get("near_low_range_pct", 3)) / 100,
                "consecutive_new_highs": int(item.get("consecutive_new_highs", 4)),
            }
        )

    # 没填或只填空格时，视为不发送通知。
    webhook_url = str(raw.get("webhook_url") or "").strip()

    return {
        "check_interval_seconds": int(raw.get("check_interval_seconds", 3600)),
        "lookback_days": int(raw.get("lookback_days", 30)),
        "kline_interval": str(raw.get("kline_interval", "1h")),
        "market": market,
        "base_url": base_url,
        "webhook_url": webhook_url,
        "symbols": parsed_symbols,
    }


def load_state() -> dict:
    """读取上次运行留下的监测状态。第一次运行时没有这个文件。"""
    if not STATE_PATH.exists():
        return {}
    with STATE_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict) -> None:
    """把监测状态写回磁盘，这样关掉程序再打开，也不会丢掉已经进入的监测。"""
    with STATE_PATH.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def kline_url(config: dict) -> str:
    """按现货或合约，返回对应的公开 K 线地址。"""
    if config["market"] == "futures":
        return config["base_url"] + "/fapi/v1/klines"
    return config["base_url"] + "/api/v3/klines"


def fetch_klines(config: dict, symbol: str) -> list[dict]:
    """
    拉取最近 lookback_days 天的小时 K 线。
    币安单次最多返回 1000 根（合约公开接口上限更高），30 天小时线是 720 根，一次就够。
    """
    limit = config["lookback_days"] * 24
    params = {
        "symbol": symbol,
        "interval": config["kline_interval"],
        "limit": limit,
    }
    response = requests.get(kline_url(config), params=params, timeout=20)
    if response.status_code != 200:
        raise RuntimeError(
            f"{symbol} 拉取 K 线失败，HTTP {response.status_code}：{response.text[:200]}"
        )

    rows = response.json()
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"{symbol} 没有返回 K 线，请检查代码和 market 是否匹配")

    klines = []
    for row in rows:
        klines.append(
            {
                "open_time": int(row[0]),
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "close_time": int(row[6]),
            }
        )
    return klines


def closed_klines(klines: list[dict]) -> list[dict]:
    """
    去掉还没走完的当前小时。
    信号只根据已经收盘的小时线判断，避免同一小时内结果来回变化。
    """
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    finished = [k for k in klines if k["close_time"] < now_ms]
    return finished


def pct(value: float) -> str:
    """把小数格式化成百分数文字。"""
    return f"{value * 100:.2f}%"


def price_text(value: float) -> str:
    """价格显示到合适的小数位。"""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def find_high_index(klines: list[dict]) -> int:
    """找到这批 K 线里最高价出现的位置。如果多次一样高，取最后一次。"""
    high_index = 0
    high_price = klines[0]["high"]
    for i, bar in enumerate(klines):
        if bar["high"] >= high_price:
            high_price = bar["high"]
            high_index = i
    return high_index


def count_consecutive_new_highs(klines: list[dict]) -> int:
    """
    从最后一根已收盘小时线往前数：
    如果这一根的最高价高于上一根的最高价，就算一次创新高。
    一旦中断，就停止计数。
    """
    count = 0
    for i in range(len(klines) - 1, 0, -1):
        if klines[i]["high"] > klines[i - 1]["high"]:
            count += 1
        else:
            break
    return count


def analyze_structure(klines: list[dict], near_low_range: float) -> dict:
    """
    从 30 日高点之后，找出这一轮的前低结构。

    规则：
    - 高点之后，价格继续下跌时，候选低点跟着下移。
    - 收盘价离开候选低点、超过接近范围后，这个低点锁定为前低。
    - 锁定之后，如果又有小时线最低价跌破前低，原来的前低作废，重新记录。
    """
    high_index = find_high_index(klines)
    high_price = klines[high_index]["high"]
    after_high = klines[high_index:]

    candidate_low = None
    candidate_low_index = None
    frozen_low = None
    frozen_low_index = None
    broken_after_freeze = False

    for offset, bar in enumerate(after_high):
        index = high_index + offset

        # 还没有锁定前低时，持续记录更低的低点。
        if frozen_low is None:
            if candidate_low is None or bar["low"] < candidate_low:
                candidate_low = bar["low"]
                candidate_low_index = index
            # 收盘价已经离开低点足够远，认为前低形成。
            elif bar["close"] > candidate_low * (1 + near_low_range):
                frozen_low = candidate_low
                frozen_low_index = candidate_low_index
            continue

        # 前低锁定后，如果后面的小时线跌破它，就重新开始找前低。
        if bar["low"] < frozen_low:
            broken_after_freeze = True
            candidate_low = bar["low"]
            candidate_low_index = index
            frozen_low = None
            frozen_low_index = None

    current = klines[-1]["close"]
    previous_low = frozen_low if frozen_low is not None else candidate_low
    near_previous_low = False
    hourly_holds_low = False

    if previous_low is not None and previous_low > 0:
        distance = abs(current - previous_low) / previous_low
        near_previous_low = distance <= near_low_range

    # 只有前低已经锁定，并且锁定之后没有小时线跌破它，才算“小时线不破前低”。
    if frozen_low is not None and frozen_low_index is not None:
        later_bars = klines[frozen_low_index + 1 :]
        hourly_holds_low = all(bar["low"] >= frozen_low for bar in later_bars)

    return {
        "high_30d": high_price,
        "high_index": high_index,
        "previous_low": previous_low,
        "previous_low_frozen": frozen_low is not None,
        "near_previous_low": near_previous_low,
        "hourly_holds_low": hourly_holds_low,
        "broken_after_freeze": broken_after_freeze,
        "consecutive_new_highs": count_consecutive_new_highs(klines),
        "current_price": current,
    }


def default_symbol_state() -> dict:
    """每个标的刚开始时的状态。"""
    return {
        "status": "idle",
        "trigger_high": None,
        "signaled_low": None,
        "last_signal_time": None,
    }


def evaluate_symbol(config: dict, item: dict, symbol_state: dict) -> tuple[dict, str, dict | None]:
    """
    检查一个标的。
    返回：更新后的状态、普通检查说明、如果出信号则返回信号内容。
    """
    symbol = item["symbol"]
    raw_klines = fetch_klines(config, symbol)
    klines = closed_klines(raw_klines)
    if len(klines) < item["consecutive_new_highs"] + 2:
        raise RuntimeError(f"{symbol} 已收盘的小时线太少，暂时无法判断")

    structure = analyze_structure(klines, item["near_low_range"])
    current = structure["current_price"]
    high_30d = structure["high_30d"]
    pullback = (high_30d - current) / high_30d if high_30d else 0
    previous_low = structure["previous_low"]

    status = symbol_state.get("status", "idle")
    signal = None

    # 价格重新创出不低于本轮高点的新高，说明这一轮回落结束，回到空闲。
    if status != "idle" and current >= (symbol_state.get("trigger_high") or high_30d):
        symbol_state = default_symbol_state()
        status = "idle"

    # 空闲时，只要回落达到阈值，就进入监测。
    if status == "idle" and pullback >= item["pullback_threshold"]:
        status = "monitoring"
        symbol_state["status"] = "monitoring"
        symbol_state["trigger_high"] = high_30d
        symbol_state["signaled_low"] = None

    # 已经发过信号后，如果前低被跌破并形成了新的低点，允许下一轮再次发信号。
    if status == "signaled":
        old_low = symbol_state.get("signaled_low")
        if previous_low is not None and old_low is not None and previous_low < old_low:
            status = "monitoring"
            symbol_state["status"] = "monitoring"
            symbol_state["signaled_low"] = None

    ready = (
        status == "monitoring"
        and pullback >= item["pullback_threshold"]
        and structure["previous_low_frozen"]
        and structure["near_previous_low"]
        and structure["hourly_holds_low"]
        and structure["consecutive_new_highs"] >= item["consecutive_new_highs"]
    )

    if ready:
        status = "signaled"
        symbol_state["status"] = "signaled"
        symbol_state["signaled_low"] = previous_low
        symbol_state["last_signal_time"] = now_text()
        signal = {
            "time": symbol_state["last_signal_time"],
            "symbol": symbol,
            "current_price": current,
            "high_30d": high_30d,
            "pullback": pullback,
            "threshold": item["pullback_threshold"],
            "previous_low": previous_low,
            "near_low_range": item["near_low_range"],
            "consecutive_new_highs": structure["consecutive_new_highs"],
            "required_new_highs": item["consecutive_new_highs"],
        }

    low_text = price_text(previous_low) if previous_low is not None else "尚未形成"
    status_text = STATUS_TEXT.get(status, status)
    # 普通检查只保留最需要看的几项，详细条件留到真正出信号时再展示。
    line = (
        f"[{datetime.now().strftime('%H:%M')}] {symbol}  {status_text}  "
        f"现价 {price_text(current)}  "
        f"回落 {pct(pullback)}/{pct(item['pullback_threshold'])}  "
        f"前低 {low_text}  "
        f"创新高 {structure['consecutive_new_highs']}/{item['consecutive_new_highs']}"
    )
    symbol_state["status"] = status
    return symbol_state, line, signal


def signal_lines(signal: dict) -> list[str]:
    """把一条信号整理成多行文字，控制台和日志共用同一份内容。"""
    return [
        f"时间：{signal['time']}",
        f"标的：{signal['symbol']}",
        f"当前价格：{price_text(signal['current_price'])}",
        f"近30日最高价：{price_text(signal['high_30d'])}",
        f"前低：{price_text(signal['previous_low'])}",
        f"回落幅度：{pct(signal['pullback'])}（阈值 {pct(signal['threshold'])}）",
        f"前低接近范围：±{pct(signal['near_low_range'])}",
        (
            "连续创新高："
            f"{signal['consecutive_new_highs']} 次"
            f"（要求至少 {signal['required_new_highs']} 次）"
        ),
        "小时线：未跌破前低",
    ]


def print_signal(signal: dict) -> None:
    """用明显的分隔线打印一条入场信号。"""
    print()
    print("=" * 60)
    print(">>> 入场信号")
    for line in signal_lines(signal):
        print(line)
    print("=" * 60)
    print()


def append_signal_log(signal: dict, path: Path = SIGNAL_LOG_PATH) -> None:
    """把完整信号追加写入日志。文件不存在时会自动创建。"""
    with path.open("a", encoding="utf-8") as f:
        f.write("=" * 60 + "\n")
        f.write("入场信号\n")
        for line in signal_lines(signal):
            f.write(line + "\n")
        f.write("=" * 60 + "\n\n")


def signal_payload(signal: dict) -> dict:
    """Webhook 发送的 JSON 内容，字段和日志保持一致。"""
    return {
        "time": signal["time"],
        "symbol": signal["symbol"],
        "current_price": signal["current_price"],
        "high_30d": signal["high_30d"],
        "previous_low": signal["previous_low"],
        "pullback_pct": round(signal["pullback"] * 100, 4),
        "threshold_pct": round(signal["threshold"] * 100, 4),
        "near_low_range_pct": round(signal["near_low_range"] * 100, 4),
        "consecutive_new_highs": signal["consecutive_new_highs"],
        "required_new_highs": signal["required_new_highs"],
        "hourly_holds_low": True,
    }


def send_webhook(webhook_url: str, signal: dict) -> None:
    """配置了地址时发送通知。没填就直接跳过。"""
    if not webhook_url:
        return
    response = requests.post(webhook_url, json=signal_payload(signal), timeout=15)
    if response.status_code >= 400:
        raise RuntimeError(f"HTTP {response.status_code}：{response.text[:200]}")


def handle_signal(signal: dict, webhook_url: str) -> None:
    """信号出现后依次做三件事：打印、写日志、按需发送通知。"""
    print_signal(signal)
    try:
        append_signal_log(signal)
    except Exception as exc:
        print(f"[{now_text()}] 写入 signals.log 失败：{exc}")

    if not webhook_url:
        return
    try:
        send_webhook(webhook_url, signal)
        print(f"[{now_text()}] 已向 webhook 发送 {signal['symbol']} 的信号")
    except Exception as exc:
        # 通知失败不影响已经完成的检查和日志。
        print(f"[{now_text()}] webhook 发送失败：{exc}")


def run_once(config: dict) -> None:
    """检查配置里的全部标的一次。"""
    state = load_state()
    print(f"[{now_text()}] 开始检查，行情来源：{config['market']}")

    for item in config["symbols"]:
        symbol = item["symbol"]
        symbol_state = state.get(symbol) or default_symbol_state()
        try:
            symbol_state, line, signal = evaluate_symbol(config, item, symbol_state)
            print(line)
            if signal:
                handle_signal(signal, config.get("webhook_url", ""))
        except Exception as exc:
            # 单个标的失败时，不影响其他标的继续检查。
            print(f"[{now_text()}] {symbol} 检查失败：{exc}")
        state[symbol] = symbol_state

    save_state(state)
    print(f"[{now_text()}] 本轮检查结束")


def main() -> int:
    parser = argparse.ArgumentParser(description="币安信号监控")
    parser.add_argument(
        "--once",
        action="store_true",
        help="只检查一次然后退出，方便先确认能不能跑通",
    )
    args = parser.parse_args()

    try:
        config = load_config(CONFIG_PATH)
    except Exception as exc:
        print(f"读取配置失败：{exc}")
        return 1

    if args.once:
        run_once(config)
        return 0

    interval = config["check_interval_seconds"]
    print(f"[{now_text()}] 监控已启动，每 {interval} 秒检查一次。按 Ctrl+C 结束。")
    try:
        while True:
            run_once(config)
            time.sleep(interval)
    except KeyboardInterrupt:
        print(f"\n[{now_text()}] 已停止监控")
        return 0


if __name__ == "__main__":
    sys.exit(main())
