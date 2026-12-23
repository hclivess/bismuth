# -*- coding: utf-8 -*-
"""Unified bismuth.cz builder — one template for every page: shared SEO head (meta/OG/Twitter/JSON-LD),
one header/nav, one footer, one download-button style. build_pages.py renders the landing page, the 10-year
retrospective, the press catalog, the cleaned coverage articles, sitemap.xml and robots.txt.

Design: ONE framework-free stylesheet, web/site/assets/site.css (system fonts, inline SVG icons, no external
requests), shared with explorer.bismuth.cz so the site and the explorer are the same product visually.
Sources: web/site/*.md, web/site/coverage/*.md and the catalog data in gen_catalog.py.
"""
import html as _h, os, glob, re, datetime, hashlib
import markdown2

BASE = "https://bismuth.cz"
HERE = os.path.dirname(os.path.abspath(__file__))
SITE_MD = os.path.dirname(HERE)                         # web/site: 10-years md/bbcode + coverage md sources
COVERAGE_MD = os.path.join(SITE_MD, "coverage")
OUT = os.environ.get("SITE_OUT", "/tmp/site_out")
os.makedirs(OUT, exist_ok=True)
os.makedirs(OUT + "/coverage", exist_ok=True)
e = _h.escape
PAGES = []   # (relpath, lastmod_priority) for sitemap

# Extensionless page URLs (nginx try_files serves the .html file; links + canonicals drop the suffix).
URL_STORY = "/10-years-of-bismuth"
URL_PRESS = "/Bismuth_Interview_Catalog"
URL_DEV = "/developers"
EXPLORER = "https://explorer.bismuth.cz/"
GITHUB = "https://github.com/hclivess/Bismuth"

# The whole design system is ONE external stylesheet shared with explorer.bismuth.cz (cached once,
# cache-busted by content hash). Edit web/site/assets/site.css, never per-page CSS.
CSS_PATH = os.path.join(SITE_MD, "assets", "site.css")
CSS_VER = hashlib.sha256(open(CSS_PATH, "rb").read()).hexdigest()[:10]

# Inline stroke icons (24x24, currentColor) — one consistent set instead of emoji.
_ICONS = {
    "arrow": "<path d='M5 12h14M13 6l6 6-6 6'/>",
    "ext": "<path d='M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5'/>",
    "download": "<path d='M12 4v11M7 10l5 5 5-5M5 20h14'/>",
    "check": "<path d='M20 6 9 17l-5-5'/>",
    "shield": "<path d='M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z'/><path d='m9 12 2 2 4-4'/>",
    "code": "<path d='m8 8-4 4 4 4M16 8l4 4-4 4M14 5l-4 14'/>",
    "layers": "<path d='m12 3 9 5-9 5-9-5z'/><path d='m3 13 9 5 9-5'/>",
    "cpu": "<rect x='6' y='6' width='12' height='12' rx='2'/><path d='M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4'/>",
    "puzzle": "<path d='M10 4a2 2 0 1 1 4 0v2h4v4h-2a2 2 0 1 0 0 4h2v4h-4v-2a2 2 0 1 0-4 0v2H6v-4h2a2 2 0 1 0 0-4H6V6h4z'/>",
    "book": "<path d='M4 5a2 2 0 0 1 2-2h13v16H6a2 2 0 0 0-2 2z'/><path d='M4 21V5M8 7h7'/>",
    "copy": "<rect x='9' y='9' width='11' height='11' rx='2'/><path d='M5 15V5a1 1 0 0 1 1-1h10'/>",
    "menu": "<path d='M4 7h16M4 12h16M4 17h16'/>",
    "file": "<path d='M14 3H6a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8z'/><path d='M14 3v5h5'/>",
    "hash": "<path d='M5 9h14M5 15h14M10 4 8 20M16 4l-2 16'/>",
    "key": "<circle cx='8' cy='15' r='4'/><path d='m11 12 9-9M16 7l3 3M14 9l2 2'/>",
    "gauge": "<path d='M4 18a8 8 0 1 1 16 0'/><path d='m12 18 4-6'/>",
    "clock": "<circle cx='12' cy='12' r='9'/><path d='M12 7v5l3 2'/>",
    "binary": "<rect x='4' y='4' width='6' height='9' rx='3'/><path d='M16 4v9M14 6l2-2M6 20h4M8 16v4M14 16h4v4h-4z'/>",
    "pickaxe": "<path d='M14 4c3 0 5 1 6 3-3-1-5-1-7 0M4 20l9-9M10 4c-3 0-5 1-6 3 3-1 5-1 7 0'/><path d='m11 9 4 4'/>",
    "api": "<path d='M4 7h16M4 12h10M4 17h7'/><path d='m17 14 3 3-3 3'/>",
    "plug": "<path d='M9 3v5M15 3v5M7 8h10v3a5 5 0 0 1-10 0zM12 16v5'/>",
    "terminal": "<rect x='3' y='4' width='18' height='16' rx='2'/><path d='m7 9 3 3-3 3M13 15h4'/>",
    "git": "<circle cx='6' cy='6' r='2'/><circle cx='6' cy='18' r='2'/><circle cx='18' cy='9' r='2'/><path d='M6 8v8M18 11c0 4-6 3-10 6'/>",
}


