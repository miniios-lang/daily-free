#!/usr/bin/env python3
"""TestFlight 内测链接定时采集：vime50 存量逐页 + 聚合表 + GitHub 新链接 + 搜索引擎兜底。

存量源 vime50.com/testflight?sort=heat（共1802页、每页24条、按点击热度降序，
状态 Y可用/F满员/N不可用）：一天只采一页（热门页先采，逐页往冷门推进），进度存 data-tfstate.json 的
vime50.nextPage（workflow 的 git add data.json data-*.json 已覆盖，yml 不用改），
从第1页起逐页推进、采完循环；同一天重复运行不重复推进（lastDate 守卫），
抓取失败不推进下轮重试。跨源合并按 中文热门>中文>英文热门>其余 分级（热度=vime50点击数，
聚合表/GitHub无热度数据按中文/其余档），同档热度降序，页内先采热门达上限；
其后 pluwen/awesome-testflight-link 聚合表（每日更新状态，只取近7天
更新的行防静态表反复收录，中文名优先）；次源 GitHub Issues 近7天新建
里出现的 join 链接（开发者自荐，够新）；两源都无候选才降级搜索引擎
（Google→Bing→DuckDuckGo）。单源失效只跳过该源，不报错整轮。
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
MAX_POPULAR_CHECKS = 60  # 2026-12-27: 12 会被字母序靠前的冷门英文候选耗尽, TikTok/Notion 等排后面轮不到; 60 基本覆盖全部英文候选
MAX_CANDIDATES = 100  # 单轮最多逐个核实的候选数 (join页+热门核实均有节流, 10分钟超时内)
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



# ---- 检索源 1: pluwen 聚合表 (每日更新, 表格 Name|Link|Status|Last Updated) ----
AGG_URL = ("https://raw.githubusercontent.com/pluwen/"
           "awesome-testflight-link/main/README.md")
AGG_ROW_RE = re.compile(
    r"^\|\s*(.+?)\s*\|.*testflight\.apple\.com/join/([A-Za-z0-9]{6,})"
    r".*?\|\s*([YF])\s*\|\s*(\d{4}-\d{2}-\d{2})", re.M)


def discover_aggregate(today):
    """聚合表近7天更新、状态 Y(可加入)/F(满员) 的行, 中文名优先、新的优先。"""
    since = (today - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    rows = {}
    for name, code, _st, upd in AGG_ROW_RE.findall(get(AGG_URL)):
        if upd < since:
            continue
        zh = bool(CJK_RE.search(name))
        if code not in rows or (zh, upd) > rows[code][:2]:
            rows[code] = (zh, upd, name.strip())
    ordered = sorted(rows.items(), key=lambda kv: kv[1][:2], reverse=True)
    print(f"[聚合表] 近7天更新候选 {len(ordered)} 个"
          f"（中文名 {sum(1 for _, v in ordered if v[0])} 个）", file=sys.stderr)
    return [(code, v[0], 0) for code, v in ordered]  # 无热度数据


# ---- 检索源 2: GitHub Issues 近7天新建里的 join 链接 (开发者自荐) ----
def discover_github_issues(today):
    since = (today - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    q = quote(f'"testflight.apple.com/join" created:>={since}')
    url = (f"https://api.github.com/search/issues?q={q}"
           "&per_page=50&sort=created&order=desc")
    req = Request(url, headers={**UA, "Accept": "application/vnd.github+json"})
    with urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8", "ignore"))
    codes = []
    for it in data.get("items", []):
        text = (it.get("title") or "") + " " + (it.get("body") or "")
        for code in CODE_RE.findall(text):
            if code not in codes:
                codes.append(code)
    print(f"[GitHub Issues] 近7天新链接 {len(codes)} 个", file=sys.stderr)
    return [(c, False, 0) for c in codes]  # 名称/热度未知, 归其余档


# ---- 检索源 0: vime50 存量逐页 (一天一页, 进度持久化) ----
VIME_URL = "https://www.vime50.com/testflight?sort=heat&page={page}"
VIME_STATE = HERE / "data-tfstate.json"
VIME_ROW_RE = re.compile(
    r"<h2[^>]*>(.*?)</h2>.*?title=\"(\d+) 次点击\".*?"
    r"<p class=\"mt-1[^\"]*\">([A-Za-z0-9]+)<!-- --> · ([^<]+?)<!-- -->"
    r" · ([A-Z])<!-- --> · 更新于 ([\d\- :]+)</p>.*?"
    r"<p class=\"mt-3[^\"]*\">(.*?)</p>", re.S)
VIME_PAGES_RE = re.compile(r"(\d+)<!-- -->\s*/\s*<!-- -->(\d+)")


def discover_vime50(today, dry=False):
    """一天采一页: 返回 (有序 codes, 待写状态 dict 或 None)。
    今天已采过返回空; 抓取/解析失败抛错由调用方跳过且不推进。"""
    state = {}
    if VIME_STATE.exists():
        try:
            state = json.loads(VIME_STATE.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    v = state.get("vime50") or {}
    if v.get("lastDate") == today.isoformat() and not dry:
        print(f"[vime50] 今天已采第 {v.get('lastPage')} 页, 不重复推进",
              file=sys.stderr)
        return [], None
    page = int(v.get("nextPage") or 1)
    body = get(VIME_URL.format(page=page))
    rows = VIME_ROW_RE.findall(body)
    if not rows:
        raise RuntimeError(f"第{page}页解析到 0 条, 疑似站点改版")
    m = VIME_PAGES_RE.search(body)
    total = int(m.group(2)) if m else int(v.get("totalPages") or page)
    if page > total:  # 站点缩页, 回到第1页重采
        page = 1
        body = get(VIME_URL.format(page=page))
        rows = VIME_ROW_RE.findall(body)
    rank = {"Y": 0, "F": 1}
    def meta(r):
        name, heat, code, _pf, st, _upd, desc = r
        zh = bool(CJK_RE.search(html.unescape(name))
                  or CJK_RE.search(html.unescape(desc)))
        return code, zh, int(heat), st
    items = [meta(r) for r in rows]
    # 页内热门优先: 中文热门>中文>英文热门>其余, 同档点击降序, Y>F>N
    def tier(it):
        _c, zh, heat, _st = it
        return 0 if zh and heat else 1 if zh else 2 if heat else 3
    items.sort(key=lambda it: (tier(it), -it[2], rank.get(it[3], 2)))
    codes = [(c, zh, heat) for c, zh, heat, _st in items]
    zh_n = sum(1 for _c, zh, _h, _s in items if zh)
    print(f"[vime50] 热度排序第 {page}/{total} 页候选 {len(codes)} 个"
          f"（最高点击 {max((h for _c, _z, h in codes), default=0)}）"
          f"（中文 {zh_n} 个, 状态 "
          + "/".join(f"{st}:{sum(1 for r in rows if r[4] == st)}"
                     for st in sorted({r[4] for r in rows})) + ")",
          file=sys.stderr)
    new_state = {"vime50": {"nextPage": page % total + 1, "lastPage": page,
                            "lastDate": today.isoformat(),
                            "totalPages": total}}
    return codes, (None if dry else new_state)



def discover(today=None, dry=False):
    """返回 (有序候选 codes, 来源说明, vime50待写状态)。
    vime50 当天一页排最前, 聚合表+GitHub 其后合并去重,
    都无候选才降级搜索引擎; 单源失败只跳过。"""
    today = today or datetime.datetime.now(TZ).date()
    items, sources, vime_state = [], [], None
    try:
        found, vime_state = discover_vime50(today, dry)
        if found:
            sources.append("vime50")
            items.extend(found)
    except Exception as ex:
        print(f"[vime50] 检索失败, 跳过该源且不推进页码: {ex}", file=sys.stderr)
    time.sleep(random.uniform(1, 2))
    for label, fn in (("聚合表", discover_aggregate),
                      ("GitHub Issues", discover_github_issues)):
        try:
            found = fn(today)
        except Exception as ex:
            print(f"[{label}] 检索失败, 跳过该源: {ex}", file=sys.stderr)
            continue
        if found:
            sources.append(label)
            items.extend(found)
        time.sleep(random.uniform(1, 2))
    if items:
        # 跨源分级: 中文热门>中文>英文热门>其余, 同档热度降序(稳定排序保源内序)
        seen_c, uniq = set(), []
        for code, zh, heat in items:
            if code not in seen_c:
                seen_c.add(code)
                uniq.append((code, zh, heat))
        def tier(it):
            _c, zh, heat = it
            return 0 if zh and heat else 1 if zh else 2 if heat else 3
        uniq.sort(key=lambda it: (tier(it), -it[2]))
        return [c for c, _z, _h in uniq], "+".join(sources), vime_state
    codes, engine = discover_search_engines()
    return codes, engine, vime_state


def discover_search_engines():
    """搜索引擎兜底: Google 先试，整轮无结果再降级 Bing、DuckDuckGo。"""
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
            return sorted(codes), engine
        print(f"[{engine}] 本轮无结果（成功请求 {ok}/{len(QUERIES)}），降级下一引擎",
              file=sys.stderr)
    return [], "none"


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

    codes, engine, vime_state = discover(dry=dry)
    print(f"检索完成：引擎={engine}，共发现 {len(codes)} 个 join 链接", file=sys.stderr)

    # 同名去重: 聚合表同一应用可能有多个 join code, 近7天同名只收一条
    seen_names = set()
    for day in data.get("days", []):
        if not common.in_dedup_window(day.get("date"), ref):
            continue
        for a in day.get("apps", []):
            if a.get("platform") == "testflight" and a.get("name"):
                seen_names.add(C._compact(C._core_name(a["name"])))
    # 两阶段核实 (2026-12-27 修复 0 入库): 先把候选 join 页全核实一遍,
    # 中文直接收; 英文逐个做热门核实。聚合表字母序把 TikTok/Notion/
    # Reddit 排在冷门候选之后, 旧上限 12 先被冷门耗尽, 整轮 0 入库;
    # 上限提到 60 覆盖全部英文候选, 收满 10 条即停。
    fresh, skipped, eligible = [], [], []
    checked = 0
    for code in codes:
        if checked >= MAX_CANDIDATES:
            print(f"候选核实达上限 {MAX_CANDIDATES}，其余下轮再采",
                  file=sys.stderr)
            break
        if code in seen:
            skipped.append((code, "近7天已收录"))
            continue
        url = f"https://testflight.apple.com/join/{code}"
        checked += 1
        try:  # C.fetch 自带 1-3s 节流, 不再叠加 sleep
            page = C.fetch(url)
        except Exception as ex:
            skipped.append((code, f"打不开 {ex}"))
            continue
        e = C.testflight_entry(url, page)
        if not e.get("name"):
            skipped.append((code, "页面无应用名（可能已关闭）"))
            continue
        # 名额不限: 满员/暂不接受也收 (betaStatus 标签展示), 已结束/过期跳过
        if C._compact(C._core_name(e["name"])) in seen_names:
            skipped.append((code, f"{e['name']} 近7天已有同名内测，跳过"))
            continue
        if e.get("betaStatus") in ("expired", "ended"):
            skipped.append((code, f"{e['name']} 测试已结束/过期"))
            continue
        seen_names.add(C._compact(C._core_name(e["name"])))
        intro = C.og(page, "description")
        if re.match(r"^(适用于|Available for)\b", intro):
            intro = ""  # 界面文案不是应用简介, 不能据此判中文应用
        is_chinese = bool(CJK_RE.search(e.get("name") or "") or CJK_RE.search(intro))
        eligible.append((code, url, e, is_chinese))
    # 中文优先直接收
    for code, url, e, is_chinese in eligible:
        if not is_chinese or len(fresh) >= MAX_NEW:
            continue
        fresh.append(e)
        print(f"[新增] {e['name']} 状态={e.get('betaStatus')} <- {url}",
              file=sys.stderr)
    # 英文须热门: 按候选原序核实 (短名优先会放大 Plate/Split 通用词误判), 达上限/收满即停
    english = [x for x in eligible if not x[3]]
    popular_checks = 0
    for code, url, e, _zh in english:
        if len(fresh) >= MAX_NEW:
            skipped.append((code, f"{e['name']} 本轮已收满 {MAX_NEW} 条"))
            continue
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
              f" 热门证据={evidence} <- {url}", file=sys.stderr)
    for code, why in skipped:
        print(f"[跳过] {code}: {why}", file=sys.stderr)

    if dry:
        print(json.dumps(fresh, ensure_ascii=False, indent=2))
        return
    if vime_state:  # 页码推进与有无新增无关, 先落盘保证一天一页
        VIME_STATE.write_text(json.dumps(vime_state, ensure_ascii=False),
                              encoding="utf-8")
        print(f"[vime50] 进度已存: 下次采第 "
              f"{vime_state['vime50']['nextPage']} 页", file=sys.stderr)
    if not fresh:
        print("无新增，不改 data.json（vime50 页码已推进）", file=sys.stderr)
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
