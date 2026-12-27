#!/usr/bin/env python3
"""每日限免链接采集器：输入链接列表，自动抓取信息生成 data.json 条目。

用法:
  python3 collect.py links.txt            # 解析并合并进 data.json 当天那一批（近7天已收录的跳过，往期保留）
  python3 collect.py links.txt --date 2026-12-19  # 补录到指定日期那一批
  python3 collect.py links.txt --dry-run  # 只打印生成的条目，不写文件
  cat links.txt | python3 collect.py -    # 从标准输入读

links.txt 格式（和群主平时发的格式一致，标注可省略）:
  iOS限免：
  [内购限免]https://apps.apple.com/app/id6837690006
  [本体限免]https://apps.apple.com/app/id6789328331
  [兑换链接]https://apps.apple.com/redeem?id=6797255038&code=ASDLAJNL
  [macOS兑换码链接]https://litebar.litechao.com/#pro-claim
  Android限免：
  https://play.google.com/store/apps/details?id=com.example.app
  游戏限免：
  [Epic]https://store.epicgames.com/p/xxx
  [Steam]https://store.steampowered.com/app/204450
  TestFlight内测：
  https://testflight.apple.com/join/xxxx
  GitHub开源推荐：
  https://github.com/owner/repo
  网页推荐：
  https://example.com

没写板块标题时按域名自动判断；App Store 链接没写类型时默认「内购限免」，
macOS 应用（仅 Mac）自动归 macOS 板块。抓不到的字段留空，人工补。
"""
import json, re, sys, html, datetime, random, time, difflib
from urllib.error import HTTPError
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlparse, parse_qs, quote
from zoneinfo import ZoneInfo

import common

TZ = ZoneInfo("Asia/Shanghai")

HERE = Path(__file__).parent
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.4 Safari/605.1.15",
      "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}

# ---- 防限流: 全局请求节流 + 退避重试 ----
_last_req = [0.0]
def _pace():
    """相邻请求随机间隔 1-3 秒, 避免短时间连发被识别为爬虫。"""
    wait = _last_req[0] + random.uniform(1.0, 3.0) - time.time()
    if wait > 0:
        print(f"[节流] 等待 {wait:.1f}s", file=sys.stderr)
        time.sleep(wait)
    _last_req[0] = time.time()

BOARD_HEADERS = {
    "ios限免": "ios", "ios": "ios", "macos": "ios", "android限免": "android",
    "android": "android", "游戏限免": "game", "游戏": "game",
    "testflight内测": "testflight", "testflight": "testflight",
    "github开源推荐": "github", "github": "github", "网页推荐": "web", "网页": "web",
}
LABEL_MAP = {  # 标注 -> (板块或None, 类型或None, 来源或None)
    "内购限免": (None, "内购限免", None), "本体限免": (None, "本体限免", None),
    "兑换链接": ("ios", "兑换链接", "兑换链接"), "兑换码": (None, "兑换码", "网页兑换码"),
    "macos内购": ("ios", "内购限免", "App Store"), "macos本体": ("ios", "本体限免", "App Store"),
    "macos兑换码链接": ("ios", "兑换码", "网页兑换码"),
    "ios内购": ("ios", "内购限免", "App Store"), "ios本体": ("ios", "本体限免", "App Store"),
    "epic": ("game", "本体限免", "Epic"), "steam": ("game", "本体限免", "Steam"),
}

def fetch(url, timeout=20, headers=None):
    """带节流与退避重试的抓取: 429/5xx 最多重试 2 次, 尊重 Retry-After(上限60s)。"""
    last = None
    for attempt in range(3):
        _pace()
        try:
            req = Request(url, headers={**UA, **(headers or {})})
            with urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "ignore")
        except HTTPError as ex:
            last = ex
            if ex.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            ra = ex.headers.get("Retry-After") if ex.headers else None
            delay = min(float(ra), 60) if (ra or "").isdigit() else (5 * (2 ** attempt) + random.uniform(0, 3))
            print(f"[退避] {url[:60]} HTTP {ex.code}, {delay:.0f}s 后重试({attempt+1}/2)", file=sys.stderr)
            time.sleep(delay)
        except Exception as ex:
            last = ex
            if attempt == 2:
                raise
            time.sleep(3 * (2 ** attempt) + random.uniform(0, 2))
    raise last

# iTunes Lookup 缓存与批量查询: 多个 id 一次请求查完, 减少请求数
LOOKUP_CACHE = {}
def lookup_many(app_ids, country):
    """批量查询并填充缓存; 已缓存的跳过。返回 {id: info}。"""
    todo = [i for i in dict.fromkeys(app_ids) if (i, country) not in LOOKUP_CACHE]
    for i in range(0, len(todo), 50):
        chunk = todo[i:i+50]
        try:
            res = fetch_json(f"https://itunes.apple.com/lookup?id={','.join(chunk)}&country={country}")
            got = {str(r.get("trackId")): r for r in res.get("results", [])}
        except Exception:
            got = {}
        for aid in chunk:
            LOOKUP_CACHE[(aid, country)] = got.get(aid)
    return {i: LOOKUP_CACHE.get((i, country)) for i in app_ids}

def lookup_one(app_id, country):
    if (app_id, country) not in LOOKUP_CACHE:
        lookup_many([app_id], country)
    return LOOKUP_CACHE.get((app_id, country))