def icon(name, cls=""):
    c = f" class='{cls}'" if cls else ""
    return (f"<svg{c} viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' "
            f"stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>{_ICONS[name]}</svg>")


def head(title, desc, canonical, og_type="website", jsonld=None, extra_head=""):
    j = "\n  <script type='application/ld+json'>%s</script>" % jsonld if jsonld else ""
    return f"""<!doctype html>
<html lang='en'>
<head>
  <meta charset='utf-8'>
  <meta name='viewport' content='width=device-width, initial-scale=1'>
  <title>{e(title)}</title>
  <meta name='description' content='{e(desc)}'>
  <link rel='canonical' href='{e(canonical)}'>
  <meta name='robots' content='index, follow, max-image-preview:large'>
  <meta name='theme-color' content='#090c11'>
  <meta name='color-scheme' content='dark'>
  <meta name='author' content='Bismuth Foundation'>
  <meta property='og:type' content='{og_type}'>
  <meta property='og:site_name' content='Bismuth'>
  <meta property='og:title' content='{e(title)}'>
  <meta property='og:description' content='{e(desc)}'>
  <meta property='og:url' content='{e(canonical)}'>
  <meta property='og:image' content='{BASE}/assets/og.png'>
  <meta property='og:image:width' content='1200'>
  <meta property='og:image:height' content='630'>
  <meta name='twitter:card' content='summary_large_image'>
  <meta name='twitter:title' content='{e(title)}'>
  <meta name='twitter:description' content='{e(desc)}'>
  <meta name='twitter:image' content='{BASE}/assets/og.png'>
  <link rel='icon' href='/favicon.svg' type='image/svg+xml'>
  <link rel='stylesheet' href='/assets/site.css?v={CSS_VER}'>{extra_head}{j}
</head>
<body>
"""


# Primary navigation — shared verbatim (markup + order) with the explorer's header.
NAV = [("/#about", "About", "about"),
       ("/#wallets", "Wallets", "wallets"),
       ("/#node", "Run a node", "node"),
       ("/#hf2", "hf2", "hf2"),
       (URL_DEV, "Developers", "developers"),
       (URL_STORY, "Story", "story"),
       (URL_PRESS, "Press", "press"),
       (GITHUB, "GitHub", "github")]


def _abs(href, base):
    return base + href if base and href.startswith("/") else href


def header_html(active="", base="", sub=""):
    """The site header. base='https://bismuth.cz' makes every link absolute (the explorer embeds it)."""
    links = []
    for href, label, key in NAV:
        href = _abs(href, base)
        cur = " aria-current='page'" if key == active else ""
        ext = " class='ext' rel='noopener'" if href.startswith("http") and not href.startswith(BASE) else ""
        links.append(f"<a href='{href}'{cur}{ext}>{label}</a>")
    links_html = "".join(links)
    cur = " aria-current='page'" if active == "explorer" else ""
    cta = f"<a class='cta' href='{EXPLORER}'{cur}>Explorer</a>"
    subhtml = f"<span class='sub'>{e(sub)}</span>" if sub else ""
    return (f"  <a class='skip' href='#content'>Skip to content</a>\n"
            f"  <header class='site-head'><div class='wrap'>\n"
            f"    <a class='brand' href='{base or '/'}' aria-label='Bismuth home'><img src='/favicon.svg' alt='' width='22' height='33'>Bismuth{subhtml}</a>\n"
            f"    <nav class='nav' aria-label='Primary'>{links_html}{cta}</nav>\n"
            f"    <details class='menu'><summary aria-label='Menu'>{icon('menu')}</summary>"
            f"<div class='panel'>{links_html}<a href='{EXPLORER}'>Explorer</a></div></details>\n"
            f"  </div></header>\n")


def nav(active=""):
    return header_html(active) + "  <main id='content'>\n"


FOOT_COLS = [
    ("Bismuth", [("/#about", "About"), ("/#wallets", "Wallets"), ("/#node", "Run a node"),
                 ("/#hf2", "The hf2 upgrade"), (URL_STORY, "The 10-year story"), (URL_PRESS, "Press archive")]),
    ("Network", [(EXPLORER, "Block explorer"), (EXPLORER + "#/stats", "Network stats"),
                 (EXPLORER + "#/nodes", "Nodes"), (URL_DEV, "Developers"), (EXPLORER + "#/api", "REST API")]),
    ("Community", [(GITHUB, "GitHub"), ("https://bismuthcoin.org/", "bismuthcoin.org"),
                   ("https://discord.com/invite/DsEuMQ3", "Discord"), ("https://t.me/cryptobismuth", "Telegram"),
                   ("https://bitcointalk.org/index.php?topic=1896497.0", "Bitcointalk")]),
]


