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
                 (URL_STORY, "The 10-year story"), (URL_PRESS, "Press archive")]),
    ("Network", [(EXPLORER, "Block explorer"), (EXPLORER + "#/stats", "Network stats"),
                 (EXPLORER + "#/nodes", "Nodes"), (EXPLORER + "#/api", "REST API")]),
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


def write(relpath, content, priority="0.6"):
    path = OUT + "/" + relpath
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w", encoding="utf-8").write(content)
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
