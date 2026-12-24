#!/usr/bin/env python3
"""TestFlight 内测链接定时采集：搜索引擎检索 site:testflight.apple.com/join。

优先 Google，抓不到（被限流/拦截/无结果）自动降级 Bing、DuckDuckGo，
多个查询词轮换扩大覆盖。每个 join 链接逐个打开核实：打不开、已结束/过期、
无应用名的跳过；满员/暂不接受也收录，状态写 betaStatus 供页面打标签
（已满员/暂不接受）。与 data.json 近7天按 join code 去重；单次最多新增
10 条；无新增不改文件。中文应用（应用名或 join 页简介含中文）直接收；
纯英文应用须热门才收：正式版 App Store 评分数量 >=1000 或 GitHub 同名
仓库 star >=1000（名称相似度校验防同名误判），证据写进 deal。
条目 price 统一写「内测」，名额状态以 betaStatus 标签展示。

用法: python3 testflight_collect.py [--dry-run]
"""
import base64
import datetime
import html
import json
import re
import sys
import random
import time
from pathlib import Path
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))
import collect as C
import common

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}
MAX_NEW = 10
MAX_POPULAR_CHECKS = 12  # 单轮热门核实上限, 防 App Store/GitHub 查询连发限流
QUERIES = [
    "site:testflight.apple.com/join",
    '"testflight.apple.com/join"',
    'site:testflight.apple.com "Join the" beta',
    '"testflight.apple.com/join" iOS beta',
    '"testflight.apple.com/join" 内测',
    'site:testflight.apple.com/join 中文',
    '"testflight.apple.com/join" 中文 内测',
    'site:testflight.apple.com/join 应用 内测',
]
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
CODE_RE = re.compile(r"testflight\.apple\.com/join/([A-Za-z0-9]{6,})")


def get(url, timeout=20):
    req = Request(url, headers=UA)
    with urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def extract_codes(body):
    codes = set(CODE_RE.findall(unquote(html.unescape(body))))
    # Bing 结果链接是 ck 跳转，真实地址在 u=a1<base64> 里
    for u in re.findall(r"u=a1([A-Za-z0-9_\-+/=]+)", body):
        try:
            d = base64.urlsafe_b64decode(u + "==").decode("utf-8", "ignore")
            codes.update(CODE_RE.findall(d))
        except Exception:
            pass
    # DuckDuckGo 结果链接 uddg 参数
    for u in re.findall(r"uddg=([^&\"']+)", body):
        codes.update(CODE_RE.findall(unquote(u)))
    return codes


def search(engine, query):
    q = quote(query)
    if engine == "google":
        url = f"https://www.google.com/search?q={q}&num=20&gbv=1"
    elif engine == "bing":
        url = f"https://www.bing.com/search?q={q}&count=30&setlang=en"
    else:
        url = f"https://html.duckduckgo.com/html/?q={q}"
    return extract_codes(get(url))


def discover():
    """返回 (codes, engine_used)。Google 先试，整轮无结果再降级。"""
    for engine in ("google", "bing", "duckduckgo"):
        codes = set()
        ok = 0
        for query in QUERIES:
            try:
                found = search(engine, query)
                ok += 1
                codes.update(found)
                print(f"[{engine}] {query} -> {len(found)} 个链接", file=sys.stderr)
                if engine == "google" and ok == 1 and not found:
                    # Google 返回 JS 页面提取不到链接（或被限流），
                    # 首查无结果就降级，不再连发剩余查询（防限流）
                    print("[google] 首查无结果，降级下一引擎", file=sys.stderr)
                    break
            except Exception as ex:
                print(f"[{engine}] {query} 失败: {ex}", file=sys.stderr)
                if "429" in str(ex) or "403" in str(ex):
                    print(f"[{engine}] 被限流, 本轮停止该引擎不再连发", file=sys.stderr)
                    break
            time.sleep(random.uniform(2, 4))  # 搜索引擎节流, 避免限流
        if codes:
            return codes, engine
        print(f"[{engine}] 本轮无结果（成功请求 {ok}/{len(QUERIES)}），降级下一引擎",
              file=sys.stderr)
    return set(), "none"