def footer_html(base=""):
    """The site footer — also embedded in the explorer by build_pages.build_explorer (base = absolute site URL)."""
    cols = "".join(
        "<div><h4>%s</h4><ul>%s</ul></div>" % (e(t), "".join("<li><a href='%s'>%s</a></li>" % (e(_abs(h, base)), e(l)) for h, l in items))
        for t, items in FOOT_COLS)
    year = datetime.date.today().year
    return ("  <footer class='site-foot'><div class='wrap'>\n"
            f"    <div class='cols'><div class='about'><a class='brand' href='{base or '/'}'><img src='/favicon.svg' alt='' width='22' height='33'>Bismuth</a>"
            "<p>A fair-launched, from-scratch Python blockchain. No ICO, no premine. Mainnet since 1&nbsp;May&nbsp;2017.</p></div>"
            f"{cols}</div>\n"
            f"    <div class='base'><span>&copy; 2017&ndash;{year} Bismuth contributors &middot; open source</span>"
            "<span>Built without trackers, cookies or third-party requests.</span></div>\n"
            "  </div></footer>\n")


def footer():
    return "  </main>\n" + footer_html() + "</body>\n</html>\n"


def dlbuttons(items):
    """Unified file-download button group. items = [(href,label,...), ...] — one look site-wide."""
    out = ["<div class='actions'>"]
    for item in items:
        href, label = item[0], item[1]
        out.append(f"<a href='{e(href)}' class='btn btn-quiet btn-sm'>{icon('download')}{e(label)}</a>")
    out.append("</div>")
    return "".join(out)


# ------------------------------------------------------------------ link maintenance ----
# Outbound links verified 2026-12-11 (scripted fetch + real browser + Steem API for Cloudflare-blocked posts).
# Dead originals point at a Wayback Machine capture taken while the page was still live; None = no usable
# copy, so the link is dropped and its text kept. bismuthplatform.com was taken over by an unrelated site:
# it is ONLY ever linked through a pre-takeover (2021) capture. Applied to every generated page in write().
WB = "https://web.archive.org/web/"
LINK_FIXES = {
    "dragginator.com/cup.php": WB + "20180805154347/http://dragginator.com:80/cup.php",
    "dragginator.com": WB + "20240527120234/https://dragginator.com/",
    "cryptooico.com": WB + "20211202033611/https://cryptooico.com/",
    "altcointradershandbook.com/coin-report-bismuth": WB + "20241113061953/https://www.altcointradershandbook.com/coin-report-bismuth/",
    "hypernodes.bismuth.live/?p=1086": WB + "20240424054203/https://hypernodes.bismuth.live/?p=1086",
    "hypernodes.bismuth.live/?p=1110": WB + "20240616132642/https://hypernodes.bismuth.live/?p=1110",
    "hypernodes.bismuth.live/?page_id=21": WB + "20240616121327/https://hypernodes.bismuth.live/?page_id=21",
    "bismuthplatform.com": WB + "20210616132544/https://bismuthplatform.com/",
    "bismuthplatform.com/whitepaper.pdf": WB + "20210920163930/https://bismuthplatform.com/whitepaper.pdf",
    "cryptoshib.com/bismuth-dapp-building-platform": WB + "20241216232625/https://cryptoshib.com/bismuth-dapp-building-platform/",
    "info.uniswap.org/pair/0x7ec5b4473e5bc8815dab476025b3534765f691ca": WB + "20201113105848/https://info.uniswap.org/pair/0x7ec5b4473e5bc8815dab476025b3534765f691ca",
    "discordapp.com/invite/4tb3pyj": "https://discord.com/invite/4tB3pYJ",
    "twitter.com/bismuthplatform": "https://x.com/bismuthplatform",
    "github.com/hclivess/bismuth/blob/master/bismuth-supply.md": "https://github.com/hclivess/Bismuth/blob/main/bismuth-supply.md",
    # gone, no useful capture: suspended / deleted / delisted / defunct
    "medium.com/@thant11/bismuth-project-review-fdaa4976bd33": None,
    "medium.com/@altcointhoreau/3-promising-altcoins-to-invest-in-for-2018-a-thoreau-analysis-f6cc95cd83": None,
    "facebook.com/bismuthplatform": None,
    "twitter.com/bismuth_cz": None,
    "coingecko.com/en/coins/bismuth": None,
    "tradesatoshi.com": None,
    "qtrade.io": None,
    "gitlab.io": None,
}


