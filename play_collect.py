#!/usr/bin/env python3
"""Google Play 本体限免每日采集：AppBrain deals 为主源，只收 -100% 本体限免，
逐个打开 Play 详情页核实现价为 0 才合并进 data.json 当天批次 Android 板块。

规则:
  - 只采本体限免 (-100%); 折扣与内购限免无法自动核实, 一律不采
  - 过滤: 评分 <4.0、安装量 <1 万、图标包/壁纸类低质应用
  - 去重: 与 data.json 全部日期已有条目按包名去重; 单日上限 5 条
  - 简介标注需海外 Google Play 账号; 原价/截止天数写入条目
防限流: 请求走 collect.fetch (间隔 1-3 秒随机、429 退避); AppBrain 被
  Cloudflare 拦截 (403/429) 或解析不到时告警并降级 9to5Toys 每日 Play
  deals 文章 (FREE (Reg. $x) 条目), 同样逐个核实 Play 现价; 核实尝试
  上限 12 个, 不硬重试, 失败等明天班次。

用法: python3 play_collect.py [--dry-run] [--date YYYY-MM-DD]
"""
import datetime, html, json, re, sys
from pathlib import Path
from zoneinfo import ZoneInfo

import collect as C

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
LIMIT = 5
MAX_VERIFY = 12
SKIP_WORDS = ("icon pack", "wallpaper", "图标包", "壁纸", "launcher theme")


def parse_installs(s):
    """'10,000+'/'10K+'/'1,000,000+' -> 数字; 解析不到返回 None。"""
    if not s:
        return None
    s = str(s).replace(",", "").strip().rstrip("+")
    mult = 1
    if s and s[-1] in "KMB":
        mult = {"K": 10**3, "M": 10**6, "B": 10**9}[s[-1]]
        s = s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return None


def appbrain_candidates():
    """AppBrain deals 页 -100% 条目: [{pkg,name,rating,installs,orig,days}]"""
    page = C.fetch("https://www.appbrain.com/deals")
    if "Just a moment" in page or "challenges.cloudflare" in page:
        raise RuntimeError("AppBrain 被 Cloudflare 拦截")
    out, seen = [], set()
    # 按 /app/<slug>/<pkg> 链接切段, 段内文本含评分/安装量/折扣/原价/截止
    parts = re.split(r'href="/app/[^"/]+/([A-Za-z0-9._]+)"', page)
    for i in range(1, len(parts) - 1, 2):
        pkg, seg = parts[i], parts[i + 1][:4000]
        if pkg in seen:
            continue
        text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", seg)))
        if "-100%" not in text:
            continue
        seen.add(pkg)
        name_m = re.search(r'title="([^"]+)"', seg) or re.search(r'alt="([^"]+)"', seg)
        rating_m = re.search(r"\b([0-5]\.\d)\b", text)
        inst_m = re.search(r"([\d,]+)\+ downloads", text)
        orig_m = re.search(r"\$([\d.]+)\s+FREE", text, re.I)
        days_m = re.search(r"ends in (\d+) days?", text)
        out.append(dict(pkg=pkg, name=name_m.group(1) if name_m else "",
                        rating=float(rating_m.group(1)) if rating_m else None,
                        installs=parse_installs(inst_m.group(1)) if inst_m else None,
                        orig=f"${orig_m.group(1)}" if orig_m else "",
                        days=int(days_m.group(1)) if days_m else None))
    return out


def toys_candidates():
    """降级源: 9to5Toys RSS 最新 Android deals 文章的 FREE (Reg. $x) 条目。"""
    feed = C.fetch("https://9to5toys.com/feed/")
    article = None
    for it in re.findall(r"<item>(.*?)</item>", feed, re.S):
        t = re.search(r"<title>(.*?)</title>", it, re.S)
        link = re.search(r"<link>(.*?)</link>", it, re.S)
        if t and link and "Android app deals" in html.unescape(t.group(1)):
            article = html.unescape(link.group(1)).strip()
            break
    if not article:
        raise RuntimeError("9to5Toys RSS 无 Android deals 文章")
    print(f"降级源文章: {article}")
    page = C.fetch(article)
    out, seen = [], set()
    # 文章格式: 应用名<br><br><a href="...details?id=包名"><strong>FREE</strong> (Reg. $5)</a>
    pat = re.compile(
        r'([^<>]{2,80})<br>\s*<br>\s*<a href="https://play\.google\.com/store/apps/details\?id=([A-Za-z0-9._]+)"[^>]*>'
        r'\s*(?:<[^>]+>\s*)*FREE\s*(?:<[^>]+>\s*)*\(Reg\.\s*\$([\d.]+)\)', re.S)
    for name, pkg, orig in pat.findall(page):
        if pkg in seen:
            continue
        seen.add(pkg)
        out.append(dict(pkg=pkg,
                        name=html.unescape(re.sub(r"<[^>]+>", "", name)).strip(),
                        rating=None, installs=None, orig=f"${orig}", days=None))
    return out