def main():
    dry = "--dry-run" in sys.argv
    data = common.load_data()
    seen = set()
    ref = datetime.datetime.now(TZ).strftime("%Y-%m-%d")
    for day in data.get("days", []):
        if not common.in_dedup_window(day.get("date"), ref):
            continue
        for a in day.get("apps", []):
            m = CODE_RE.search(a.get("claimUrl") or "")
            if m:
                seen.add(m.group(1))

    codes, engine = discover()
    print(f"检索完成：引擎={engine}，共发现 {len(codes)} 个 join 链接", file=sys.stderr)

    fresh, skipped = [], []
    popular_checks = 0
    for code in sorted(codes):
        if code in seen:
            skipped.append((code, "近7天已收录"))
            continue
        url = f"https://testflight.apple.com/join/{code}"
        try:
            page = C.fetch(url)
        except Exception as ex:
            skipped.append((code, f"打不开 {ex}"))
            continue
        e = C.testflight_entry(url, page)
        if not e.get("name"):
            skipped.append((code, "页面无应用名（可能已关闭）"))
            continue
        # 名额不限: 满员/暂不接受也收 (betaStatus 标签展示), 已结束/过期跳过
        if e.get("betaStatus") in ("expired", "ended"):
            skipped.append((code, f"{e['name']} 测试已结束/过期"))
            continue
        # 中文应用直接收; 纯英文须热门 (App Store 评分量/GitHub star 达门槛) 才收
        # 简介取 og:description, 不用 collect.py 生成的通用中文模板文案判断
        intro = C.og(page, "description")
        if re.match(r"^(适用于|Available for)\b", intro):
            intro = ""  # 界面文案不是应用简介, 不能据此判中文应用
        is_chinese = bool(CJK_RE.search(e.get("name") or "") or CJK_RE.search(intro))
        evidence = None
        if not is_chinese:
            if popular_checks >= MAX_POPULAR_CHECKS:
                skipped.append((code, f"{e['name']} 非中文且本轮热门核实已达上限"))
                continue
            popular_checks += 1
            evidence = C.testflight_popularity(e["name"])
            if not evidence:
                skipped.append((code, f"{e['name']} 非中文且未达热门门槛，跳过"))
                continue
            e["deal"] = f"TestFlight 公开内测 · {evidence}"
        fresh.append(e)
        print(f"[新增] {e['name']} 状态={e.get('betaStatus')}"
              + (f" 热门证据={evidence}" if evidence else "")
              + f" <- {url}", file=sys.stderr)
        if len(fresh) >= MAX_NEW:
            print(f"达到单次上限 {MAX_NEW} 条，其余下次再采", file=sys.stderr)
            break
    for code, why in skipped:
        print(f"[跳过] {code}: {why}", file=sys.stderr)

    if dry:
        print(json.dumps(fresh, ensure_ascii=False, indent=2))
        return
    if not fresh:
        print("无新增，不改 data.json", file=sys.stderr)
        return

    now = datetime.datetime.now(TZ)
    day_date = now.strftime("%Y-%m-%d")
    day = next((d for d in data["days"] if d["date"] == day_date), None)
    if day is None:
        day = {"date": day_date, "updatedAt": "", "apps": []}
        data["days"].append(day)
    day["apps"] = fresh + day["apps"]
    day["updatedAt"] = now.strftime("%Y-%m-%d %H:%M")
    data["days"].sort(key=lambda d: d["date"], reverse=True)
    latest = data["days"][0]
    common.save_data(data)
    print(f"已写入：{day_date} 新增 {len(fresh)} 条，今日刊共 {len(day['apps'])} 条",
          file=sys.stderr)


if __name__ == "__main__":
    main()
