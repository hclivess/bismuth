# bismuth.cz site builder

Static builder for bismuth.cz **and** the chrome of explorer.bismuth.cz. One design system:
`web/site/assets/site.css` (framework-free, system fonts, inline SVG icons, no third-party requests),
shared verbatim by the site and the explorer.

- `build_site.py` — template helpers: SEO head, header/nav, footer, icons, download buttons, coverage-md parsing.
- `build_pages.py` — renders index, the 10-year story, the press catalog, `coverage/*` articles, sitemap.xml,
  robots.txt, and stamps the shared header/footer/stylesheet into `web/explorer/index.html` (between its
  `<!--SITE:...-->` markers, in place).
- `gen_catalog.py` — press catalog data + md/bbcode output.

Sources: `web/site/*.md`, `web/site/coverage/*.md`, catalog data in `gen_catalog.py`. Edit these and the
generator — never the generated `*.html` — then rebuild.

Build + deploy (both sites are served by nginx on this host):

```sh
SITE_OUT=/tmp/site_out python3 web/site/_build/build_pages.py
cp -r /tmp/site_out/. /var/www/bismuth.cz/                       # wallets/ and backups/ live only on the server
cp web/explorer/index.html /var/www/explorer.bismuth.cz/
cp web/site/assets/site.css /var/www/explorer.bismuth.cz/assets/
cp web/site/favicon.svg /var/www/explorer.bismuth.cz/
```