# 地区通用化: 国家段 -> (地区名, 商店页语言参数, 头条/评分权重)
# 新增热门地区只往这里加一行, 采集/页面/监控都认
REGIONS = {
    "cn": ("国区", "zh-Hans-CN", 0), "hk": ("港区", "zh-Hant-HK", 1),
    "tw": ("台区", "zh-Hant-TW", 2), "mo": ("澳区", "zh-Hant-MO", 3),
    "jp": ("日区", "ja", 4), "kr": ("韩区", "ko", 5),
    "sg": ("新区", "zh-Hans-CN", 6), "us": ("美区", "zh-Hans-CN", 7),
    "gb": ("英区", "en-GB", 8), "ca": ("加区", "en-CA", 9),
    "au": ("澳洲区", "en-AU", 10), "de": ("德区", "de", 11),
    "fr": ("法区", "fr", 12),
}
REGION_NAME = {c: v[0] for c, v in REGIONS.items()}
NAME_REGION = {v[0]: c for c, v in REGIONS.items()}

def region_of_url(url):
    """App Store 链接国家段 -> 国家码, 无段/不认识返回 ''。"""
    m = re.search(r"apps\.apple\.com/([a-z]{2})/", url or "")
    return m.group(1) if m and m.group(1) in REGIONS else ""

def fetch_json(url):
    return json.loads(fetch(url))

def og(page, prop):
    m = re.search(rf'<meta[^>]+property=["\']og:{prop}["\'][^>]+content=["\']([^"\']+)', page, re.I)
    if not m:
        m = re.search(rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:{prop}["\']', page, re.I)
    return html.unescape(m.group(1)).strip() if m else ""

def page_title(page):
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    return html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""

def blank():
    return dict(platform="", source="", name="", icon="", category="", developer="",
                type="", deal="", iapName="", iapPrice="", originalPrice="", price="免费", freeUntil="",
                rating="", ratingCn="", ratingUs="", ratings={}, iapCount=0, languages=0, size="", description="", descriptionCN="",
                claimUrl="", redeemCode="", sample=False,
                regions=[], devices=[], priceCN="", subtitle="", screenshots=[],
                minOS="", version="", updatedDate="", ageRating="")

def appstore_zh_url(url):
    """App Store 跳转链接带语言参数, 打开即对应语言页面（保留原地区段）。
    港台澳繁体、日韩本地语言、其余简体中文。已有 l= 参数不重复加。"""
    if "apps.apple.com" not in (url or "") or re.search(r"[?&]l=", url):
        return url
    lang = REGIONS.get(region_of_url(url), (None, "zh-Hans-CN"))[1]
    return url + ("&" if "?" in url else "?") + "l=" + lang

def fmt_size(n):
    n = int(n or 0)
    if n >= 1024**3: return f"{n/1024**3:.2f} GB"
    if n >= 1024**2: return f"{n/1024**2:.1f} MB"
    if n: return f"{n/1024:.0f} KB"
    return ""

def trunc(s, n=110):
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s if len(s) <= n else s[:n].rstrip() + "…"

def has_cjk(s):
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))


MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}

def _mkdate(y, m, d):
    try:
        dt = datetime.date(int(y), int(m), int(d))
    except ValueError:
        return ""
    today = datetime.date.today()
    if dt < today and (today - dt).days > 180:  # 只写月日且已过半年多，多半是明年
        dt = dt.replace(year=dt.year + 1)
    return dt.isoformat()

def extract_deadline(text):
    """从网页文本里抓限免截止日：只认带明确标签的写法，避免把发布日期误当截止日。
    解析出的截止日早于今天的直接丢弃（采集时已过期的截止日没有意义，多半是误抓）。"""
    result = _extract_deadline(text)
    if result and result < datetime.date.today().isoformat():
        return ""
    return result

def _extract_deadline(text):
    if not text:
        return ""
    t = html.unescape(re.sub(r"<[^>]+>", " ", text))
    t = re.sub(r"\s+", " ", t)
    # 中文：截止/有效期至/活动至/免费至 2026年12月31日 或 12月31日；12月31日前免费/截止
    # 月/日数字加 (?<!\d)/(?!\d) 防年份被吞位（如「12月2026日」误读成 26 日）
    m = re.search(r"(?:截止|有效期至|活动至|免费至|限免至|至)\s*(?:(?<!\d)(\d{4})(?!\d)\s*年\s*)?(?<!\d)(\d{1,2})(?!\d)\s*月\s*(?<!\d)(\d{1,2})(?!\d)\s*日", t)
    if m:
        return _mkdate(m.group(1) or datetime.date.today().year, m.group(2), m.group(3))
    m = re.search(r"(?:(?<!\d)(\d{4})(?!\d)\s*年\s*)?(?<!\d)(\d{1,2})(?!\d)\s*月\s*(?<!\d)(\d{1,2})(?!\d)\s*日\s*(?:前|截止|结束)", t)
    if m:
        return _mkdate(m.group(1) or datetime.date.today().year, m.group(2), m.group(3))
    # 英文：free until / offer ends / ends on / valid until Dec 31, 2026
    # 日后加 (?!\d)：防 "until October 2026" 把年份前两位当日子（LocaSub 误标已结束根因）
    m = re.search(r"(?:free until|offer ends|ends on|valid until|sale ends|until)\s+"
                  r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?!\d)(?:st|nd|rd|th)?(?:,?\s*(\d{4})(?!\d))?",
                  t, re.I)
    if m:
        return _mkdate(m.group(3) or datetime.date.today().year, MONTHS[m.group(1).lower()], m.group(2))
    # Google Play：Sale ends in 3 days
    m = re.search(r"(?:sale|offer) ends in\s+(\d+)\s+days?", t, re.I)
    if m:
        return (datetime.date.today() + datetime.timedelta(days=int(m.group(1)))).isoformat()
    return ""

