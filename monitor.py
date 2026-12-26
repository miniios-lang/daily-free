#!/usr/bin/env python3
"""每日限免状态监控：由 GitHub Actions 定时运行（无 VPS 也能跑）。

检查 data.json 里所有条目的实时状态，变了就改卡片：
- TestFlight 打开 join 页判名额状态（满员/不接受/过期/结束写 betaStatus，价格位仍统一「内测」，不写可加入）
- Steam 现价（非免费如实标价）、折扣截止日
- Epic 当前免费游戏截止日，并把新免费游戏自动加进当天那一批
- App Store 内购是否仍 $0.00、本体是否仍免费
- Google Play 页面写明的促销截止日
只用标准库。状态没变就不写文件，Actions 也就不会产生空提交。
"""
import datetime
import html
import json
import re
import sys
import random
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import common

TZ = ZoneInfo("Asia/Shanghai")  # Actions 机器是 UTC，日期/更新时间按北京时间

HERE = Path(__file__).parent
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"}
CHANGES = []


_last_fetch = [0.0]


def fetch(url, timeout=25, headers=None, min_gap=(0.4, 1.0)):
    # 防限流：相邻请求随机间隔，不连发
    wait = random.uniform(*min_gap) - (time.time() - _last_fetch[0])
    if _last_fetch[0] and wait > 0:
        time.sleep(wait)
    _last_fetch[0] = time.time()
    with urlopen(Request(url, headers=headers or UA), timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def fetch_json(url):
    return json.loads(fetch(url))


def set_field(app, key, value, why):
    if value and app.get(key) != value:
        CHANGES.append(f"{app.get('name')}: {key} {app.get(key)!r} -> {value!r}（{why}）")
        app[key] = value
        return True
    return False


# ---------- 各平台状态检查 ----------

# TestFlight 名额状态：直接抓 join 页 HTML，
# 用页面文案正则判断，无需登录、无需 app id / beta group id，只要 join code。
# 价格位仍统一「内测」，不写「可加入」；状态写 betaStatus 供页面打标签。
_TF_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_TF_PATTERNS = [
    ("not-accepting", re.compile(r"This beta isn'?t accepting any new testers right now"
                                 r"|版本目前不接受任何新测试员|此测试目前不接受新测试员"
                                 r"|Beta\s*版目前不接受", re.I)),
    ("full", re.compile(r"This beta is full|(?:此|该)?(?:Beta\s*)?(?:版本的?)?测试(?:员|人员)?已满", re.I)),
    ("expired", re.compile(r"this beta has expired|beta\s*已过期|测试已过期", re.I)),
    ("ended", re.compile(r"this beta has ended|beta\s*已结束|测试已结束", re.I)),
]


def testflight_status(url):
    """抓 join 页判状态：active/full/not-accepting/expired/ended/unknown。"""
    try:
        page = fetch(url.split("?")[0], headers=_TF_HEADERS, min_gap=(1.0, 2.5))
    except HTTPError as ex:
        if ex.code == 404:
            return "ended"  # join 页已不存在，测试已结束/被移除
        return "unknown"  # 429/403 等限流不硬重试，本轮跳过
    for status, pat in _TF_PATTERNS:
        if pat.search(page):
            return status
    return "active" if "TestFlight" in page else "unknown"


def check_testflight(app):
    set_field(app, "price", "内测", "TestFlight 价格位统一内测")
    status = testflight_status(app["claimUrl"])
    if status != "unknown":
        set_field(app, "betaStatus", status, "TestFlight join 页名额状态")


def check_steam(app):
    m = re.search(r"/app/(\d+)", app["claimUrl"])
    if not m:
        return
    d = fetch_json(f"https://store.steampowered.com/api/appdetails?appids={m.group(1)}&cc=us&l=schinese")
    po = ((d.get(m.group(1)) or {}).get("data") or {}).get("price_overview") or {}
    if not po:
        return
    if po.get("initial_formatted"):
        set_field(app, "originalPrice", po["initial_formatted"], "Steam 原价")
    if po.get("discount_expiration"):
        until = datetime.datetime.fromtimestamp(po["discount_expiration"]).date().isoformat()
        set_field(app, "freeUntil", until, "Steam 折扣截止")
    if po.get("final"):
        price = po.get("final_formatted") or app.get("price")
        if set_field(app, "price", price, "Steam 现价非免费"):
            app["deal"] = f"Steam 现价 {price}（-{po.get('discount_percent', 0)}%），当前非免费，以商店页为准"
    elif app.get("price") != "免费":
        if set_field(app, "price", "免费", "Steam 已恢复免费"):
            app["deal"] = "Steam 限时免费领取入库"


def epic_current_free():
    """Epic 官方免费活动接口，返回 {slug: 条目信息}。"""
    d = fetch_json("https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
                   "?locale=zh-CN&country=US&allowCountries=US")
    out = {}
    for e in d["data"]["Catalog"]["searchStore"]["elements"]:
        slug = e.get("productSlug")
        if not isinstance(slug, str) or not slug:
            continue  # 神秘游戏占位等无 slug 的跳过
        ends = [o.get("endDate") for p in ((e.get("promotions") or {}).get("promotionalOffers") or [])
                for o in p.get("promotionalOffers", []) if o.get("endDate")]
        if not ends:
            continue
        end = datetime.datetime.fromisoformat(min(ends).replace("Z", "+00:00"))
        last_day = (end + datetime.timedelta(hours=8) - datetime.timedelta(minutes=1)).date()
        imgs = e.get("keyImages") or []
        icon = next((i["url"] for i in imgs if i.get("type") == "OfferImageTall"),
                    imgs[0]["url"] if imgs else "")
        out[slug] = {"title": e.get("title", ""), "icon": icon, "freeUntil": last_day.isoformat()}
    return out



IAP_TITLE_RE = re.compile(r"(in[\s-]?app\s*purchase|app\s*[内內]购买|app\s*[內内]購買|應用程式內購買|應用內購買)", re.I)
def _json_str(raw):
    try: return json.loads('"' + raw + '"')
    except Exception: return raw
def parse_iap_json(page):
    """内嵌 JSON 抠内购清单，页面带 ?l=zh-Hans-CN 取中文内购名。"""
    if "leadingText" not in page: return []
    block_re = re.compile(r'"title"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"summary"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"items"\s*:\s*\[([\s\S]{0,8000}?)\]')
    pair_re = re.compile(r'"leadingText"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"trailingText"\s*:\s*"((?:[^"\\]|\\.)*)"')
    for m in block_re.finditer(page):
        if not IAP_TITLE_RE.search(_json_str(m.group(1))): continue
        items=[(_json_str(q.group(1)).strip(),_json_str(q.group(2)).strip()) for q in pair_re.finditer(m.group(3))]
        items=[x for x in items if x[0] or x[1]]
        if items: return items
    return []

def is_zero_price(price):
    """内购价格字符串是否零元（¥0.00/US$0.00/CN¥0/免费 等写法都认）。"""
    price = (price or "").strip()
    if price in ("免费", "免費", "Free", "free", "無料", "무료"):
        return True
    m = re.search(r"([\d.]+)\s*$", price)
    try:
        return bool(m) and float(m.group(1)) == 0
    except ValueError:
        return False

REGION_CODE = {"国区":"cn","港区":"hk","台区":"tw","澳区":"mo","日区":"jp","韩区":"kr",
               "新区":"sg","美区":"us","英区":"gb","加区":"ca","澳洲区":"au","德区":"de","法区":"fr"}
REGION_LANG = {"cn":"zh-Hans-CN","hk":"zh-Hant-HK","tw":"zh-Hant-TW","mo":"zh-Hant-MO",
               "jp":"ja","kr":"ko","sg":"zh-Hans-CN","us":"zh-Hans-CN","gb":"en-GB",
               "ca":"en-CA","au":"en-AU","de":"de","fr":"fr"}
FREE_WORDS = ("Free", "免费", "免費", "無料", "무료")

def link_country(app):
    m = re.search(r"apps\.apple\.com/([a-z]{2})/", app.get("claimUrl") or "")
    return m.group(1) if m and m.group(1) in REGION_LANG else ""

def check_appstore(app, recent=True):
    m = re.search(r"id(\d{6,})", app["claimUrl"])
    if not m or app.get("type") == "兑换链接":
        return
    app_id = m.group(1)
    if app.get("type") == "本体限免":
        # 按链接地区查本体价（港区独占限免不能拿美区价误判恢复），无地区段查美区
        country = link_country(app) or "us"
        res = fetch_json(f"https://itunes.apple.com/lookup?id={app_id}&country={country}")
        info = (res.get("results") or [{}])[0]
        price = info.get("formattedPrice", "")
        if price and price not in FREE_WORDS:
            if set_field(app, "price", price, "App Store 本体已恢复付费"):
                app["deal"] = f"本体已恢复 {price}，当前非免费"
        elif price in FREE_WORDS and app.get("price") != "免费":
            set_field(app, "price", "免费", "App Store 本体免费中")
    elif app.get("type") == "内购限免":
        # 与采集选区一致: 国区有抓国区页，否则链接地区，否则美区
        regions = app.get("regions") or []
        lc = link_country(app)
        region = "cn" if "国区" in regions else (lc if lc and REGION_CODE.get(
            next((n for n, c in REGION_CODE.items() if c == lc), "")) and
            next((n for n, c in REGION_CODE.items() if c == lc), "") in regions else "us")
        page = fetch(f"https://apps.apple.com/{region}/app/id{app_id}?l={REGION_LANG[region]}", min_gap=(3.0, 6.0))  # 内购页请求间隔拉长防限流
        items = parse_iap_json(page)
        if not items:
            i = next((page.find(h) for h in ("In-App Purchases", "App 内购买项目", "App 内购买", "应用内购买", "App 內購買", "應用程式內購買", "App内課金", "앱 내 구입") if page.find(h) >= 0), -1)
            if i < 0:
                return
            seg = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page[i:i + 6000])))
            seg = seg.split("Learn More")[0].replace("In-App Purchases Yes", "").strip()
            items = [(n.strip(), p) for n, p in re.findall(r"(.+?)\s+((?:US\$|HK\$|NT\$|[\$¥₩])[\d,]+(?:\.\d+)?)(?=\s|$)", seg) if n.strip()]
        if not items:
            return
        # 内购监控：只查今日+昨日（recent），请求间隔 3–6 秒。
        # 收录时记录为 $0 的内购项若全部恢复 >0 且页面再无 $0 项，判定活动结束标已恢复；
        # 收录时商店页就无 $0 项的（应用内领取型）无法从商店页判断，不自动改价防误判。
        if any(is_zero_price(p) for _, p in items):
            if app.get("price") != "免费":
                set_field(app, "price", "免费", "App Store 内购免费中")
        elif recent and app.get("price") == "免费":
            # 收录基线在 iapName 逐项「名称 价格」里（单项/多项同格式）；
            # 旧存量单项可能只有名字、价格在 iapPrice，一并认。
            recorded_zero = [seg.rsplit(" ", 1)[0].strip() for seg in (app.get("iapName") or "").split(" / ")
                             if seg.strip() and is_zero_price(seg.strip().rsplit(" ", 1)[-1])]
            if not recorded_zero and app.get("iapCount") == 1 and is_zero_price(app.get("iapPrice")):
                recorded_zero = [(app.get("iapName") or "").strip()]
            now = {n: p for n, p in items}
            restored = [now[n] for n in recorded_zero if n in now]
            if recorded_zero and len(restored) == len(recorded_zero):
                price = restored[0]
                if set_field(app, "price", price, "App Store 内购已恢复付费"):
                    app["deal"] = f"内购已恢复 {price}，当前非免费"


