"""
OI x Long/Short 有利側ボット: 5分ごとにDiscordへ「今どっちが有利か」を送る (Coinalyze API)

使い方:
  python -m pip install requests
  set COINALYZE_API_KEY=あなたのAPIキー
  set DISCORD_WEBHOOK_URL=あなたのWebhook URL
  python oi_ls_notifier.py

判定ルール:
  窓(1h/3h/6h/12h/24h)ごとに「今」と「N時間前」を比較
   - OI増加=上昇局面 / OI減少=減少局面
   - L%(ロング比率)増加=ショート有利 / 減少=ロング有利
  OI上昇の窓だけで多数決 → ロング有利 / ショート有利 / 拮抗
  全窓でOI減少 → OI減少局面 (方向は問わない)
  FundingRateが直近で上昇ならロング、低下ならショートに⚠を付ける
"""
import os
import time
import requests

API_KEY = os.environ["COINALYZE_API_KEY"]
WEBHOOK = os.environ["DISCORD_WEBHOOK_URL"]
SYMBOL = "BTCUSDT_PERP.A"      # .A = Binance
INTERVAL = "5min"
WINDOWS_H = [1, 3, 6, 12, 24]
POST_EVERY_SEC = 300           # 5分ごとに送信
FR_HOURS = 8                   # FundingRateを何時間前と比べるか
BASE = "https://api.coinalyze.net/v1"

ICON = {"long": "🟢", "short": "🔴", "even": "⚪", "dn": "⚫"}


def get_history(path, hours, interval=INTERVAL):
    now = int(time.time())
    r = requests.get(
        f"{BASE}/{path}",
        params={"symbols": SYMBOL, "interval": interval,
                "from": now - int(hours * 3600) - 600, "to": now},
        headers={"api_key": API_KEY},
        timeout=15,
    )
    if r.status_code == 429:
        time.sleep(int(r.headers.get("Retry-After", 5)))
        return get_history(path, hours, interval)
    r.raise_for_status()
    data = r.json()
    return data[0]["history"] if data else []


def fetch_rows():
    max_h = max(WINDOWS_H)
    oi = get_history("open-interest-history", max_h)
    ls = get_history("long-short-ratio-history", max_h)
    rows = []
    for h in WINDOWS_H:
        n = h * 12
        if len(oi) <= n or len(ls) <= n:
            continue
        oi_now, oi_prev = oi[-1]["c"], oi[-1 - n]["c"]
        l_now, l_prev = ls[-1]["l"], ls[-1 - n]["l"]
        rows.append({
            "h": h,
            "oi_up": oi_now > oi_prev,
            "oi_chg": (oi_now / oi_prev - 1) * 100,
            "l_up": l_now > l_prev,
            "l_diff": l_now - l_prev,
        })
    return rows, (ls[-1]["l"] if ls else None)


def fetch_funding():
    """失敗しても他は止めない"""
    try:
        hist = get_history("funding-rate-history", FR_HOURS + 2, "1hour")
        if len(hist) < 2:
            return None
        now_v = hist[-1]["c"]
        prev_v = hist[max(0, len(hist) - 1 - FR_HOURS)]["c"]
        return {"now": now_v, "prev": prev_v,
                "up": now_v > prev_v, "down": now_v < prev_v}
    except Exception as e:
        print("funding error:", e)
        return None


def overall(rows):
    up = [r for r in rows if r["oi_up"]]
    if not up:
        return "OI減少局面", "dn", "全ての窓でOIが減少"
    short = sum(r["l_up"] for r in up)
    long_ = len(up) - short
    if short > long_:
        side, cls = "ショート有利", "short"
    elif long_ > short:
        side, cls = "ロング有利", "long"
    else:
        side, cls = "拮抗", "even"
    return side, cls, f"OI上昇 {len(up)}/{len(rows)}窓 ・ ショート{short} / ロング{long_}"


def build_message(rows, l_now, fr, prev_cls):
    side, cls, note = overall(rows)
    stamp = time.strftime("%H:%M")
    head = f"{ICON[cls]} **{side}**　{SYMBOL}　{stamp}"
    if prev_cls is not None and prev_cls != cls:
        head += "　🔄変化"
    lines = [head, note]

    table = []
    for r in rows:
        if r["oi_up"]:
            arrow = "↑" if r["l_up"] else "↓"
            who = "ショート有利" if r["l_up"] else "ロング有利"
            table.append(f"{r['h']:>2}h  OI▲{r['oi_chg']:+.2f}%  "
                         f"L{arrow}{r['l_diff']:+.2f}pt  {who}")
        else:
            table.append(f"{r['h']:>2}h  OI▼{r['oi_chg']:+.2f}%  減少局面")
    lines.append("```\n" + "\n".join(table) + "\n```")

    tail = []
    if l_now is not None:
        tail.append(f"ロング比率 {l_now:.2f}%")
    if fr:
        trend = "↑上昇" if fr["up"] else ("↓低下" if fr["down"] else "→横ばい")
        tail.append(f"FR {fr['now']:.4f}（{FR_HOURS}h前比 {trend}）")
        if fr["up"]:
            tail.append("⚠ロングはFR上昇中")
        if fr["down"]:
            tail.append("⚠ショートはFR低下中")
    if tail:
        lines.append(" ・ ".join(tail))
    return "\n".join(lines), cls


def post(text):
    r = requests.post(WEBHOOK, json={"content": text}, timeout=10)
    r.raise_for_status()


def sleep_until_next_5min():
    """5分の区切り(00,05,10...)の10秒後まで待つ。最新の5分足が出揃うのを待つため"""
    now = time.time()
    nxt = (int(now) // POST_EVERY_SEC + 1) * POST_EVERY_SEC + 10
    time.sleep(max(1, nxt - now))


def main():
    prev_cls = None
    err_sent = False
    print("起動しました。5分ごとにDiscordへ送ります。止めるときは Ctrl + C")
    while True:
        try:
            rows, l_now = fetch_rows()
            if rows:
                text, cls = build_message(rows, l_now, fetch_funding(), prev_cls)
                post(text)
                prev_cls = cls
                err_sent = False
                print(time.strftime("%H:%M:%S"), "送信:", overall(rows)[0])
            else:
                print("データがまだ足りません")
        except Exception as e:
            print("error:", e)
            if not err_sent:               # エラー連投を防ぐため1回だけ知らせる
                try:
                    post(f"⚠ ボットでエラーが発生しています: {e}")
                    err_sent = True
                except Exception:
                    pass
        sleep_until_next_5min()


if __name__ == "__main__":
    main()