def epic_free_until(slug):
    """Epic 商品页常 403，改查官方免费游戏接口：按 slug 匹配当前免费活动，
    返回 (截止日, 原价, 标题, 图标)。"""
    try:
        d = fetch_json("https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
                       "?locale=zh-CN&country=US&allowCountries=US")
        els = d["data"]["Catalog"]["searchStore"]["elements"]
    except Exception:
        return "", "", "", ""
    for e in els:
        ps = e.get("productSlug") or ""
        mappings = [m.get("pageSlug", "") for m in ((e.get("catalogNs") or {}).get("mappings") or [])]
        if slug and not (ps.startswith(slug) or slug in mappings):
            continue
        ends = []
        for promo in ((e.get("promotions") or {}).get("promotionalOffers") or []):
            ends += [o.get("endDate") for o in promo.get("promotionalOffers", []) if o.get("endDate")]
        if not ends:
            continue
        end = datetime.datetime.fromisoformat(min(ends).replace("Z", "+00:00"))
        # 换算北京时间，截止时刻前一分钟所在日期 = 最后可领日
        last_day = (end + datetime.timedelta(hours=8) - datetime.timedelta(minutes=1)).date()
        orig = (((e.get("price") or {}).get("totalPrice") or {}).get("originalPrice") or 0) / 100
        imgs = e.get("keyImages") or []
        icon = next((i["url"] for i in imgs if i.get("type") == "OfferImageTall"),
                    imgs[0]["url"] if imgs else "")
        return (last_day.isoformat(), (f"${orig:.2f}" if orig else ""),
                e.get("title", ""), icon)
    return "", "", "", ""

# ---------- 各来源采集 ----------

TIP_WORDS = ("tip", "donate", "donation", "support", "coffee", "juice", "buy me",
             "打赏", "赞助", "咖啡", "果汁", "请喝", "奶茶", "捐赠", "支持作者", "支持开发者",
             "支持创作者", "投喂", "应援", "感谢支持", "加个蛋", "蛋饼")
TIP_PATTERNS = (r"请.{0,6}吃", r"给.{0,6}加个", r"请.{0,6}喝")

def is_zero_price(price):
    """商店页内购价格字符串是否零元（¥0.00/US$0.00/CN¥0/免费 等写法都认）。"""
    price = (price or "").strip()
    if price in ("免费", "免費", "Free", "free", "無料", "무료"):
        return True
    m = re.search(r"([\d.]+)\s*$", price)
    try:
        return bool(m) and float(m.group(1)) == 0
    except ValueError:
        return False

def iap_all_tips(items):
    """内购清单原始数据 [(名称, 价格)] 全部为打赏/赞助类时返回 True（应用实际免费）。"""
    names = [n.strip().lower() for n, _ in items if n.strip()]
    if not names:
        return False
    for name in names:
        if not (any(w in name for w in TIP_WORDS) or any(re.search(p, name) for p in TIP_PATTERNS)):
            return False
    return True


IAP_TITLE_RE = re.compile(r"(in[\s-]?app\s*purchase|app\s*[内內]购买|app\s*[內内]購買|應用程式內購買|應用內購買|App内課金|앱 내 구입)", re.I)
def _json_str(raw):
    try: return json.loads('"' + raw + '"')
    except Exception: return raw
def parse_iap_json(page):
    """从 App Store 页面内嵌 JSON（shoebox/hydration）抠内购清单。
    页面带 ?l=zh-Hans-CN，内购名取简体中文地化版。返回 [(name, price)]。"""
    if "leadingText" not in page: return []
    block_re = re.compile(r'"title"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"summary"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"items"\s*:\s*\[([\s\S]{0,8000}?)\]')
    pair_re = re.compile(r'"leadingText"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"trailingText"\s*:\s*"((?:[^"\\]|\\.)*)"')
    for m in block_re.finditer(page):
        if not IAP_TITLE_RE.search(_json_str(m.group(1))): continue
        items=[]
        for q in pair_re.finditer(m.group(3)):
            n=_json_str(q.group(1)).strip(); pr=_json_str(q.group(2)).strip()
            if n or pr: items.append((n,pr))
        if items: return items
    return []
def parse_app_ld(page):
    """App Store 页 ld+json 的应用名/简介；带 ?l=zh-Hans-CN 时为简体中文地化版（开发者做了中文地化才有）。"""
    m=re.search(r'id=software-application[^>]*>(.*?)</script>',page,re.S)
    if not m: return "",""
    try:
        d=json.loads(m.group(1))
        return (d.get("name") or "").strip(),(d.get("description") or "").strip()
    except Exception:
        return "",""
def parse_app_subtitle(page, app_id):
    """App Store 页副标题（名称下开发者写的一句话介绍），?l=zh-Hans-CN 页为简体中文地化版。
    优先按 lockup 的 adamId 精确匹配本应用（推荐区也有副标题，别抓错）；
    兜底取页面第一个可见 subtitle（主应用区在推荐区之前）。"""
    if app_id:
        for m in re.finditer(r'"adamId"\s*:\s*"' + re.escape(str(app_id)) + r'"', page):
            seg = page[m.start():m.start() + 800]
            sm = re.search(r'"subtitle"\s*:\s*"((?:[^"\\]|\\.)*)"', seg)
            if sm:
                sub = _json_str(sm.group(1)).strip()
                if sub and sub not in _GENRE_SUBTITLES:
                    return sub
                if sub:
                    return ""
    m = re.search(r'class="subtitle[^"]*"[^>]*>([^<]{1,80})', page)
    sub = html.unescape(m.group(1)).strip() if m else ""
    return "" if sub in _GENRE_SUBTITLES else sub

