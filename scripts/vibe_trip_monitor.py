#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""vibe-trip-skill · 查价盯价监控（no_agent cron 看门狗，静默契约）

契约: 无变化零输出（空 stdout = 静默）。事件分四类：建基线（首读）/ 破史低
      （标注监控期起点，非全网史低）/ 达参考价或跌破基准 / **涨价**（相对上次
      读数跳涨 ≥3%，或相对监控期低点累计 ≥5% 且较上次涨价播报再涨 5%）；
      另有配对变化、错误与"全部航段无数据"播报。失败走非零退出码，让 cron 可观测。

配置: vibe_trip_config.json（同目录，或 VIBE_TRIP_CONFIG 指定）——
  {
    "legs":    [{"key":"L1","dep":"AAA","arr":"BBB","date":"YYYY-MM-DD","label":"..."}, ...],
    "orders":  [{"key":"o1","legs":["L1","L2"],"label":"第一单 ..."}, ...],
    "pairing": {"recommend": "L2", "match": ["L1","L4"]},
    "reference": {"o1": 2000},
    "hotels":  [{"key":"h1","platform":"booking","ss":"...","checkin":"...",
                 "checkout":"...","nights":7,"must":["..."],"cap":null}],
    "chrome":  {"cdp":"http://127.0.0.1:9333","profile":""}
  }
价格源: 携程日历底价 API（免费/免登录）；配对用列表页（国际线未登录时降级提示）。
状态: vibe_trip_state.json（values/mins/alerted，破史低才报、值没变不复读）。
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
HERE = os.path.dirname(os.path.abspath(__file__))
VERBOSE = "--verbose" in sys.argv
ALERTS, NOTES = [], []


def load_json(path, default):
    """返回 (obj, err)。err='missing'/'corrupt'/None。绝不把损坏文件静默降级成
    默认值——那会悄悄重置史低（用户信任第一原则）。"""
    if not os.path.exists(path):
        return default, "missing"
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except Exception as e:
        return None, f"corrupt: {str(e)[:80]}"


