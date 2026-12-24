#!/usr/bin/env python3
"""promies.net 限量兑换码采集：只采 iOS 免费终身版/完整版/无自动续费1年免费兑换，
列表页显示剩余量与剩余时间，逐条核实后合并进 data.json 当天批次 iOS 板块。

背景与规则:
  - promies 兑换页需点开领个人兑换链接再到 App Store 兑换，claimUrl 用
    promies 兑换页链接，类型标「兑换链接」，说明里写清限量与核实到的剩余量。
  - 只收文案明确 Free Lifetime / Full Game Free 类（终身版/完整版免费），
    以及 1 年免费且文案明确无自动续费（no auto-renewal / won't be charged
    等）的；自动续费订阅试用、未写清是否自动续费的 1 year free、几个月
    免费、折扣（% off、付费价）、Android 条目一律不收；剩余量为 0 跳过。
  - 本体价用 iTunes Lookup 核实美区现价为 0 才收（兑换的是内购终身版/完整版，
    本体付费的应用兑换码口径不成立）。
  - 去重键：promotion UUID（claimUrl 内）+ App Store id（其他渠道条目
    claimUrl 内），与近7天去重。若同一应用已在今日刊但被其他渠道按
    内购限免收录（claimUrl 是普通 App 链接、领不到码），原地升级为
    兑换链接条目（改类型/说明/claimUrl），不重复新增。
  - 中文名/简介/内购走 collect.from_appstore 的 ?l=zh-Hans-CN 页面；
    单轮上限 5 条（新增+升级合计）。
防限流: 请求走 collect.fetch（完整浏览器标识、间隔 1-3 秒随机、429 退避）；
  先批量 Lookup 核实价格，只对通过的候选逐个抓详情页。

用法: python3 promies_collect.py [--dry-run] [--date YYYY-MM-DD]
"""
import datetime, html, json, re, sys
from pathlib import Path
from zoneinfo import ZoneInfo

import collect as C
import common

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
LIMIT = 5
LIST_URL = "https://www.promies.net/promotions"

# 明确排除：折扣 / 试用 / 几个月免费（先于接受规则判断）；
# 礼包类 2026-12-23 用户放宽：只要现价 Free 就收
EXCLUDE = re.compile(r"(%\s*off|\btrial\b|\bsale\b)", re.I)
# 几个月/几周/几天免费：订阅试用类，一律不收
SHORT_FREE = re.compile(
    r"((\d+|one|two|three|six)\s*(free\s+)?(months?|weeks?|days?)\b[^.]{0,20}?\bfree\b"
    r"|\bfree\s+(\d+|one|two|three|six)\s*(months?|weeks?|days?)\b"
    r"|\b(months?|weeks?)\s+free\b)", re.I)
# 1 年免费（含 one free year / 1 year free / free 1 year 等写法）
ONE_YEAR_FREE = re.compile(
    r"(\b(one|1|twelve|12)\s*(free\s+)?years?\b[^.]{0,20}?\bfree\b"
    r"|\bfree\s+(one|1)\s+years?\b|\bone\s+free\s+years?\b|\byears?\s+free\b)", re.I)
# 文案明确无自动续费才放行 1 年免费；没写清的不收
NO_AUTO_RENEW = re.compile(
    r"(no\s+auto[- ]?renew|without\s+automatic\s+renewal"
    r"|nothing\s+renews|does\s+not\s+auto[- ]?renew"
    r"|won'?t\s+be\s+charged|will\s+not\s+be\s+charged"
    r"|nothing\s+(is\s+)?charged|no\s+automatic\s+renewal)", re.I)
# 自动续费迹象（与无自动续费表述同时出现时以此为准排除）
AUTO_RENEW = re.compile(
    r"(auto[- ]?renewing|renews\s+automatically|automatic\s+renewal\s+subscription"
    r"|then\s+[^.]{0,30}?(per\s+month|/month|monthly\s+subscription)"
    r"|cancel\s+before\s+(it\s+)?renews|unless\s+cancel)", re.I)
# 接受：免费终身版 / 免费完整版 / 免费礼包；文案没写清的（如节日活动）
# 只要列表页现价 Free 且有原价对照也收（reject_reason 里兜底）
ACCEPT = re.compile(
    r"(free\s+lifetime|lifetime[^.]{0,30}?\bfree\b|free\s+for\s+life"
    r"|full\s+game[^.]{0,20}?\bfree\b|free\s+full\s+game|\bpack\b)", re.I)