def main():
    dry = "--dry-run" in sys.argv
    target_date = None
    if "--date" in sys.argv:
        target_date = sys.argv[sys.argv.index("--date") + 1]
    now = datetime.datetime.now(TZ)
    day_date = target_date or now.strftime("%Y-%m-%d")

    data_path = HERE / "data.json"
    data = json.loads(data_path.read_text(encoding="utf-8"))
    seen = set()
    for day in data.get("days", []):
        for a in day.get("apps", []):
            m = re.search(r"play\.google\.com/store/apps/details\?id=([A-Za-z0-9._]+)",
                          a.get("claimUrl") or "")
            if m:
                seen.add(m.group(1))

    try:
        cands = appbrain_candidates()
        print(f"AppBrain deals 解析到 -100% 候选 {len(cands)} 个")
        if not cands:
            raise RuntimeError("AppBrain 解析到 0 个 -100% 条目（页面结构可能已变）")
    except Exception as ex:
        print(f"[告警] AppBrain 主源失败: {ex}，降级 9to5Toys")
        try:
            cands = toys_candidates()
        except Exception as ex2:
            print(f"[告警] 降级源也失败: {ex2}，本轮退出不硬重试")
            return
        print(f"9to5Toys 解析到 FREE 候选 {len(cands)} 个")

    fresh, verified = [], 0
    for c in cands:
        if len(fresh) >= LIMIT or verified >= MAX_VERIFY:
            break
        pkg, name = c["pkg"], c.get("name") or pkg
        if pkg in seen:
            print(f"跳过 [已收录] {name} ({pkg})"); continue
        if any(w in name.lower() for w in SKIP_WORDS):
            print(f"跳过 [图标包/壁纸类] {name}"); continue
        if c.get("rating") is not None and c["rating"] < 4.0:
            print(f"跳过 [评分 {c['rating']} <4.0] {name}"); continue
        if c.get("installs") is not None and c["installs"] < 10000:
            print(f"跳过 [安装量 {c['installs']} <1万] {name}"); continue
        seen.add(pkg)
        verified += 1
        url = f"https://play.google.com/store/apps/details?id={pkg}"
        e = C.collect(url, "android", "本体限免")
        if not e.get("name") or e["name"].startswith("（抓取失败"):
            print(f"跳过 [Play 页核实不到] {name} ({pkg})"); continue
        if e.get("price") != "免费":
            print(f"跳过 [Play 现价非0: {e.get('price')}] {e['name']}"); continue
        rating = None
        try:
            rating = float(e["rating"]) if e.get("rating") else c.get("rating")
        except ValueError:
            rating = c.get("rating")
        if rating is not None and rating < 4.0:
            print(f"跳过 [评分 {rating} <4.0] {e['name']}"); continue
        installs = parse_installs((e.get("subtitle") or "").split(" ")[0]) or c.get("installs")
        if installs is not None and installs < 10000:
            print(f"跳过 [安装量 {installs} <1万] {e['name']}"); continue
        if any(w in e["name"].lower() for w in SKIP_WORDS):
            print(f"跳过 [图标包/壁纸类] {e['name']}"); continue
        e["originalPrice"] = e.get("originalPrice") or c.get("orig") or ""
        if c.get("days") is not None and not e.get("freeUntil"):
            e["freeUntil"] = (now.date() + datetime.timedelta(days=c["days"])).isoformat()
        e["deal"] = (f"原价 {e['originalPrice']}，本体限时免费" if e["originalPrice"]
                     else "本体限时免费") + "，需海外 Google Play 账号领取"
        if "海外" not in e.get("description", ""):
            e["description"] = (e["description"] + " 需海外 Google Play 账号领取。").strip()
        fresh.append(e)
        print(f"新增 [android/本体限免] {e['name']} 原价{e['originalPrice'] or '?'} "
              f"评分{e.get('rating') or '?'} {e.get('subtitle') or ''}")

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
