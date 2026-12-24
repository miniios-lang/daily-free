#!/usr/bin/env python3
"""AppHunt 今日限免每日采集：只采 deals 页「限免的付费 App」本体限免，
逐个用 iTunes Lookup 核实美区现价为 0 才合并进 data.json 当天批次 iOS 板块。

背景与规则:
  - AppHunt 首页兑换码区 2026-12-23 起采：收 Lifetime 终身版、Pack 礼包，
    以及 1 year 且详情页文案明确无自动续费（nothing renews / nothing is
    charged / without automatic renewal 等）的；剩余量>0、本体价核实为 0，
    详情页 JSON 有 appId/codesLeft/到期日可核实；自动续费订阅试用、未写清
    是否自动续费的 1 year、1 month、折扣码不采（与 promies 同口径）。
  - deals 页是付费 App 本体限免清单（美区价格每日检查），SSR HTML +
    JSON-LD 结构化，条目含 App ID/评分/限免起始日/原价，可自动核实。
  - 只收限免起始日在最近 3 天内的条目，避免把长期免费的旧条目当今日限免；
    折扣（非免费）条目不采；单日上限 5 条；按 App ID 与近7天去重。
  - 中文名/简介/内购走 collect.from_appstore 的 ?l=zh-Hans-CN 页面；国区仍付费的标注美区限免。
防限流: 请求走 collect.fetch（间隔 1-3 秒随机、429 退避）；先批量 Lookup
  核实价格，只对通过的候选逐个抓详情页，核实尝试上限 10 个。

用法: python3 apphunt_collect.py [--dry-run] [--date YYYY-MM-DD]
"""
import datetime, html, json, re, sys
from pathlib import Path
from zoneinfo import ZoneInfo

import collect as C
import common

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
LIMIT = 5
MAX_VERIFY = 10
RECENT_DAYS = 3
DEALS_URL = "https://apphunt.app/zh-hans/deals"
# 1 年免费放行条件：详情页文案明确无自动续费；没写清的不收
NO_AUTO_RENEW = re.compile(
    r"(no\s+auto[- ]?renew|without\s+automatic\s+renewal"
    r"|nothing\s+renews|does\s+not\s+auto[- ]?renew"
    r"|won'?t\s+be\s+charged|will\s+not\s+be\s+charged"
    r"|nothing\s+(is\s+)?charged|no\s+automatic\s+renewal)", re.I)
AUTO_RENEW = re.compile(
    r"(auto[- ]?renewing|renews\s+automatically"
    r"|then\s+[^.]{0,30}?(per\s+month|/month|monthly\s+subscription)"
    r"|cancel\s+before\s+(it\s+)?renews|unless\s+cancel)", re.I)


def parse_start_date(text, today):
    """'免费，自12月21日起' -> date；解析不到返回 None。"""
    m = re.search(r"免费，自(\d{1,2})月(\d{1,2})日起", text)
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    try:
        d = datetime.date(today.year, month, day)
    except ValueError:
        return None
    if d > today + datetime.timedelta(days=1):  # 跨年：12月看到1月条目等
        d = datetime.date(today.year - 1, month, day)
    return d


def candidates(today):
    """deals 页本体限免条目: [{app_id,name,rating,start,orig}]，按页面顺序。"""
    page = C.fetch(DEALS_URL)
    out, seen = [], set()
    for app_id, seg in re.findall(
            r'<a class="app-list-item" href="/zh-hans/deal/(\d+)">(.*?)</a>',
            page, re.S):
        if app_id in seen:
            continue
        text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", seg))).strip()
        if "免费，自" not in text:  # 折扣条目（立减 x%）不采
            continue
        seen.add(app_id)
        name_m = re.search(r"<h4>(.*?)</h4>", seg, re.S)
        rating_m = re.search(r"★\s*([0-5]\.\d)", text)
        # 含「+ 内购」徽标时 price-old 可能是内购价，歧义下不作本体原价
        old_m = None if "iap-badge" in seg else \
            re.search(r'class="price-old">([^<]+)<', seg)
        out.append(dict(
            app_id=app_id,
            name=html.unescape(re.sub(r"<[^>]+>", "", name_m.group(1))).strip()
                 if name_m else "",
            rating=float(rating_m.group(1)) if rating_m else None,
            start=parse_start_date(text, today),
            orig=old_m.group(1).strip() if old_m else ""))
    return out


