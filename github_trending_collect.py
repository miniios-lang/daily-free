#!/usr/bin/env python3
"""GitHub 热门项目每日采集：Search API 查近 7 天新建、星标最高的仓库，
过滤纯列表/教程类后合并进 data.json 当天批次 GitHub 板块。

规则:
  - 查询: created:>近7天 sort=stars, 取前 20
  - 过滤: fork、无描述、名称/描述含 awesome/interview/roadmap/tutorial/
    course/book 等纯列表教程词
  - 去重: 与 data.json 全部日期已有 GitHub 条目按仓库全名去重
  - 单次上限 5 条, type 开源推荐; 无新增不改文件
防限流: 只发 1 次搜索请求 (未授权 API 60 次/小时足够); 429 直接退出
  本轮不硬重试, 等明天班次。

用法: python3 github_trending_collect.py [--dry-run] [--date YYYY-MM-DD]
"""
import datetime, json, re, sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import collect as C

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
LIMIT = 5
SKIP_WORDS = ("awesome", "interview", "roadmap", "tutorial", "course",
              "book", "cheatsheet", "study", "learning", "notes",
              "collection", "list of", "resources", "面试", "教程", "合集")


def search_recent(now):
    since = (now.date() - datetime.timedelta(days=7)).isoformat()
    q = quote(f"created:>{since}")
    url = (f"https://api.github.com/search/repositories?q={q}"
           "&sort=stars&order=desc&per_page=20")
    req = Request(url, headers={**C.UA,
                                "Accept": "application/vnd.github+json"})
    try:
        with urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except HTTPError as ex:
        if ex.code in (403, 429):
            print(f"GitHub API 限流 HTTP {ex.code}，本轮退出不硬重试")
            return None
        raise


def to_entry(d):
    e = C.blank()
    owner = (d.get("owner") or {}).get("login", "")
    lic = (d.get("license") or {}).get("spdx_id") or ""
    e.update(platform="github", source="GitHub", type="开源推荐",
             price="开源免费", name=d.get("name", ""), developer=owner,
             icon=f"https://github.com/{owner}.png" if owner else "",
             category=d.get("language") or "开源项目",
             rating=f"★ {d.get('stargazers_count', 0):,}",
             deal=f"{lic} 开源" if lic and lic != "NOASSERTION" else "开源项目",
             description=C.trunc(d.get("description") or ""),
             claimUrl=d.get("html_url", ""))
    return e


def main():
    dry = "--dry-run" in sys.argv
    target_date = None
    if "--date" in sys.argv:
        i = sys.argv.index("--date"); target_date = sys.argv[i + 1]
    now = datetime.datetime.now(TZ)
    day_date = target_date or now.strftime("%Y-%m-%d")

    data_path = HERE / "data.json"
    data = json.loads(data_path.read_text(encoding="utf-8"))
    seen = set()
    for day in data.get("days", []):
        for a in day.get("apps", []):
            m = re.match(r"https?://github\.com/([^/]+/[^/#?]+)",
                         a.get("claimUrl") or "")
            if m:
                seen.add(m.group(1).removesuffix(".git").lower())

    res = search_recent(now)
    if res is None:
        return
    items = res.get("items", [])
    print(f"Search API 返回 {len(items)} 个近7天新建仓库")
    fresh = []
    for d in items:
        full = (d.get("full_name") or "").lower()
        desc = (d.get("description") or "").strip()
        text = f"{d.get('name','')} {desc}".lower()
        if d.get("fork"):
            print(f"跳过 [fork] {full}"); continue
        if not desc:
            print(f"跳过 [无描述] {full}"); continue
        hit = next((w for w in SKIP_WORDS if w in text), None)
        if hit:
            print(f"跳过 [列表/教程类:{hit}] {full}"); continue
        if full in seen:
            print(f"跳过 [已收录] {full}"); continue
        seen.add(full)
        fresh.append(to_entry(d))
        print(f"新增 [github/开源推荐] {d.get('full_name')} "
              f"★{d.get('stargazers_count',0):,} {d.get('language') or ''}")
        if len(fresh) >= LIMIT:
            break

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