# 应用没写副标题时商店页拿分类名顶替（如「体育」「效率」），这类不算副标题
_GENRE_SUBTITLES = {
    "体育", "休闲", "益智解谜", "效率", "音乐", "工具", "娱乐", "教育", "财务",
    "健康健美", "生活", "购物", "社交", "摄影与录像", "图形与设计", "新闻", "天气",
    "旅游", "美食佳饮", "图书", "参考", "商务", "医疗", "导航", "儿童", "贴纸",
    "杂志与报刊", "游戏", "动作", "冒险", "街机", "桌面", "卡牌", "赌场", "家庭",
    "竞速", "角色扮演", "模拟", "策略", "文字", "问答", "桌面游戏", "音乐游戏",
    "Sports", "Casual", "Puzzle", "Productivity", "Music", "Utilities", "Entertainment",
    "Education", "Finance", "Health & Fitness", "Lifestyle", "Shopping", "Social Networking",
    "Photo & Video", "Graphics & Design", "News", "Weather", "Travel", "Food & Drink",
    "Books", "Reference", "Business", "Medical", "Navigation", "Kids", "Games",
    "Action", "Adventure", "Arcade", "Board", "Card", "Casino", "Family", "Racing",
    "Role Playing", "Simulation", "Strategy", "Word", "Trivia",
}
def parse_iap_text(page):
    """页面纯文本正则兜底（?l=zh-Hans-CN 页标题为中文，一并认）。"""
    i=-1
    for head in ("In-App Purchases","App 内购买项目","App 内购买","应用内购买","App 內購買","應用程式內購買","App内課金","앱 내 구입"):
        i=page.find(head)
        if i>=0: break
    if i<0: return []
    seg=re.sub(r"<[^>]+>"," ",page[i:i+6000])
    seg=html.unescape(re.sub(r"\s+"," ",seg))
    seg=seg.split("Learn More")[0].split("了解更多")[0]
    seg=seg.replace("In-App Purchases Yes","").replace("App 内购买项目","").strip()
    return [(n.strip(),pr) for n,pr in re.findall(r"(.+?)\s+((?:US\$|HK\$|NT\$|[\$¥₩])[\d,]+(?:\.\d+)?)(?=\s|$)",seg) if n.strip()]

