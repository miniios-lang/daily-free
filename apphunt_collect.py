#!/usr/bin/env python3
"""AppHunt 今日限免每日采集：只采 deals 页「限免的付费 App」本体限免，
逐个用 iTunes Lookup 核实美区现价为 0 才合并进 data.json 当天批次 iOS 板块。

背景与规则:
  - AppHunt 首页/兑换码页与 promies.net 都是限量兑换码、需站内登录领取，
    剩余量与领取结果无法自动核实，且混有付费折扣码/订阅试用，一律不采。
  - deals 页是付费 App 本体限免清单（美区价格每日检查），SSR HTML +
    JSON-LD 结构化，条目含 App ID/评分/限免起始日/原价，可自动核实。
  - 只收限免起始日在最近 3 天内的条目，避免把长期免费的旧条目当今日限免；
    折扣（非免费）条目不采；单日上限 5 条；按 App ID 与全部日期去重。
  - 国区中文名/简介优先走 collect.from_appstore；国区仍付费的标注美区限免。
防限流: 请求走 collect.fetch（间隔 1-3 秒随机、429 退避）；先批量 Lookup
  核实价格，只对通过的候选逐个抓详情页，核实尝试上限 10 个。

用法: python3 apphunt_collect.py [--dry-run] [--date YYYY-MM-DD]
"""
import datetime, html, json, re, sys
from pathlib import Path
from zoneinfo import ZoneInfo

import collect as C

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
LIMIT = 5
MAX_VERIFY = 10
RECENT_DAYS = 3
DEALS_URL = "https://apphunt.app/zh-hans/deals"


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


def main():
    dry = "--dry-run" in sys.argv
    target_date = None
    if "--date" in sys.argv:
        target_date = sys.argv[sys.argv.index("--date") + 1]
    now = datetime.datetime.now(TZ)
    today = now.date()
    day_date = target_date or now.strftime("%Y-%m-%d")

    data_path = HERE / "data.json"
    data = json.loads(data_path.read_text(encoding="utf-8"))
    seen = set()
    for day in data.get("days", []):
        for a in day.get("apps", []):
            m = re.search(r"(?:/id|id=)(\d{6,})", a.get("claimUrl") or "")
            if m:
                seen.add(m.group(1))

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

    if dry:
        print(json.dumps(fresh, ensure_ascii=False, indent=2))
        print(f"dry-run：将新增 {len(fresh)} 条，未写文件")
        return
    if not fresh:
        print("无可新增条目，不改文件")
        return
    day = next((x for x in data.get("days", []) if x["date"] == day_date), None)
    if day is None:
        day = {"date": day_date, "updatedAt": "", "apps": []}
        data.setdefault("days", []).append(day)
    day["apps"] = fresh + day["apps"]
    day["updatedAt"] = now.strftime("%Y-%m-%d %H:%M")
    data["days"].sort(key=lambda x: x["date"], reverse=True)
    latest = data["days"][0]
    data["date"], data["updatedAt"], data["apps"] = \
        latest["date"], latest["updatedAt"], latest["apps"]
    data_path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    print(f"已写入 data.json：{day_date} 新增 {len(fresh)} 条，共 {len(day['apps'])} 条")


if __name__ == "__main__":
    main()