def _text(seg):
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", seg))).strip()


def candidates():
    """列表页卡片: [{uuid,app_id,name,platform,desc,remain,total,orig,price}]。"""
    page = C.fetch(LIST_URL)
    out = []
    for seg in re.split(r'class="card-container', page)[1:]:
        uuid_m = re.search(r'href="/promotion/([0-9a-fA-F-]{36})"', seg)
        if not uuid_m:
            continue
        name_m = re.search(r"<h3[^>]*>(.*?)</h3>", seg, re.S)
        plat_m = re.search(r">\s*(iOS|Android)\s*</div>", seg)
        desc_m = re.search(r'<p[^>]*class="text-gray-600[^"]*"[^>]*>(.*?)</p>',
                           seg, re.S)
        rem_m = re.search(r"<span>\s*([\d,]+)\s*</span>\s*<span>/</span>"
                          r"\s*<span>\s*([\d,]+)\s*</span>", seg)
        price_m = re.search(r'line-through[^>]*>([^<]+)</span>\s*'
                            r'<span[^>]*>([^<]+)</span>', seg, re.S)
        app_m = re.search(r"apps\.apple\.com/[^\"']*?/id(\d{6,})", seg)
        out.append(dict(
            uuid=uuid_m.group(1),
            app_id=app_m.group(1) if app_m else "",
            name=_text(name_m.group(1)) if name_m else "",
            platform=plat_m.group(1) if plat_m else "",
            desc=_text(desc_m.group(1)) if desc_m else "",
            remain=int(rem_m.group(1).replace(",", "")) if rem_m else None,
            total=int(rem_m.group(2).replace(",", "")) if rem_m else None,
            orig=price_m.group(1).strip() if price_m else "",
            price=price_m.group(2).strip() if price_m else ""))
    return out


def reject_reason(c):
    """不合格返回原因，合格返回空串。"""
    if c["platform"] != "iOS":
        return f"非 iOS（{c['platform'] or '未知'}）"
    if not c["app_id"]:
        return "列表页无 App Store id"
    if c["remain"] is None:
        return "剩余量无法核实"
    if c["remain"] <= 0:
        return f"剩余量为 0（{c['remain']}/{c['total']}）"
    if c["price"].upper() != "FREE":
        return f"非免费兑换（现价 {c['price'] or '未知'}）"
    text = f"{c['name']} {c['desc']}"
    if EXCLUDE.search(text):
        return "折扣/试用类"
    if SHORT_FREE.search(text):
        return "几个月免费的订阅试用"
    if ONE_YEAR_FREE.search(text):
        if AUTO_RENEW.search(text) or not NO_AUTO_RENEW.search(text):
            return "1年免费但自动续费或未写清无自动续费"
        return ""
    if not ACCEPT.search(text) and not c["orig"]:
        return "文案未明确免费且无原价对照"
    return ""


def deal_text(c):
    orig = c["orig"]
    if re.fullmatch(r"[\d.]+", orig or ""):
        orig = "$" + orig
    if ONE_YEAR_FREE.search(c["desc"]):
        mac = ("Mac only，iPhone/iPad 不能用；"
               if re.search(r"mac\s+only|does not work on iPhone", c["desc"], re.I)
               else "")
        orig_txt = f"（原价 {orig}/年）" if orig else ""
        return (f"限量兑换码：{mac}Pro 免费1年、无自动续费{orig_txt}，"
                f"点链接领码后在 App Store 兑换，先到先得"
                f"（剩余 {c['remain']}/{c['total']}）")
    kind = "完整版" if re.search(r"full\s+game", c["desc"], re.I) else "终身版"
    orig_txt = f"原价 {orig}，" if orig else ""
    return (f"限量兑换码：{kind}{orig_txt}点链接领码后在 App Store 兑换，"
            f"先到先得（剩余 {c['remain']}/{c['total']}）")