def from_appstore(url, board, typ, desc_hint=""):
    e = blank(); e["claimUrl"] = url
    q = parse_qs(urlparse(url).query)
    m = re.search(r"id(\d{6,})", url)
    app_id = (q.get("id") or [m.group(1) if m else ""])[0]
    code = (q.get("code") or [""])[0]
    if code:
        e.update(platform="ios", source="兑换链接", type="兑换链接",
                 deal="点链接直接兑换，先到先得", redeemCode=code)
    info = {}
    infos = {}
    link_region = region_of_url(url)
    if app_id:
        # 国区/美区照旧查（价格/评分口径不变），链接带其他地区段再多查该区
        countries = ["us", "cn"] + ([link_region] if link_region not in ("", "us", "cn") else [])
        for country in countries:
            r = lookup_one(app_id, country)
            if r:
                infos[country] = r
        info = infos.get(link_region) or infos.get("us") or infos.get("cn") or {}
        e["regions"] = [REGION_NAME[c] for c in sorted(infos, key=lambda c: REGIONS[c][2])]
        cn = infos.get("cn") or {}
        fp = cn.get("formattedPrice", "")
        if fp and fp not in ("免费", "Free", "¥0.00", "CN¥0.00"):
            e["priceCN"] = fp
    if info:
        # 名称先用美区 Lookup 英文名占位，中文名以下方 ?l=zh-Hans-CN 页面为准（不用国区 Lookup 中文名）
        e["name"] = (infos.get(link_region) or infos.get("us") or {}).get("trackName", "")
        e["icon"] = info.get("artworkUrl100", "")
        e["category"] = info.get("primaryGenreName", "")
        e["developer"] = info.get("sellerName", "")
        e["size"] = fmt_size(info.get("fileSizeBytes"))
        _langs = info.get("languageCodesISO2A") or []
        e["languages"] = len(_langs)
        e["supportsChinese"] = "ZH" in [str(x).upper() for x in _langs]
        # Lookup 补充字段（零额外请求）：最低系统/版本/更新日期/年龄分级
        e["minOS"] = info.get("minimumOsVersion") or (infos.get("cn") or {}).get("minimumOsVersion","")
        e["version"] = info.get("version") or (infos.get("cn") or {}).get("version","")
        _upd = info.get("currentVersionReleaseDate") or (infos.get("cn") or {}).get("currentVersionReleaseDate","")
        e["updatedDate"] = _upd[:10] if _upd else ""
        e["ageRating"] = info.get("contentAdvisoryRating") or info.get("trackContentRating") or (infos.get("cn") or {}).get("contentAdvisoryRating","")
        cnt = info.get("userRatingCount") or 0
        e["rating"] = f"{info.get('averageUserRating',0):.1f}（{cnt}）" if cnt else "暂无评分"
        # 各区评分分开存（ratings 按国家码），头条按地区权重取，ratingCn/ratingUs 兼容旧数据
        for _cc, _i in infos.items():
            _c = _i.get("userRatingCount") or 0
            if _c:
                e["ratings"][_cc] = f"{_i.get('averageUserRating',0):.1f}（{_c}）"
        e["ratingCn"] = e["ratings"].get("cn", "")
        e["ratingUs"] = e["ratings"].get("us", "")
        # 简介先按帖子中文说明 > 英文占位，中文简介以下方 ?l=zh-Hans-CN 页面为准（不用国区 Lookup 简介）
        if has_cjk(desc_hint):
            e["description"] = trunc(desc_hint)
        else:
            e["description"] = trunc((infos.get(link_region) or infos.get("us") or {}).get("description", ""))
        devs = info.get("supportedDevices") or []
        for label, prefix in (("iPhone","iPhone"),("iPad","iPad"),("Apple Watch","AppleWatch"),
                              ("Apple TV","AppleTV"),("Mac","Mac")):
            if any(d.startswith(prefix) for d in devs):
                e["devices"].append(label)
        if info.get("kind") == "mac-software" and "Mac" not in e["devices"]:
            e["devices"].append("Mac")
        e["screenshots"] = (info.get("screenshotUrls") or info.get("ipadScreenshotUrls") or [])[:3]
        kind = info.get("kind", "")
        mac_only = kind == "mac-software"
        e["platform"] = board or "ios"
        if not code:
            e["source"] = "App Store"
            e["type"] = typ or "内购限免"
    else:
        e["platform"] = board or "ios"
        e["source"] = e["source"] or "App Store"
        e["type"] = e["type"] or typ or "内购限免"
    # 采集 App Store 页面「In-App Purchases」内购项目名称与价格
    items = []
    page_ok = False
    if app_id:
        # 页面抓取选区: 国区有抓国区页（内购人民币价+简体中文），否则链接地区
        # （港台繁体中文、日韩本地语言），再否则美区简体中文页。只发一次请求。
        region = "cn" if "cn" in infos else (link_region if link_region in infos else "us")
        lang = REGIONS[region][1]
        try:
            page = fetch(f"https://apps.apple.com/{region}/app/id{app_id}?l={lang}")
            page_ok = True
            page_name, page_desc = parse_app_ld(page)
            # 优先级: ?l=zh-Hans-CN 页面中文 > 帖子中文说明 > 英文（国区 Lookup 只核实价格/评分等，不作中文来源）
            if has_cjk(page_name):
                e["name"] = page_name
            if has_cjk(page_desc):
                e["description"] = trunc(page_desc)
            sub = parse_app_subtitle(page, app_id)
            if sub:
                e["subtitle"] = sub
            e["freeUntil"] = extract_deadline(page)
            items = parse_iap_json(page) or parse_iap_text(page)
            if page_ok and not items and not code and e["type"] == "内购限免":
                # 商店页抓取成功但无内购清单 = 应用没有内购项目，
                # 按本体限免标，不按渠道标题/默认口径标内购限免
                # （2026-12-25 用户定性：无内购项目属于本体限免；
                #   页面抓取失败 page_ok=False 时不走这里，维持原类型防误判）
                e["type"] = "本体限免"
            if items:
                e["iapCount"] = len(items)
                # 单项/多项统一「名称 价格」逐项记录：零元项价格必须落盘，
                # 否则监控无基线判定恢复（单项只记名字曾导致误跳+监控盲区）。
                e["iapName"] = " / ".join(f"{n} {pr}" for n, pr in items)
                e["_iapZero"] = [n for n, pr in items if is_zero_price(pr)]
                if len(items) == 1 and not is_zero_price(items[0][1]):
                    # 单项付费价作划线原价展示；零元不写 iapPrice，免页面显示「免费 ¥0.00」划线
                    e["iapPrice"] = items[0][1]
        except Exception:
            pass
    if e["type"] == "内购限免" and iap_all_tips(items):
        # 内购全是打赏/赞助/咖啡果汁类：应用实际免费，按本体限免标
        e["type"] = "本体限免"
        e["deal"] = "免费应用，内购为自愿打赏"
        e["iapPrice"] = ""
    if e["type"] == "内购限免" and items and not any(is_zero_price(pr) for _, pr in items):
        # 按商店页解析出的内购清单原始数据判定（不用展示字符串反推）：
        # 清单里没有零元项 = 商店页核实不到限免，不收。
        # 打赏/咖啡/支持开发者类已在上面转本体限免，不受此规则影响；
        # 清单为空已在上面转本体限免（页面抓取成功时），不走这里。
        e["_skip"] = "内购清单无0元项"
    if e["type"] == "内购限免" and not e["deal"]:
        e["deal"] = "内购限时免费"
    if e["type"] == "本体限免" and infos and all((i.get("price") or 0) > 0 for i in infos.values()):
        # 本体限免须至少一个已查地区现价为 0; 全区付费 = 已恢复原价或误报,
        # 不收 (2026-12-27 Schulte/iDevice 帖发时限免、补采时已恢复)
        e["_skip"] = "本体全区付费（已恢复原价）"
    if e["type"] == "本体限免" and not e["deal"]:
        e["deal"] = "本体限时免费"
        e["originalPrice"] = e["originalPrice"] or e["priceCN"] or "付费应用"
    if e["regions"] or region_of_url(url):
        e["claimUrl"] = appstore_zh_url(e["claimUrl"])
    return e

def play_price(page):
    """Play 详情页现价(美元): schema.org offers/itemprop price; 查不到返回 None。"""
    m = re.search(r'itemprop="price"\s+content="\$?([\d.]+)"', page)
    if not m:
        m = re.search(r'"offers":\[\{"@type":"Offer","price":"([\d.]+)"', page)
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None