def check_play(app):
    page = fetch(app["claimUrl"])
    m = re.search(r"(?:sale|offer) ends in\s+(\d+)\s+days?", page, re.I)
    if m:
        until = (datetime.datetime.now(TZ).date() + datetime.timedelta(days=int(m.group(1)))).isoformat()
        set_field(app, "freeUntil", until, "Google Play 促销截止")
    # 现价监控：schema.org offers price，恢复付费写回价格位
    pm = re.search(r'itemprop="price"\s+content="\$?([\d.]+)"', page) or \
        re.search(r'"offers":\[\{"@type":"Offer","price":"([\d.]+)"', page)
    if pm:
        try:
            val = float(pm.group(1))
        except ValueError:
            val = None
        if val is not None and val > 0:
            price = f"${val:.2f}"
            if set_field(app, "price", price, "Google Play 本体已恢复付费"):
                app["deal"] = f"本体已恢复 {price}，当前非免费"
        elif val == 0 and app.get("price") != "免费":
            set_field(app, "price", "免费", "Google Play 本体免费中")


def check_app(app, epic_free, recent=True):
    url = app.get("claimUrl") or ""
    try:
        if "testflight.apple.com" in url:
            check_testflight(app)
        elif "store.steampowered.com" in url:
            check_steam(app)
        elif "apps.apple.com" in url:
            check_appstore(app, recent=recent)
        elif "play.google.com" in url:
            check_play(app)
        elif "store.epicgames.com" in url:
            slug = url.rstrip("/").split("/")[-1]
            hit = next((v for k, v in epic_free.items() if k.startswith(slug)), None)
            if hit:
                set_field(app, "freeUntil", hit["freeUntil"], "Epic 免费活动截止")
    except Exception as ex:
        print(f"检查失败 {app.get('name')}: {ex}", file=sys.stderr)