def main():
    dry = "--dry-run" in sys.argv
    target_date = None
    if "--date" in sys.argv:
        target_date = sys.argv[sys.argv.index("--date") + 1]
    now = datetime.datetime.now(TZ)
    day_date = target_date or now.strftime("%Y-%m-%d")

    data = common.load_data()
    seen_uuid, seen_app, today_by_app = set(), set(), {}
    for day in data.get("days", []):
        recent = common.in_dedup_window(day.get("date"), day_date)
        for a in day.get("apps", []):
            url = a.get("claimUrl") or ""
            m = re.search(r"promies\.net/promotion/([0-9a-fA-F-]{36})", url)
            if m and recent:
                seen_uuid.add(m.group(1))
            m = re.search(r"(?:/id|id=)(\d{6,})", url)
            aid = m.group(1) if m else str(a.get("appId") or "")
            if aid and recent:
                seen_app.add(aid)
            if aid and day["date"] == day_date and "promies.net" not in url:
                today_by_app[aid] = a

    try:
        cands = candidates()
    except Exception as ex:
        print(f"[告警] promies 列表页抓取失败: {ex}，本轮退出不硬重试")
        return
    print(f"promies 列表页解析到卡片 {len(cands)} 个")
    if not cands:
        print("[告警] 解析到 0 个卡片（页面结构可能已变），本轮退出")
        return

    pool = []  # (候选, 是否升级今日刊已有条目)
    for c in cands:
        name = c["name"] or c["uuid"]
        reason = reject_reason(c)
        if reason:
            print(f"跳过 [{reason}] {name}"); continue
        if c["uuid"] in seen_uuid:
            print(f"跳过 [已收录 promies 兑换] {name}"); continue
        # uuid 未见过=新兑换活动（新码），应用近7天收过也允许收；
        # 今日刊已有普通条目走原地升级，不新增重复条目
        if c["app_id"] in seen_app and c["app_id"] not in today_by_app \
                and c["uuid"] in seen_uuid:
            print(f"跳过 [近7天已收录] {name}"); continue
        pool.append((c, c["app_id"] in today_by_app))

    us = C.lookup_many([c["app_id"] for c, _ in pool], "us")
    fresh, upgraded = [], 0
    for c, is_upgrade in pool:
        if len(fresh) + upgraded >= LIMIT:
            print(f"跳过 [单轮上限 {LIMIT} 条] {c['name']}"); continue
        info = us.get(c["app_id"])
        if not info:
            print(f"跳过 [美区 Lookup 无此应用] {c['name']}"); continue
        if (info.get("price") or 0) != 0:
            print(f"跳过 [本体价非0: {info.get('formattedPrice')}] {c['name']}")
            continue
        promo_url = f"https://www.promies.net/promotion/{c['uuid']}"
        if is_upgrade:
            e = today_by_app[c["app_id"]]
            if dry:
                print(f"将升级 [ios/兑换链接] {e['name']} 剩余{c['remain']}/{c['total']}")
            else:
                e["type"] = "兑换链接"
                e["claimUrl"] = promo_url
                e["appId"] = c["app_id"]  # claimUrl 变 promies 后留 app id 防其他渠道重复收录
                e["deal"] = deal_text(c)
                if c["orig"]:
                    e["originalPrice"] = c["orig"]
                print(f"升级 [ios/兑换链接] {e['name']} 剩余{c['remain']}/{c['total']}")
            upgraded += 1
            continue
        url = f"https://apps.apple.com/app/id{c['app_id']}"
        e = C.collect(url, "ios", "兑换链接")
        if not e.get("name") or e["name"].startswith("（抓取失败"):
            print(f"跳过 [采集失败] {c['name']}"); continue
        e["type"] = "兑换链接"
        e["claimUrl"] = promo_url
        e["appId"] = c["app_id"]
        e["deal"] = deal_text(c)
        if c["orig"]:
            e["originalPrice"] = c["orig"]
        fresh.append(e)
        print(f"新增 [ios/兑换链接] {e['name']} 原价{c['orig'] or '?'} "
              f"剩余{c['remain']}/{c['total']}")

    if dry:
        print(json.dumps(fresh, ensure_ascii=False, indent=2))
        print(f"dry-run：将新增 {len(fresh)} 条、升级 {upgraded} 条，未写文件")
        return
    if not fresh and not upgraded:
        print("无可新增/升级条目，不改文件")
        return
    day = next((x for x in data.get("days", []) if x["date"] == day_date), None)
    if day is None:
        day = {"date": day_date, "updatedAt": "", "apps": []}
        data.setdefault("days", []).append(day)
    day["apps"] = fresh + day["apps"]
    day["updatedAt"] = now.strftime("%Y-%m-%d %H:%M")
    data["days"].sort(key=lambda x: x["date"], reverse=True)
    common.save_data(data)
    print(f"已写入 data.json：{day_date} 新增 {len(fresh)} 条、升级 {upgraded} 条，"
          f"共 {len(day['apps'])} 条")


if __name__ == "__main__":
    main()