def from_play(url, board, typ, desc_hint=""):
    e = blank(); e.update(platform="android", source="Google Play",
                           type=typ or "本体限免", claimUrl=url,
                           deal="Google Play 限时免费（以商店显示为准）")
    try:
        page = fetch(url + ("&" if "?" in url else "?") + "hl=en&gl=US")
        e["name"] = re.sub(r"\s*-\s*Apps on Google Play.*$", "", og(page, "title") or page_title(page))
        e["icon"] = og(page, "image")
        e["description"] = trunc(og(page, "description"))
        if has_cjk(desc_hint) and not has_cjk(e["description"]):
            e["description"] = trunc(desc_hint)
        price = play_price(page)
        if price:
            e["price"] = f"${price:.2f}"
            e["originalPrice"] = e["price"]
            e["deal"] = f"Google Play 现价 {e['price']}，当前非免费（以商店显示为准）"
        m = re.search(r"([\d.]+) star", page)
        if m: e["rating"] = m.group(1)
        m = re.search(r'"([\d.]+[KMB]\+)"', page)
        if m: e["subtitle"] = f"{m.group(1)} 下载"
        e["freeUntil"] = extract_deadline(page)
    except Exception as ex:
        e["name"] = f"（抓取失败 {ex}）"
    return e

def from_steam(url, board, typ, desc_hint=""):
    e = blank(); e.update(platform="game", source="Steam", type="本体限免", claimUrl=url,
                           deal="Steam 限时免费领取入库（以商店为准）")
    m = re.search(r"/app/(\d+)", url)
    if m:
        try:
            data = fetch_json(f"https://store.steampowered.com/api/appdetails?appids={m.group(1)}&cc=us&l=schinese")
            d = (data.get(m.group(1)) or {}).get("data") or {}
            e["name"] = d.get("name", "")
            e["icon"] = d.get("header_image", "")
            e["developer"] = " / ".join(d.get("developers") or [])
            e["category"] = "游戏"
            e["description"] = trunc(re.sub(r"<[^>]+>", "", d.get("short_description", "")))
            po = d.get("price_overview") or {}
            if po.get("initial_formatted"):
                e["originalPrice"] = po["initial_formatted"]
            if po.get("discount_expiration"):
                e["freeUntil"] = datetime.datetime.fromtimestamp(
                    po["discount_expiration"]).date().isoformat()
            if po.get("final"):
                e["price"] = po.get("final_formatted") or e["price"]
                e["deal"] = (f"Steam 现价 {e['price']}（-{po.get('discount_percent', 0)}%），"
                             "当前非免费，以商店页为准")
        except Exception:
            pass
    if not e["name"]:
        try:
            page = fetch(url)
            e["name"] = re.sub(r"\s*on Steam.*$", "", og(page, "title") or page_title(page))
            e["icon"] = og(page, "image")
        except Exception:
            pass
    return e

def from_epic(url, board, typ, desc_hint=""):
    e = blank(); e.update(platform="game", source="Epic", type="本体限免", claimUrl=url,
                           deal="Epic 限时免费领取入库", category="游戏")
    slug = urlparse(url).path.rstrip("/").split("/")[-1]
    try:
        page = fetch(url)
        e["name"] = re.sub(r"\s*\|\s*Download.*$", "", og(page, "title") or page_title(page))
        e["icon"] = og(page, "image")
        e["description"] = trunc(og(page, "description"))
        e["freeUntil"] = extract_deadline(page)
    except Exception:
        e["name"] = slug.replace("-", " ").title()
    until, orig, title, icon = epic_free_until(slug)
    if until:
        e["freeUntil"] = until
    if orig and not e["originalPrice"]:
        e["originalPrice"] = orig
    if title and (not e["name"] or e["name"] == slug.replace("-", " ").title()):
        e["name"] = title
    if icon and not e["icon"]:
        e["icon"] = icon
    if has_cjk(desc_hint) and not has_cjk(e["description"]):
        e["description"] = trunc(desc_hint)
    return e

# TestFlight 名额状态文案 (与 monitor.py 同口径)
TF_STATUS_PATTERNS = [
    ("not-accepting", re.compile(r"This beta isn'?t accepting any new testers right now"
                                 r"|版本目前不接受任何新测试员|此测试目前不接受新测试员"
                                 r"|Beta\s*版目前不接受", re.I)),
    ("full", re.compile(r"This beta is full|(?:此|该)?(?:Beta\s*)?(?:版本的?)?测试(?:员|人员)?已满", re.I)),
    ("expired", re.compile(r"this beta has expired|beta\s*已过期|测试已过期", re.I)),
    ("ended", re.compile(r"this beta has ended|beta\s*已结束|测试已结束", re.I)),
]

def testflight_status(page):
    """join 页名额状态: active/full/not-accepting/expired/ended。"""
    for status, pat in TF_STATUS_PATTERNS:
        if pat.search(page or ""):
            return status
    return "active"

def testflight_name(page):
    t = page_title(page)
    m = (re.search(r"Join the (.+?) beta", t)
         or re.search(r"加入 Beta 版[“\"](.+?)[”\"]", t))
    return m.group(1).strip() if m else ""