def add_new_epic(data, epic_free):
    """把 Epic 当前免费游戏里页面上还没有的，加进当天那一批。"""
    today = datetime.datetime.now(TZ).date().isoformat()
    fresh = []
    for slug, info in epic_free.items():
        url = f"https://store.epicgames.com/p/{slug}"
        if common.find_recent_dup(data, url, today):
            continue
        fresh.append({
            "platform": "game", "source": "Epic", "name": info["title"], "icon": info["icon"],
            "category": "游戏", "developer": "", "type": "本体限免",
            "deal": "Epic 限时免费领取入库", "iapName": "", "iapPrice": "",
            "originalPrice": "", "price": "免费", "freeUntil": info["freeUntil"],
            "rating": "", "iapCount": 0, "languages": 0, "size": "",
            "description": "Epic 当前免费游戏，点「去领取」加入游戏库，截止前领取永久保留。",
            "claimUrl": url, "redeemCode": "", "sample": False,
        })
        CHANGES.append(f"Epic 新免费游戏上页: {info['title']}（截止 {info['freeUntil']}）")
    if not fresh:
        return
    day = next((d for d in data["days"] if d["date"] == today), None)
    if day is None:
        day = {"date": today, "updatedAt": "", "apps": []}
        data["days"].append(day)
    day["apps"] = fresh + day["apps"]


