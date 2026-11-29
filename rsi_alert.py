"""여러 종목 일봉 RSI 감시 + 1~3차 매수 구간 텔레그램 알림 + 대시보드 데이터 생성.

GitHub Actions에서 15분마다 실행됩니다. 종목과 기준값은 config.json 에서 바꿉니다.
- 장중: 현재가를 오늘의 임시 종가로 넣어 일봉 RSI 계산
        → 새로운(더 깊은) 차수에 들어가면 알림 (같은 날 같은 차수는 1번만)
- 장 마감 후: 종가 기준 RSI 확정 → 1차 이하이면 "마감 확정" 알림
- docs/data.json 을 갱신해서 웹사이트(GitHub Pages)에 표시
"""

import json
import os
import sys
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
DATA_FILE = ROOT / "docs" / "data.json"
STATE_FILE = ROOT / "state.json"
KST = ZoneInfo("Asia/Seoul")

MARKETS = {
    # 장 시작, 장 마감, 종가 확정 처리 시각(마감 후 데이터가 정리될 여유)
    "US": {"tz": ZoneInfo("America/New_York"), "open": time(9, 30), "close": time(16, 0),
           "confirm": time(16, 10), "currency": "USD"},
    "KR": {"tz": KST, "open": time(9, 0), "close": time(15, 30),
           "confirm": time(16, 0), "currency": "KRW"},
}
LEVEL_NAMES = ["1차", "2차", "3차", "4차", "5차"]


def wilder_rsi(values, n):
    """TradingView·HTS와 같은 방식(Wilder RMA, 첫 값은 단순평균)의 RSI."""
    out = [None] * len(values)
    if len(values) <= n:
        return out
    gains = [max(values[i] - values[i - 1], 0.0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0.0) for i in range(1, len(values))]
    avg_gain = sum(gains[:n]) / n
    avg_loss = sum(losses[:n]) / n

    def calc(g, l):
        return 100.0 if l == 0 else 100.0 - 100.0 / (1.0 + g / l)

    out[n] = calc(avg_gain, avg_loss)
    for i in range(n + 1, len(values)):
        avg_gain = (avg_gain * (n - 1) + gains[i - 1]) / n
        avg_loss = (avg_loss * (n - 1) + losses[i - 1]) / n
        out[i] = calc(avg_gain, avg_loss)
    return out


def sma(values, n):
    """RSI 시그널선: RSI의 n일 단순이동평균."""
    out = [None] * len(values)
    for i in range(len(values)):
        win = values[max(0, i - n + 1): i + 1]
        if len(win) == n and all(v is not None for v in win):
            out[i] = sum(win) / n
    return out


def level_hit(rsi, levels):
    """현재 RSI가 들어간 가장 깊은 차수 (0=1차, 1=2차 …), 해당 없으면 -1."""
    r = round(rsi, 2)
    hit = -1
    for i, lv in enumerate(levels):
        if r <= lv:
            hit = i
    return hit


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def send_telegram(text):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("[텔레그램 미설정] 보낼 메시지:\n" + text + "\n")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=20,
        )
    except requests.RequestException as e:
        print("텔레그램 전송 실패:", e)
        return False
    if not r.ok:
        print("텔레그램 전송 실패:", r.status_code, r.text)
    return r.ok


def fmt_price(v, currency):
    return f"{v:,.0f}원" if currency == "KRW" else f"${v:,.2f}"