def _norm(u):
    u = re.sub(r"^https?://", "", u.strip(), flags=re.I)
    host, _, rest = u.partition("/")
    host = host.lower().removeprefix("www.").split(":")[0]
    key = host + ("/" + rest if rest else "")
    return key.rstrip("/").lower()


_ANCHOR = re.compile(r"<a(\s[^>]*?)href=(['\"])(.*?)\2([^>]*)>(.*?)</a>", re.S)


def fix_links(page):
    """Rewrite or drop dead outbound links (see LINK_FIXES)."""
    def sub(m):
        pre, q, href, post, text = m.groups()
        key = _norm(_h.unescape(href))
        if not href.lower().startswith("http") or key not in LINK_FIXES:
            return m.group(0)
        new = LINK_FIXES[key]
        if new is None:
            return text                                         # keep the text, drop the dead link
        if new.startswith(WB):
            post = " title='Archived copy (the original is offline)'" + post
        return "<a%shref=%s%s%s%s>%s</a>" % (pre, q, e(new), q, post, text)
    return _ANCHOR.sub(sub, page)


def write(relpath, content, priority="0.6"):
    path = OUT + "/" + relpath
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w", encoding="utf-8").write(fix_links(content))
    PAGES.append((relpath, priority))


# ----------------------------------------------------------------- coverage md parsing ----
def parse_md(path):
    raw = open(path, encoding="utf-8").read()
    meta, body = {}, raw
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw, re.S)
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip().strip("\"'")
        body = m.group(2)
    return meta, body


MD_EXTRAS = ["cuddled-lists", "tables", "smarty-pants", "break-on-newline", "code-friendly", "header-ids"]
_URL = re.compile(r"(?<![\w/@.])((?:https?://)?(?:[a-z0-9-]+\.)+(?:org|com|io|net|live|cz|im|gov|edu|no|me|social|co|link)(?:/[^\s<>;,)\]]*[^\s<>;,.)\]])?/?)(?![\w.-]*@)(?=[\s<;,.)\]]|$)", re.I)


def _autolink(html):
    """Turn bare URLs in text (not inside tags or existing links) into links."""
    out, depth = [], 0
    for part in re.split(r"(<[^>]+>)", html):
        if part.startswith("<"):
            if re.match(r"<a[\s>]", part, re.I): depth += 1
            elif re.match(r"</a>", part, re.I): depth = max(0, depth - 1)
            out.append(part)
        elif depth or part.strip() == "":
            out.append(part)
        else:
            out.append(_URL.sub(lambda m: "<a href='%s' rel='noopener'>%s</a>" % (
                m.group(1) if m.group(1).lower().startswith("http") else "https://" + m.group(1), m.group(1)), part))
    return "".join(out)


def md_html(text):
    """Markdown -> HTML for long-form pages: underscores in URLs stay literal, headings get ids, bare URLs link."""
    return _autolink(markdown2.markdown(text, extras=MD_EXTRAS))


def toc(body_html):
    """[(id, text)] for every h2 in rendered markdown."""
    return [(i, re.sub(r"<[^>]+>", "", t)) for i, t in re.findall(r"<h2 id=\"([^\"]+)\">(.*?)</h2>", body_html)]


def toc_html(items):
    lis = "".join("<li><a href='#%s'>%s</a></li>" % (e(i), t) for i, t in items)
    return ("<aside class='rail' aria-label='Contents'><h4>Contents</h4><ol class='toc'>%s</ol></aside>" % lis,
            "<details class='toc-m'><summary>Contents</summary><ol class='toc'>%s</ol></details>" % lis)


# highlights the section being read in the sticky contents rail
SCROLLSPY_JS = """<script>
(function(){var l=[].slice.call(document.querySelectorAll('.rail .toc a'));if(!l.length||!('IntersectionObserver' in window))return;
var m={};l.forEach(function(a){m[a.getAttribute('href').slice(1)]=a});
var o=new IntersectionObserver(function(es){es.forEach(function(x){if(x.isIntersecting){l.forEach(function(a){a.classList.remove('on')});
var a=m[x.target.id];if(a)a.classList.add('on')}})},{rootMargin:'-80px 0px -70% 0px'});
Object.keys(m).forEach(function(id){var h=document.getElementById(id);if(h)o.observe(h)});})();
</script>"""


def coverage_articles():
    """slug -> (meta, body_html) for every cleaned article on disk."""
    arts = {}
    for p in sorted(glob.glob(COVERAGE_MD + "/*.md")):
        slug = os.path.splitext(os.path.basename(p))[0]
        meta, body = parse_md(p)
        arts[slug] = (meta, md_html(body))
    return arts


if __name__ == "__main__":
    import build_pages  # noqa: F401  (building happens on import)