def _lookup_batch(app_ids, country):
    """批量 Lookup：50 个 id 一次请求，返回 {id: price}。"""
    out = {}
    for i in range(0, len(app_ids), 50):
        chunk = app_ids[i:i + 50]
        try:
            res = fetch_json("https://itunes.apple.com/lookup?id="
                             + ",".join(chunk) + f"&country={country}")
            for r in res.get("results", []):
                out[str(r.get("trackId"))] = r.get("price")
        except Exception:
            pass
    return out


def snapshot_prices(data):
    """每天给出现过的 App Store 应用存一次美区/国区本体价，攒价格历史。
    批量 Lookup：全部应用美区+国区共 2~4 次请求（旧版每应用 2 次）。"""
    today = datetime.datetime.now(TZ).date().isoformat()
    hist = data.setdefault("priceHistory", {})
    seen = {}
    for day in data["days"]:
        for app in day["apps"]:
            m = re.search(r"apps\.apple\.com/.*id(\d{6,})", app.get("claimUrl") or "")
            if m:
                seen[m.group(1)] = app.get("name", "")
    todo = []
    for app_id, name in seen.items():
        entry = hist.setdefault(app_id, {"name": name, "points": []})
        entry["name"] = name or entry.get("name", "")
        if entry["points"] and entry["points"][-1][0] == today:
            continue  # 今天已存过，每天一次足够
        todo.append(app_id)
    if not todo:
        return
    us = _lookup_batch(todo, "us")
    cn = _lookup_batch(todo, "cn")
    added = 0
    for app_id in todo:
        prices = [us.get(app_id), cn.get(app_id)]
        if prices == [None, None]:
            continue
        entry = hist[app_id]
        entry["points"].append([today, prices[0], prices[1]])
        entry["points"] = entry["points"][-120:]
        added += 1
    # 价格快照是内部数据, 不算可见变化: 不单独触发提交, 随可见变化或
    # 每天 08 时那轮一起落盘, 减少无意义构建
    return added