def testflight_entry(url, page=None):
    """生成 TestFlight 条目: price 统一「内测」, 状态写 betaStatus 供页面打标签
    (active 可加入 / full 已满员 / not-accepting 暂不接受 / expired|ended 已结束)。"""
    e = blank(); e.update(platform="testflight", source="TestFlight", type="内测",
                           price="内测", claimUrl=url, deal="TestFlight 公开内测")
    if page is None:
        page = fetch(url)
    e["name"] = testflight_name(page)
    e["betaStatus"] = testflight_status(page)
    m = re.search(r"app-icon[^>]*background-image:\s*url\((https://[^)]+)\)", page)
    if m:
        e["icon"] = m.group(1)
    e["description"] = "TestFlight 内测，点链接在 TestFlight 里接受邀请即可安装，名额有限、满了就进不去。"
    return e

def from_testflight(url, board, typ):
    try:
        return testflight_entry(url)
    except Exception:
        e = blank(); e.update(platform="testflight", source="TestFlight", type="内测",
                               price="内测", claimUrl=url, deal="TestFlight 公开内测")
        e["description"] = "TestFlight 内测，点链接在 TestFlight 里接受邀请即可安装，名额有限、满了就进不去。"
        return e

# ---- TestFlight 热门判定: 正式版 App Store 评分量 / GitHub star ----
POPULAR_RATING_MIN = 1000   # App Store 评分数量门槛
POPULAR_STAR_MIN = 1000     # GitHub star 门槛
_POPULAR_CACHE = {}
_GENERIC_CORES = {"test", "beta", "app", "ios", "music", "video", "photo", "photos",
                  "player", "browser", "chat", "notes", "note", "clock", "weather",
                  "calculator", "calendar", "reader", "editor", "manager", "tools"}

def _core_name(name):
    """取应用名主干: 去括号与 ' - 副标题' / ': 副标题' / '| 副标题'。"""
    n = re.sub(r"[（(\[].*?[)）\]]", " ", name or "")
    n = re.split(r"\s[-–—|]\s|[:：]", n)[0]
    return re.sub(r"\s+", " ", n).strip()

def _compact(s):
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", (s or "").lower())

def _tokens(name):
    return [t for t in re.split(r"[^0-9a-z\u3400-\u9fff]+", _core_name(name).lower()) if t]

def _name_similar(a, b, exact=False):
    """名称校验防同名误判。

    exact=True (GitHub 仓库名): 主干紧凑形必须完全一致 (chatlo != chatlog)。
    否则 (App Store 正式版名): 紧凑形一致, 或一方词元是另一方前缀
    (Telegram ~ Telegram Messenger), 或相似度 >=0.95。
    """
    ca, cb = _compact(_core_name(a)), _compact(_core_name(b))
    if not ca or not cb:
        return False
    if ca == cb:
        return True
    if exact:
        return False
    ta, tb = _tokens(a), _tokens(b)
    if ta and tb and (tb[:len(ta)] == ta or ta[:len(tb)] == tb):
        return True
    return difflib.SequenceMatcher(None, ca, cb).ratio() >= 0.95

def testflight_popularity(name):
    """查 TestFlight 应用是否热门, 返回证据字符串或 None。

    正式版在 App Store (美区, 无果再查国区) 评分数量 >=1000, 或 GitHub
    同名仓库 star >=1000, 且名称相似度校验通过, 才算热门。查不到按非热门。
    请求走 fetch 节流; 同名结果进程内缓存。
    """
    core = _core_name(name)
    key = _compact(core)
    if key in _POPULAR_CACHE:
        return _POPULAR_CACHE[key]
    result = None
    if len(key) >= 4 and key not in _GENERIC_CORES:
        # 1) App Store 正式版评分数量
        for country in ("US", "CN"):
            try:
                d = fetch_json("https://itunes.apple.com/search?term=" + quote(core)
                               + f"&entity=software&limit=10&country={country}")
            except Exception:
                break
            best = None
            for r in d.get("results", []):
                cnt = r.get("userRatingCount") or 0
                if cnt >= POPULAR_RATING_MIN and _name_similar(name, r.get("trackName") or ""):
                    if best is None or cnt > best[0]:
                        best = (cnt, r.get("trackName") or core)
            if best:
                result = f"App Store 热门：{best[1]}（{country} 区评分 {best[0]:,}）"
                break
        # 2) GitHub 同名仓库 star (App Store 已证热门则不再查, 省请求)
        if not result:
            try:
                d = fetch_json("https://api.github.com/search/repositories?q="
                               + quote(core + " in:name") + "&sort=stars&order=desc&per_page=5")
                for r in d.get("items", []):
                    stars = r.get("stargazers_count") or 0
                    if (stars >= POPULAR_STAR_MIN and not r.get("fork")
                            and not r.get("archived")
                            and _name_similar(name, r.get("name") or "", exact=True)):
                        result = f"GitHub 热门：{r.get('full_name')}（★ {stars:,}）"
                        break
            except Exception:
                pass
    _POPULAR_CACHE[key] = result
    return result

def from_github(url, board, typ):
    e = blank(); e.update(platform="github", source="GitHub", type="开源推荐",
                           price="开源免费", claimUrl=url)
    m = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)", url)
    if m:
        owner, repo = m.group(1), m.group(2).removesuffix(".git")
        e["name"] = repo; e["developer"] = owner
        e["icon"] = f"https://github.com/{owner}.png"
        try:
            d = fetch_json(f"https://api.github.com/repos/{owner}/{repo}")
            e["rating"] = f"★ {d.get('stargazers_count',0):,}"
            lic = (d.get("license") or {}).get("spdx_id") or ""
            e["deal"] = f"{lic} 开源" if lic and lic != "NOASSERTION" else "开源项目"
            e["description"] = trunc(d.get("description") or "")
            e["category"] = (d.get("language") or "开源项目")
        except Exception:
            pass
    return e