def save_json(path, obj):
    """原子写：先写 .tmp 再 replace，避免半截 JSON 毁掉状态。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ---------- 史低长期记录（2026-11-24 新增：append-only，独立于 state） ----------
# 为什么独立文件：vibe_trip_state.json 的 mins 一旦损坏/被重置，史低就没了；
# JSONL 只追加不改写，且启动时把文件里的更低值回灌进 mins，史低跨状态文件存续。
LOW_HISTORY = os.path.join(HERE, "vibe_trip_low_history.jsonl")


def append_low(key, label, price, prev_low, event):
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M"), "key": key, "label": label,
           "price": price, "prev_low": prev_low, "event": event}
    try:
        with open(LOW_HISTORY, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        note(f"low history write failed: {str(e)[:60]}")


def load_low_history():
    """key -> {"price": 最低, "date": 设定日, "n": 记录次数}；坏行跳过不断链。"""
    hist = {}
    if not os.path.exists(LOW_HISTORY):
        return hist
    try:
        with open(LOW_HISTORY, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                k, p = r.get("key"), r.get("price")
                if not k or not p or p <= 0:
                    continue
                h = hist.setdefault(k, {"price": p, "date": str(r.get("ts", "?"))[:10],
                                        "n": 0})
                h["n"] += 1
                if p < h["price"]:
                    h["price"] = p
                    h["date"] = str(r.get("ts", "?"))[:10]
    except Exception as e:
        note(f"low history read failed: {str(e)[:60]}")
    return hist


def low_compare_lines(cfg, values, mins):
    """每次播报都带的史低对比块：按 航段/合计/酒店 分组，逐项 当前 vs 史低。"""
    groups = [("✈航段", [l["key"] for l in cfg.get("legs", [])], "¥"),
              ("🧮合计", [o["key"] for o in cfg.get("orders", [])], "¥"),
              ("🏨酒店", [h.get("key") for h in cfg.get("hotels", [])], "元")]
    lines = []
    for name, keys, unit in groups:
        segs = []
        for k in keys:
            cur, low = values.get(k), mins.get(k)
            if not cur or not low:
                continue

            def m(v):
                return f"{unit}{v:g}" if unit == "¥" else f"{v:g}{unit}"
            gap = (cur - low) / low * 100
            segs.append(f"{k} {m(cur)} vs 史低 {m(low)} ({gap:+.1f}%)")
        if segs:
            lines.append(f"{name} " + " ｜ ".join(segs))
    return lines


def note(msg):
    NOTES.append(msg)


def alert(msg):
    ALERTS.append(msg)


# ---------- 涨价通知（2026-11-24 新增：破史低才报 → 涨也报） ----------
# 两条触发线，任一命中即播报，且用 alerted["rise_"+key] 记住上次涨价播报的
# 价位，避免同一位子每天复读（静默契约仍成立：没涨就没输出）。
RISE_PCT = 0.03       # A线：相对【上次读数】单次跳涨 ≥3%
RISE_VS_MIN = 0.05    # B线：相对【监控期低点】累计 ≥5%，且较上次涨价播报再涨5%


def rise_alert(alerted, key, label, cur, prev_run, min_v, unit="¥", tail=""):
    if not cur or cur < 0 or not min_v:
        return
    gap = (cur - min_v) / min_v
    jump = bool(prev_run) and cur > prev_run and \
        (cur - prev_run) / prev_run >= RISE_PCT
    last = alerted.get("rise_" + key)
    cum = gap >= RISE_VS_MIN and (last is None or cur >= last * (1 + RISE_VS_MIN))
    if not (jump or cum):
        return
    alerted["rise_" + key] = cur

    def m(v):                      # ¥放前面、元放后面，读起来才顺
        return f"{unit}{v:g}" if unit == "¥" else f"{v:g}{unit}"

    parts = [f"📈 {label} 涨价 {m(cur)}"]
    if prev_run and cur > prev_run:
        parts.append(f"上次 {m(prev_run)}（+{(cur - prev_run) / prev_run * 100:.1f}%）")
    parts.append(f"较监控低点 {m(min_v)} +{gap * 100:.1f}%")
    alert(" ".join(parts) + tail)


# ---------- 价格：携程日历底价 API（纯标准库，免登录） ----------
API = ("https://m.ctrip.com/restapi/soa2/15380/bjjson/"
       "FlightIntlAndInlandLowestPriceSearch")


def leg_price(dep, arr, date):
    body = {"departNewCityCode": dep.upper(), "arriveNewCityCode": arr.upper(),
            "startDate": date, "grade": 3, "flag": 1,
            "channelName": "FlightIntlOnline", "searchType": 2,
            "passengerList": [{"passengercount": 1, "passengertype": "Adult"}],
            "calendarSelections": [{"selectionType": 8, "selectionContent": ["3"]}]}
    req = urllib.request.Request(
        API, data=json.dumps(body).encode("utf-8"),
        headers={"content-type": "application/json",
                 "referer": "https://flights.ctrip.com/",
                 "user-agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace")
    data = json.loads(raw)
    if data.get("responseStatus", {}).get("Ack") != "Success":
        raise RuntimeError("price api: " + raw[:160])
    for e in data.get("priceList") or []:
        m = re.search(r"/Date\((\d+)", e.get("departDate") or "")
        if not m:
            continue
        day = (datetime.datetime(1970, 1, 1) +
               datetime.timedelta(
                   milliseconds=int(m.group(1)) + 8 * 3600 * 1000)
               ).strftime("%Y-%m-%d")
        if day == date:
            return e.get("price") or 0
    return 0


# ---------- 配对：携程列表页（航班号） ----------
def fetch_list(chrome, dep, arr, date):
    os.environ.setdefault("VIBE_TRIP_CDP",
                           (chrome or {}).get("cdp", "http://127.0.0.1:9333"))
    prof = (chrome or {}).get("profile") or ""
    if prof:
        os.environ.setdefault("VIBE_TRIP_CHROME_PROFILE", prof)
    sys.path.insert(0, HERE)
    from ctrip_flight_list import fetch_flights
    return fetch_flights(dep, arr, date)


def do_pairing(cfg, st):
    """按配置做同航班配对；结果签名变化才播报。"""
    pr = cfg.get("pairing") or {}
    legs = {l["key"]: l for l in cfg.get("legs", [])}
    sig_parts, lines = [], []

    # 国际线列表降级提示（只报一次）
    gated_keys = []
    lists = {}
    for key in set((pr.get("match") or []) + ([pr.get("recommend")] if pr.get("recommend") else [])):
        lg = legs.get(key)
        if not lg:
            continue
        try:
            res = fetch_list(cfg.get("chrome"), lg["dep"], lg["arr"], lg["date"])
        except Exception as e:
            note(f"list {key} error: {str(e)[:80]}")
            continue
        if res.get("gated"):
            gated_keys.append(key)
            continue
        lists[key] = res

    if gated_keys and st.get("alerted", {}).get("intl_login") != "gated":
        alert("⚠️ 国际航班列表需携程登录（旅行浏览器扫码一次），配对核对暂降级；"
              "价格监控不受影响")
        st.setdefault("alerted", {})["intl_login"] = "gated"
    # 注意：intl_login 一旦设置不再清除 —— 携程登录墙时有时无（实测会翻转），
    # 清键会导致每次翻转都重复告警

    # 1) 共享航班（recommend 腿）：推荐两人同航班
    rec_key = pr.get("recommend")
    if rec_key and rec_key in lists and lists[rec_key]["flights"]:
        best = min(lists[rec_key]["flights"], key=lambda f: f["price"])
        line = (f"[{rec_key}] 建议两人同航班: {best['flight']} "
                f"{best['dep_time']}-{best['arr_time']} ¥{best['price']}")
        lines.append(line)
        sig_parts.append("rec:" + best["flight"])

    # 2) 同机航班（match 腿两段）：一段的行程里出现另一段的航班号 = 同一架飞机
    #    例：去程"城市A→城市B→城市C  AB1234+CD5678 经停"的第二段 与 中转段
    #    "城市B→城市C  CD5678"是同一架飞机
    mk = pr.get("match") or []
    if len(mk) == 2 and all(k in lists for k in mk):
        a_key, b_key = mk
        a_items = lists[a_key]["flights"]
        b_items = lists[b_key]["flights"]
        hits = []
        for fb in b_items:
            nums = set(fb.get("flights_all") or [fb["flight"]])
            for fa in a_items:
                common = nums & set(fa.get("flights_all") or [fa["flight"]])
                if common:
                    hits.append((sorted(common)[0], fa, fb))
                    break
        if hits:
            for fn, fa, fb in hits[:3]:
                lines.append(
                    f"[{a_key}×{b_key}] 同机 {fn}: {a_key} 行程 ¥{fa['price']} "
                    f"{fa['dep_time']}→{fa['arr_time']}（含该段） / "
                    f"{b_key} ¥{fb['price']} {fb['dep_time']}-{fb['arr_time']}")
            sig_parts.append("match:" + ",".join(h[0] for h in hits[:3]))
        else:
            lines.append(f"[{a_key}×{b_key}] 两段无同机航班（可接受不同航班）")
            sig_parts.append("match:none")

    if lines:
        sig = "|".join(sig_parts)
        if st.get("alerted", {}).get("pairing") != sig:
            alert("🔀 配对核对\n" + "\n".join(lines))
            st.setdefault("alerted", {})["pairing"] = sig
    return lines


def main():
    global RISE_PCT, RISE_VS_MIN
    cfg_path = os.environ.get("VIBE_TRIP_CONFIG") or os.path.join(
        HERE, "vibe_trip_config.json")
    cfg, err = load_json(cfg_path, None)
    if err == "corrupt":
        print(f"⚠️ vibe-trip monitor: 配置损坏 config corrupt（不静默降级）: "
              f"{cfg_path} | {err}")
        return 2
    if not cfg:
        print(f"⚠️ vibe-trip monitor: 缺少配置 config not found: {cfg_path}")
        return 2
    # 涨价阈值可用配置覆盖：{"rise": {"pct": 0.03, "vs_min_pct": 0.05}}
    rise_cfg = cfg.get("rise") or {}
    RISE_PCT = float(rise_cfg.get("pct", RISE_PCT))
    RISE_VS_MIN = float(rise_cfg.get("vs_min_pct", RISE_VS_MIN))
    # 浏览器环境先落地（CDP 端点 + 登录态 profile），列表页/酒店页共用
    chrome_cfg = cfg.get("chrome") or {}
    if chrome_cfg.get("cdp"):
        os.environ.setdefault("VIBE_TRIP_CDP", chrome_cfg["cdp"])
    if chrome_cfg.get("profile"):
        os.environ.setdefault("VIBE_TRIP_CHROME_PROFILE", chrome_cfg["profile"])
    st_path = os.path.join(HERE, "vibe_trip_state.json")
    st, err = load_json(st_path, {"values": {}, "mins": {}, "alerted": {}})
    if err == "corrupt":
        # 状态损坏绝不能悄悄重置史低：非零退出让 cron 报错、由人处理
        print(f"⚠️ vibe-trip monitor: 状态文件损坏 state corrupt（拒绝静默重置史低）: "
              f"{st_path} | {err} — 请人工恢复/删除后重跑")
        return 6
    values, mins, alerted = st.setdefault("values", {}), \
        st.setdefault("mins", {}), st.setdefault("alerted", {})

    # ---- 逐段价格：三类事件分开（建基线 / 破史低=监控期内 / 无数据） ----
    since = st.setdefault("since", {})
    # 长期史低回灌：JSONL 里的更低值写回 mins（state 被重置/损坏过也不丢史低）
    for k, h in load_low_history().items():
        since.setdefault(k, h["date"])
        if h["price"] < mins.get(k, float("inf")):
            mins[k] = h["price"]
    # 首次建史低档案：把 state 里已有的史低一次性写进 JSONL，此后只在破史低时追加
    if not os.path.exists(LOW_HISTORY):
        for k, v in mins.items():
            if v and v > 0:
                append_low(k, k, v, None, "回填种子")
    unavailable = []
    for lg in cfg.get("legs", []):
        key = lg["key"]
        label = lg.get("label", key)
        cur = 0
        for _attempt in (1, 2):      # 日历接口偶发空返回：重试一次再定性
            try:
                cur = leg_price(lg["dep"], lg["arr"], lg["date"])
            except Exception as e:
                alert(f"⚠️ 价格查询失败({key}): {str(e)[:90]}")
                cur = -1
                break
            if cur:
                break
            time.sleep(4)
        if cur == -1:
            continue
        if not cur:
            # 0 = 当天无航班 或 接口空返回，不可区分 → 不写状态，保留可观测
            unavailable.append(key)
            continue
        prev = mins.get(key)
        prev_run = values.get(key)
        values[key] = cur
        if prev is None:
            mins[key] = cur
            since[key] = time.strftime("%m-%d")
            append_low(key, label, cur, None, "建基线")
            alert(f"✈ {label} 建基线 ¥{cur:g}（首次读数，非史低）")
        elif cur < prev:
            mins[key] = cur
            append_low(key, label, cur, prev, "破史低")
            alert(f"✈ {label} 破史低 ¥{cur:g}（原低 ¥{prev:g}，"
                  f"监控期自 {since.get(key, '?')}）")
        rise_alert(alerted, key, label, cur, prev_run, mins.get(key))
        if VERBOSE:
            note(f"[{key}] {lg['dep']}-{lg['arr']} {lg['date']} = ¥{cur:g} (min ¥{mins.get(key, cur):g})")
    if unavailable and len(unavailable) == len(cfg.get("legs", [])):
        alert("⚠️ 全部航段无价格数据（接口空返回或确无航班，不可区分）："
              "本轮不更新史低，下轮复核")

    # ---- 单合计（史低 + 参考价） ----
    for od in cfg.get("orders", []):
        key = od["key"]
        label = od.get("label", key)
        vals = [values.get(k) for k in od["legs"]]
        if any(v is None or v <= 0 for v in vals):
            continue
        total = sum(vals)
        prev = mins.get(key)
        prev_run = values.get(key)
        values[key] = total
        if prev is None:
            mins[key] = total
            since[key] = time.strftime("%m-%d")
            append_low(key, label, total, None, "建基线")
            alert(f"🧮 {label} 合计建基线 ¥{total:g}（首读）")
        elif total < prev:
            mins[key] = total
            append_low(key, label, total, prev, "破史低")
            alert(f"🧮 {label} 合计破史低 ¥{total:g}（原低 ¥{prev:g}，"
                  f"监控期自 {since.get(key, '?')}）")
        rise_alert(alerted, key, label, total, prev_run, mins.get(key))
        ref = (cfg.get("reference") or {}).get(key)
        if ref and total <= ref and alerted.get(key) != total:
            alert(f"🎯 {label} ¥{total:g} ≤ 参考价 ¥{ref:g}")
            alerted[key] = total
        elif ref and total > ref:
            alerted.pop(key, None)
        if VERBOSE:
            note(f"[{key}] total=¥{total:g} ref={ref}")

    # ---- 配对核对（列表页，尽力而为） ----
    try:
        do_pairing(cfg, st)
    except Exception as e:
        note(f"pairing skipped: {str(e)[:80]}")

    # ---- 酒店（配置驱动，空列表 = 跳过） ----
    for h in cfg.get("hotels", []):
        key = h.get("key", "?")
        try:
            sys.path.insert(0, HERE)
            if h.get("platform") == "agoda":
                from hotel_price_check import check_agoda
                res = check_agoda(h["url"], h["nights"])
            elif h.get("url"):
                # Booking 房产页直查（搜索页会被降级成"无空房"，实测）
                from hotel_price_check import check_booking_property
                res = check_booking_property(h["url"], h["checkin"], h["checkout"],
                                             h["nights"],
                                             room_must=h.get("room_must"))
            else:
                from hotel_price_check import check_booking
                res = check_booking(h["ss"], h["checkin"], h["checkout"],
                                    h["nights"], must=h.get("must") or [h["ss"]])
        except Exception as e:
            alert(f"⚠️ 酒店监控失败({key}): {str(e)[:90]}")
            continue
        if not res.get("found"):
            alert(f"🏨 {key}: 未找到酒店卡片")
            continue
        if res.get("soldout"):
            if alerted.get(key + "_na") != h.get("checkin"):
                alert(f"🏨 {key}: 订满/无空房")
                alerted[key + "_na"] = h.get("checkin")
            continue
        price = res.get("price")
        if price:
            alerted.pop(key + "_na", None)
            prev = mins.get(key)
            prev_run = values.get(key)
            values[key] = price
            if prev is None:
                mins[key] = price
                since[key] = time.strftime("%m-%d")
                append_low(key, key, price, None, "建基线")
                alert(f"🏨 {key} 建基线 {price}元/{h['nights']}晚（首读，非史低）")
            elif price < prev:
                mins[key] = price
                append_low(key, key, price, prev, "破史低")
                alert(f"🏨 {key} 破史低 {price}元/{h['nights']}晚"
                      f"（原低 {prev}元，监控期自 {since.get(key, '?')}）")
            rise_alert(alerted, key, key, price, prev_run, mins.get(key),
                       unit="元", tail=f"（{h['nights']}晚）")
            cap = h.get("cap")
            if cap and price <= cap and alerted.get(key) != price:
                alert(f"🏨 {key} 达预算 {price}元 ≤ {cap}元")
                alerted[key] = price
            elif cap and price > cap:
                alerted.pop(key, None)
            # 跌破基准线（如已订可退款价）= 潜在退旧订新机会。注意：价格更低
            # ≠ 可无损退订，动手前必须比对取消截止日/退款金额/房型权益（SKILL 规则）
            below = h.get("alert_below")
            if below and price < below and alerted.get(key + "_below") != price:
                alert(f"🔔 {key} 跌破基准 {price}元 < {below}元"
                      f"（先比取消截止日/退款额/房型，别默认可无损重订）")
                alerted[key + "_below"] = price
            elif below and price >= below:
                alerted.pop(key + "_below", None)
        if VERBOSE:
            note(f"[hotel {key}] {json.dumps(res, ensure_ascii=False)[:160]}")

    st["runs"] = st.get("runs", 0) + 1
    st["last"] = time.strftime("%Y-%m-%d %H:%M")
    save_json(st_path, st)

    if VERBOSE:
        print("RUN", st["runs"], st["last"])
        for n in NOTES:
            print("  ", n)
        print("  values:", json.dumps(values, ensure_ascii=False))
        print("  mins:", json.dumps(mins, ensure_ascii=False))
    if ALERTS:
        print("✈ vibe-trip 查价播报 " + time.strftime("%m-%d %H:%M"))
        print("源: 携程日历底价API · Booking/Agoda 房产页 | "
              "价格随时可能变动，以下为查询时点读数")
        for a in ALERTS:
            print(a)
        # 每次播报固定带史低对比（史低 = 长期 JSONL 记录，非仅本 state）
        low_lines = low_compare_lines(cfg, values, mins)
        if low_lines:
            print("📉 史低对比（史低为长期记录，存 vibe_trip_low_history.jsonl，"
                  "state 重置也不丢）")
            for ln in low_lines:
                print("  " + ln)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except Exception as e:
        # 非零退出 → no_agent cron 把失败当错误告警，可观测不装死
        print(f"⚠️ vibe-trip monitor fatal: {str(e)[:200]}")
        sys.exit(3)