# ---------- 兑换剩余量刷新（promies / AppHunt / Premium Drops） ----------
def set_remaining(app, remain, total, why):
    """更新 remaining/total 并同步 deal 文案里的数字。归零也写（已领完）。"""
    changed = False
    if app.get("remaining") != remain:
        CHANGES.append(f"{app.get('name')}: remaining {app.get('remaining')!r} -> {remain!r}（{why}）")
        app["remaining"] = remain
        changed = True
    if total is not None and app.get("total") != total:
        app["total"] = total
        changed = True
    deal = app.get("deal") or ""
    if total is not None:
        new_deal = re.sub(r"剩余\s*[\d,]+\s*/\s*[\d,]+",
                          f"剩余 {remain}/{total}", deal)
    else:
        new_deal = re.sub(r"剩余\s*[\d,]+\s*个", f"剩余 {remain} 个", deal)
    if new_deal != deal:
        app["deal"] = new_deal
        changed = True
    return changed


def refresh_remaining(data):
    """三源各抓一次列表页，刷新近 7 天兑换条目剩余量；抓不到跳过不误判。"""
    apps = [a for day in data.get("days", []) for a in day.get("apps", [])]
    # promies: 列表页 uuid -> (remain,total)
    prom = [a for a in apps if "promies.net/promotion/" in (a.get("claimUrl") or "")]
    if prom:
        try:
            page = fetch("https://www.promies.net/promotions", min_gap=(1.0, 2.0))
            pool = {}
            for seg in re.split(r'class="card-container', page)[1:]:
                um = re.search(r'href="/promotion/([0-9a-fA-F-]{36})"', seg)
                rm = re.search(r"<span>\s*([\d,]+)\s*</span>\s*<span>/</span>"
                               r"\s*<span>\s*([\d,]+)\s*</span>", seg)
                if um and rm:
                    pool[um.group(1)] = (int(rm.group(1).replace(",", "")),
                                         int(rm.group(2).replace(",", "")))
            for a in prom:
                m = re.search(r"promies\.net/promotion/([0-9a-fA-F-]{36})",
                              a.get("claimUrl") or "")
                if m and m.group(1) in pool:
                    r, t = pool[m.group(1)]
                    set_remaining(a, r, t, "promies 剩余量")
        except Exception as ex:
            print(f"promies 剩余量刷新失败: {ex}", file=sys.stderr)
    # AppHunt: 首页 tile slug -> (remain,total)；不在首页的查详情 codesLeft
    hunt = [a for a in apps if "apphunt.app/app/" in (a.get("claimUrl") or "")]
    if hunt:
        pool = {}
        try:
            page = fetch("https://apphunt.app/", min_gap=(1.0, 2.0))
            for slug, seg in re.findall(
                    r'<a class="tile" href="/app/([^"]+)">(.*?)</a>', page, re.S):
                m = re.search(r'class="codes-left"><strong>([\d,]+)</strong> of '
                              r'([\d,]+) codes left', seg)
                if m:
                    pool[slug] = (int(m.group(1).replace(",", "")),
                                  int(m.group(2).replace(",", "")))
        except Exception as ex:
            print(f"AppHunt 剩余量刷新失败: {ex}", file=sys.stderr)
        for a in hunt:
            m = re.search(r"apphunt\.app/app/([^/?#]+)", a.get("claimUrl") or "")
            if not m:
                continue
            slug = m.group(1)
            if slug in pool:
                r, t = pool[slug]
                set_remaining(a, r, t, "AppHunt 剩余量")
            else:
                try:
                    det = fetch(f"https://apphunt.app/app/{slug}",
                                min_gap=(1.0, 2.0))
                    lm = re.search(r'\\"codesLeft\\":(\d+)', det) or \
                        re.search(r'"codesLeft":(\d+)', det)
                    if lm:
                        set_remaining(a, int(lm.group(1)), a.get("total"),
                                      "AppHunt 详情剩余量")
                except Exception as ex:
                    print(f"AppHunt 详情剩余量失败 {slug}: {ex}", file=sys.stderr)
    # Premium Drops: 列表页 slug -> left（All gone=0）
    prem = [a for a in apps if a.get("dropSlug")]
    if prem:
        try:
            page = fetch("https://premiumappdrops.com/drops", min_gap=(1.0, 2.0),
                         headers={**UA, "Accept-Language": "en-US,en;q=0.9"})
            starts = list(re.finditer(
                r'data-testid="drop-card-([^"]+)"', page))
            pool = {}
            for idx, sm in enumerate(starts):
                end = starts[idx + 1].start() if idx + 1 < len(starts) \
                    else sm.start() + 9000
                seg = page[sm.start():end]
                lm = re.search(r"(\d+) codes left", seg) or \
                    re.search(r"剩余\s*(\d+)\s*个兑换码", seg)
                pool[sm.group(1)] = int(lm.group(1)) if lm else 0
            for a in prem:
                if a["dropSlug"] in pool:
                    set_remaining(a, pool[a["dropSlug"]], None,
                                  "Premium Drops 剩余量")
        except Exception as ex:
            print(f"Premium Drops 剩余量刷新失败: {ex}", file=sys.stderr)