def redeem_candidates():
    """首页兑换码 tile: [{slug,name,remain,total,kind}]，留 Lifetime/Pack/1 year。"""
    page = C.fetch("https://apphunt.app/")
    out, seen_slug = [], set()
    for slug, seg in re.findall(r'<a class="tile" href="/app/([^"]+)">(.*?)</a>', page, re.S):
        if slug in seen_slug or "Promo code" not in seg:
            continue
        chips = [c.strip() for c in re.findall(r'class="offer-chip">([^<]+)<', seg)]
        # Lifetime 终身版 + Pack 礼包（2026-12-23 放宽，前提免费）；
        # 1 year 先留候选，详情页核实明确无自动续费才收；1 month 不收
        kind = next((c for c in chips if c in ("Lifetime", "Pack", "1 year")), "")
        if not kind:
            continue
        m = re.search(r'class="codes-left"><strong>([\d,]+)</strong> of ([\d,]+) codes left', seg)
        if not m:
            continue
        seen_slug.add(slug)
        name_m = re.search(r'class="app-name">([^<]+)<', seg)
        out.append(dict(slug=slug, kind=kind,
                        name=html.unescape(name_m.group(1)).strip() if name_m else slug,
                        remain=int(m.group(1).replace(",", "")),
                        total=int(m.group(2).replace(",", ""))))
    return out


def redeem_detail(slug):
    """详情页内嵌 JSON: appId/codesLeft/total/到期日，核实不到返回 None。"""
    page = C.fetch(f"https://apphunt.app/app/{slug}")
    m = re.search(r'\\"appId\\":\\"(\d{6,})\\"', page)
    if not m:
        m = re.search(r'"appId":"(\d{6,})"', page)
    if not m:
        return None
    left = re.search(r'\\"codesLeft\\":(\d+)', page) or re.search(r'"codesLeft":(\d+)', page)
    exp = re.search(r'\\"expiresAt\\":\\"([0-9T:.-]+)Z\\"', page) or \
        re.search(r'"expiresAt":"([0-9T:.-]+)Z"', page)
    text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page)))
    return dict(app_id=m.group(1),
                remain=int(left.group(1)) if left else None,
                expires=exp.group(1)[:10] if exp else "",
                no_auto=bool(NO_AUTO_RENEW.search(text)),
                auto_bad=bool(AUTO_RENEW.search(text)))