def analyze(t, period, signal_n, now_utc):
    m = MARKETS[t["market"]]
    now = now_utc.astimezone(m["tz"])

    hist = yf.Ticker(t["symbol"]).history(period="2y", interval="1d", auto_adjust=False)
    hist = hist[hist["Close"].notna()]
    if len(hist) <= period + signal_n + 1:
        raise RuntimeError("가격 데이터 부족")

    dates = [d.date() for d in hist.index]
    closes = [float(c) for c in hist["Close"]]
    rsis = wilder_rsi(closes, period)
    sigs = sma(rsis, signal_n)

    today_bar = dates[-1] == now.date()
    if today_bar and m["open"] <= now.time() < m["close"]:
        status = "open"
    else:
        status = "closed"
    ready_to_confirm = status == "closed" and (not today_bar or now.time() >= m["confirm"])

    return {
        "symbol": t["symbol"],
        "name": t["name"],
        "market": t["market"],
        "currency": m["currency"],
        "levels": t["levels"],
        "status": status,
        "ready_to_confirm": ready_to_confirm,
        "last_date": str(dates[-1]),
        "price": closes[-1],
        "change_pct": (closes[-1] / closes[-2] - 1) * 100,
        "rsi": rsis[-1],
        "rsi_prev": rsis[-2],
        "signal": sigs[-1],
        "history": [
            {"date": str(d), "close": round(c, 2), "rsi": round(r, 2),
             "signal": None if s is None else round(s, 2)}
            for d, c, r, s in zip(dates, closes, rsis, sigs) if r is not None
        ][-180:],
    }


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    cfg = load_json(CONFIG_FILE, None)
    if not cfg:
        raise SystemExit("config.json 을 읽지 못했습니다.")
    period, signal_n = int(cfg.get("period", 14)), int(cfg.get("signal", 9))

    now_utc = datetime.now(ZoneInfo("UTC"))
    stamp = now_utc.astimezone(KST).strftime("%Y-%m-%d %H:%M")

    state = load_json(STATE_FILE, {})
    alerts = state.setdefault("alerts", [])
    tstate = state.setdefault("tickers", {})
    prev_data = {x["symbol"]: x for x in load_json(DATA_FILE, {}).get("tickers", [])}
    send_test = os.getenv("SEND_TEST", "").lower() == "true"
    test_lines = []
    out = []

    for t in cfg["tickers"]:
        sym = t["symbol"]
        try:
            a = analyze(t, period, signal_n, now_utc)
        except Exception as e:  # 한 종목이 실패해도 나머지는 계속
            print(f"{sym} 데이터 오류: {e}")
            if sym in prev_data:
                out.append({**prev_data[sym], "error": str(e)})
            continue

        st = tstate.setdefault(sym, {})
        levels = a["levels"]
        hit = level_hit(a["rsi"], levels)
        a["level_hit"] = hit
        price_s = fmt_price(a["price"], a["currency"])
        sig_s = "-" if a["signal"] is None else f"{a['signal']:.2f}"
        level_s = " / ".join(f"{LEVEL_NAMES[i]} {lv:g}" for i, lv in enumerate(levels))
        body = (f"{a['name']}  {price_s} ({a['change_pct']:+.2f}%)\n"
                f"일봉 RSI({period}): {a['rsi']:.2f}  (전일 {a['rsi_prev']:.2f})\n"
                f"시그널({signal_n}): {sig_s}\n"
                f"기준: {level_s}\n"
                f"한국시간 {stamp}")

        def add_alert(kind, level, text):
            sent = send_telegram(text)
            alerts.insert(0, {"time_kst": stamp, "symbol": sym, "name": a["name"], "kind": kind,
                              "level": level, "rsi": round(a["rsi"], 2),
                              "price": round(a["price"], 2), "currency": a["currency"], "sent": sent})
            del alerts[100:]

        # 1) 장중: 오늘 처음 들어간 차수(또는 더 깊은 차수)일 때만 알림
        if st.get("intraday_date") != a["last_date"]:
            st["intraday_date"], st["intraday_level"] = a["last_date"], -1
        if a["status"] == "open" and hit > st.get("intraday_level", -1):
            name = LEVEL_NAMES[hit]
            add_alert("intraday", hit,
                      f"⚠️ [장중] {a['name']} {name} 매수 구간 (RSI {levels[hit]:g} 이하)\n{body}\n\n"
                      f"※ 장중 값이라 마감 때 바뀔 수 있어요.")
            st["intraday_level"] = hit

        # 2) 마감 확정: 거래일마다 1번, 1차 이하일 때 알림
        if a["ready_to_confirm"] and st.get("confirmed_date") != a["last_date"]:
            if hit >= 0:
                name = LEVEL_NAMES[hit]
                add_alert("confirmed", hit,
                          f"🔴 [마감 확정] {a['name']} {name} 매수 구간 (RSI {levels[hit]:g} 이하)\n{body}\n\n"
                          f"({a['last_date']} 종가 기준)")
            st["confirmed_date"] = a["last_date"]

        test_lines.append(f"• {a['name']}: RSI {a['rsi']:.2f} / 시그널 {sig_s} / {price_s}")
        print(f"[{stamp} KST] {sym} {price_s} RSI {a['rsi']:.2f} 시그널 {sig_s} "
              f"차수={hit + 1 if hit >= 0 else '-'} 상태={a['status']}")

        for k in ("price", "change_pct", "rsi", "rsi_prev"):
            a[k] = round(a[k], 2)
        a["signal"] = None if a["signal"] is None else round(a["signal"], 2)
        a.pop("ready_to_confirm")
        out.append(a)

    if send_test:
        send_telegram("✅ 테스트 메시지 — 알림 연결 정상\n" + "\n".join(test_lines) + f"\n한국시간 {stamp}")

    data = {"period": period, "signal": signal_n, "updated_kst": stamp,
            "tickers": out, "alerts": alerts}
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