def main():
    data = common.load_data()
    if not data.get("days"):
        data["days"] = [{"date": data["date"], "updatedAt": data.get("updatedAt", ""),
                         "apps": data.get("apps", [])}]
    before = {d["date"]: json.dumps(d["apps"], ensure_ascii=False, sort_keys=True)
              for d in data["days"]}
    try:
        epic_free = epic_current_free()
    except Exception as ex:
        print(f"Epic 接口失败: {ex}", file=sys.stderr)
        epic_free = {}
    # 瘦身：今日+昨日未结束条目每小时查；往期只在每天 08 时那轮查一次。
    now_dt = datetime.datetime.now(TZ)
    recent_from = (now_dt.date() - datetime.timedelta(days=1)).isoformat()
    today_s = now_dt.date().isoformat()
    checked = 0
    for day in data["days"]:
        if day["date"] < recent_from and now_dt.hour != 8:
            continue
        for app in day["apps"]:
            if (day["date"] >= recent_from and app.get("freeUntil")
                    and app["freeUntil"] < today_s
                    and app.get("platform") != "testflight"):
                continue  # 已结束的不再每小时开页
            checked += 1
            check_app(app, epic_free, recent=day["date"] >= recent_from)
    print(f"本轮检查 {checked} 条（往期{'含' if now_dt.hour == 8 else '跳过'}）")
    refresh_remaining(data)
    add_new_epic(data, epic_free)
    snap_added = snapshot_prices(data) or 0
    if not CHANGES and not (snap_added and now_dt.hour == 8):
        print(f"无可见状态变化（价格快照 {snap_added} 个待落盘），不写文件")
        return
    if snap_added:
        print(f"价格快照新增 {snap_added} 个应用，随本轮一起落盘")
    now = datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    for day in data["days"]:  # 只更新真正变了的那几天的更新时间
        if before.get(day["date"]) != json.dumps(day["apps"], ensure_ascii=False, sort_keys=True):
            day["updatedAt"] = now
    data["days"].sort(key=lambda d: d["date"], reverse=True)
    latest = data["days"][0]
    common.save_data(data)
    print(f"已更新 {len(CHANGES)} 处:")
    for c in CHANGES:
        print(" -", c)


if __name__ == "__main__":
    main()