def main():
    dry = "--dry-run" in sys.argv
    target_date = None
    if "--date" in sys.argv:
        target_date = sys.argv[sys.argv.index("--date") + 1]
    now = datetime.datetime.now(TZ)
    today = now.date()
    day_date = target_date or now.strftime("%Y-%m-%d")

    data = common.load_data()
    seen, seen_slug, today_by_app = set(), set(), {}
    for day in data.get("days", []):
        recent = common.in_dedup_window(day.get("date"), day_date)
        for a in day.get("apps", []):
            url = a.get("claimUrl") or ""
            m = re.search(r"(?:/id|id=)(\d{6,})", url)
            aid = m.group(1) if m else str(a.get("appId") or "")
            if aid and recent:
                seen.add(aid)
            if aid and day["date"] == day_date and "apphunt.app" not in url:
                today_by_app[aid] = a
            m = re.search(r"apphunt\.app/app/([^/?#]+)", url)
            if m and recent:
                seen_slug.add(m.group(1))

    try:
        cands = candidates(today)
    except Exception as ex:
        print(f"[告警] AppHunt deals 抓取失败: {ex}，本轮退出不硬重试")
        return
    print(f"AppHunt deals 解析到本体限免候选 {len(cands)} 个")
    if not cands:
        print("[告警] 解析到 0 个候选（页面结构可能已变），本轮退出")
        return

    # 先筛近期 + 未收录，再批量 Lookup 核实美区/国区现价，减少详情页请求
    pool = []
    for c in cands:
        name = c["name"] or c["app_id"]
        if c["app_id"] in seen:
            print(f"跳过 [已收录] {name}"); continue
        if c["start"] is None or (today - c["start"]).days > RECENT_DAYS \
                or c["start"] > today:
            print(f"跳过 [非近期限免 {c['start']}] {name}"); continue
        pool.append(c)
    pool = pool[:MAX_VERIFY]
    us = C.lookup_many([c["app_id"] for c in pool], "us")
    cn = C.lookup_many([c["app_id"] for c in pool], "cn")

    fresh = []
    for c in pool:
        if len(fresh) >= LIMIT:
            break
        name = c["name"] or c["app_id"]
        info = us.get(c["app_id"])
        if not info:
            print(f"跳过 [美区 Lookup 无此应用] {name}"); continue
        if (info.get("price") or 0) != 0:
            print(f"跳过 [美区现价非0: {info.get('formattedPrice')}] {name}"); continue
        url = f"https://apps.apple.com/app/id{c['app_id']}"
        e = C.collect(url, "ios", "本体限免")
        if not e.get("name") or e["name"].startswith("（抓取失败"):
            print(f"跳过 [采集失败] {name}"); continue
        cn_info = cn.get(c["app_id"])
        cn_free = bool(cn_info) and (cn_info.get("price") or 0) == 0
        if c["orig"]:
            e["originalPrice"] = c["orig"]
        region_note = "" if cn_free else "（美区限免）"
        e["deal"] = (f"原价 {e['originalPrice']}，本体限时免费{region_note}"
                     if e.get("originalPrice") and e["originalPrice"] != "付费应用"
                     else f"本体限时免费{region_note}")
        fresh.append(e)
        print(f"新增 [ios/本体限免] {e['name']} 原价{e.get('originalPrice') or '?'} "
              f"起始{c['start']} 国区{'免费' if cn_free else '付费/无'}")

    # ---- 兑换码区：Lifetime 终身版、剩余>0、本体价 0 才收/升级 ----
    upgraded = 0
    try:
        rcands = redeem_candidates()
    except Exception as ex:
        print(f"[告警] AppHunt 兑换码区抓取失败: {ex}，跳过本区")
        rcands = []
    print(f"AppHunt 兑换码区 Lifetime/Pack/1年免费候选 {len(rcands)} 个")
    checked = 0
    for c in rcands:
        if upgraded + sum(1 for e in fresh if e.get("type") == "兑换链接") >= LIMIT:
            break
        if c["slug"] in seen_slug or c["remain"] <= 0:
            continue
        if checked >= 8:
            break
        checked += 1
        try:
            det = redeem_detail(c["slug"])
        except Exception as ex:
            print(f"跳过 [详情抓取失败 {ex}] {c['name']}"); continue
        if not det:
            print(f"跳过 [详情无 appId] {c['name']}"); continue
        if c.get("kind") == "1 year" and (det["auto_bad"] or not det["no_auto"]):
            print(f"跳过 [1年免费但自动续费或未写清无自动续费] {c['name']}"); continue
        remain = det["remain"] if det["remain"] is not None else c["remain"]
        if remain <= 0:
            print(f"跳过 [已领完] {c['name']}"); continue
        aid = det["app_id"]
        is_upgrade = aid in today_by_app
        # slug 未见过=新兑换活动（新码），即使应用近7天收过也允许收；
        # 今日刊已有普通条目则走原地升级（is_upgrade）
        if aid in seen and not is_upgrade and c["slug"] in seen_slug:
            print(f"跳过 [近7天已收录] {c['name']}"); continue
        info = (C.lookup_many([aid], "us") or {}).get(aid)
        if not info or (info.get("price") or 0) != 0:
            print(f"跳过 [本体价非0/无] {c['name']}"); continue
        promo_url = f"https://apphunt.app/app/{c['slug']}"
        kind_txt = {"Lifetime": "终身版", "Pack": "礼包",
                    "1 year": "Pro 免费1年、无自动续费"}.get(c.get("kind"), "终身版")
        deal = (f"限量兑换码：{kind_txt}，点链接领码后在 App Store 兑换，"
                f"先到先得（剩余 {remain}/{c['total']}）")
        if is_upgrade:
            e = today_by_app[aid]
            if not dry:
                e["type"] = "兑换链接"
                e["claimUrl"] = promo_url
                e["appId"] = aid
                e["deal"] = deal
                if det["expires"]:
                    e["freeUntil"] = det["expires"]
            upgraded += 1
            print(f"{'将升级' if dry else '升级'} [ios/兑换链接] {e['name']} 剩余{remain}/{c['total']}")
            continue
        e = C.collect(f"https://apps.apple.com/app/id{aid}", "ios", "兑换链接")
        if not e.get("name") or e["name"].startswith("（抓取失败"):
            print(f"跳过 [采集失败] {c['name']}"); continue
        e["type"] = "兑换链接"
        e["claimUrl"] = promo_url
        e["appId"] = aid
        e["deal"] = deal
        if det["expires"]:
            e["freeUntil"] = det["expires"]
        fresh.append(e)
        print(f"新增 [ios/兑换链接] {e['name']} 剩余{remain}/{c['total']}")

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
    latest = data["days"][0]
    common.save_data(data)
    print(f"已写入 data.json：{day_date} 新增 {len(fresh)} 条、升级 {upgraded} 条，共 {len(day['apps'])} 条")


if __name__ == "__main__":
    main()