def from_web(url, board, typ, source_hint=""):
    e = blank(); e["claimUrl"] = url
    host = urlparse(url).netloc
    try:
        page = fetch(url)
        e["name"] = og(page, "title") or page_title(page) or host
        e["description"] = trunc(og(page, "description"))
        icon = og(page, "image")
        if not icon:
            m = re.search(r'<link[^>]+rel=["\'][^"\']*icon[^"\']*["\'][^>]+href=["\']([^"\']+)', page, re.I)
            if m:
                href = m.group(1)
                icon = href if href.startswith("http") else f"https://{host}/" + href.lstrip("/")
        e["icon"] = icon or f"https://{host}/favicon.ico"
        e["freeUntil"] = extract_deadline(page)
    except Exception:
        e["name"] = host
        e["icon"] = f"https://{host}/favicon.ico"
    if typ == "兑换码":
        e.update(platform="ios", source=source_hint or "网页兑换码", type="兑换码",
                 deal="官网领兑换码/授权")
    elif typ == "兑换链接" or board == "ios":
        e.update(platform="ios", source="兑换链接", type="兑换链接", deal="活动页领取兑换码")
    else:
        e.update(platform="web", source="网页", type="网页推荐", price="网页工具", deal="网页推荐")
    return e

def collect(url, board=None, typ=None, source_hint="", desc_hint=""):
    host = urlparse(url).netloc.lower()
    if "apps.apple.com" in host: return from_appstore(url, board, typ, desc_hint)
    if "play.google.com" in host: return from_play(url, board, typ, desc_hint)
    if "store.steampowered.com" in host: return from_steam(url, board, typ, desc_hint)
    if "store.epicgames.com" in host: return from_epic(url, board, typ, desc_hint)
    if "testflight.apple.com" in host: return from_testflight(url, board, typ)
    if host in ("github.com", "www.github.com"): return from_github(url, board, typ)
    return from_web(url, board, typ, source_hint)

def parse_links(text):
    board = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        head = re.sub(r"[:：\s]", "", line).lower()
        if head in BOARD_HEADERS and "http" not in line:
            board = BOARD_HEADERS[head]; continue
        m = re.search(r"https?://\S+", line)
        if not m:
            continue
        url = m.group(0).rstrip("）)。,，")
        label = re.search(r"\[(.+?)\]", line)
        b, typ, src = board, None, ""
        if label:
            key = re.sub(r"\s", "", label.group(1)).lower()
            if key in LABEL_MAP:
                lb, typ, src = LABEL_MAP[key]
                b = lb or b
                src = src or ""
        yield url, b, typ, src

def main():
    argv = sys.argv[1:]
    dry = "--dry-run" in argv
    target_date = None
    if "--date" in argv:
        i = argv.index("--date"); target_date = argv[i + 1]; del argv[i:i + 2]
    args = [a for a in argv if a != "--dry-run"]
    text = sys.stdin.read() if not args or args[0] == "-" else Path(args[0]).read_text(encoding="utf-8")
    day_date = target_date or datetime.datetime.now(TZ).strftime("%Y-%m-%d")
    data = common.load_data()
    entries = []
    batch_keys = set()
    for url, board, typ, src in parse_links(text):
        dup = common.find_recent_dup(data, url, day_date)
        if dup:
            print(f"[跳过 近7天已收录 {dup[0]}] {dup[1].get('name','')}  <- {url}",
                  file=sys.stderr); continue
        try:
            e = collect(url, board, typ, src)
        except Exception as ex:
            e = blank(); e.update(claimUrl=url, name=f"（抓取失败 {ex}）", platform=board or "web")
        if e.get("_skip"):
            print(f"[跳过 {e['_skip']}] {e['name']}  <- {url}", file=sys.stderr); continue
        keys = common.dedup_keys(e.get("claimUrl"), e)
        dup = common.find_recent_dup(data, e.get("claimUrl"), day_date, e)
        if dup:
            print(f"[跳过 近7天已收录 {dup[0]}] {e['name']}  <- {url}",
                  file=sys.stderr); continue
        if keys & batch_keys:
            print(f"[跳过 本批重复] {e['name']}  <- {url}", file=sys.stderr); continue
        batch_keys |= keys
        entries.append(e)
        print(f"[{e['platform']}/{e['type']}] {e['name']}  <- {url}", file=sys.stderr)
    if dry:
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        return
    now = datetime.datetime.now(TZ)
    # 按日期归档：每天一批，往期保留、跨日可访问（页面用 ?date=YYYY-MM-DD 直达）
    if not data.get("days"):
        data["days"] = [{"date": data["date"], "updatedAt": data.get("updatedAt", data["date"]),
                         "apps": data.get("apps", [])}]
    day = next((d for d in data["days"] if d["date"] == day_date), None)
    if day is None:
        day = {"date": day_date, "updatedAt": "", "apps": []}
        data["days"].append(day)
    fresh = list(entries)  # 近7天重复已在采集前跳过，这里只新增
    day["apps"] = fresh + day["apps"]
    day["updatedAt"] = now.strftime("%Y-%m-%d %H:%M")
    data["days"].sort(key=lambda d: d["date"], reverse=True)
    latest = data["days"][0]  # 顶层镜像最新一天，兼容旧页面缓存
    common.save_data(data)
    print(f"已写入 data.json：{day_date} 共 {len(day['apps'])} 条，归档 {len(data['days'])} 天", file=sys.stderr)

if __name__ == "__main__":
    main()
