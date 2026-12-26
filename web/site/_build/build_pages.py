# -*- coding: utf-8 -*-
"""Page content for bismuth.cz, built on the build_site template helpers and the shared assets/site.css."""
import sys, os, re, html as _h, json, glob
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_site as S
import gen_catalog as C   # SECTIONS / INTRO / FOOTER / TITLE / SUBTITLE / BYLINE
e = _h.escape

# catalog title -> local archive (cleaned coverage slug, or a backup PDF path)
ARCHIVE = {
    "Cryptointerview with the lead developer of Bismuth": "cryptointerview-tezosevangelist",
    "Bismuth Developer Interview — HCLivess (The First Python Crypto Currency)": "developer-interview-hclivess",
    "Bismuth — the First Python Blockchain (An Interview with Jan)": "first-python-blockchain-blackbeard",
    "teamtalks #32 — bismuth": "teamtalks-32-bismuth",
    "Bismuth Core Developer Interview": "developer-interview-hclivess",
    "The Bismuth Plugin System": "bismuth-plugin-system",
    "Dragginator.com NFT Interview": "dragginator-developer-interview",
    "BisBabble — Aravind": "bisbabble-aravind",
    "BisBabble — Endogen (Telegram bot ‘Bauer’)": "bisbabble-endogen",
    "BisBabble — ShadowCrypto (Pawer bot)": "bisbabble-shadowcrypto",
    "BisBabble — Nyzblossom (wBismuth dev)": "bisbabble-nyzblossom",
    "Bismuth — No ICO, No Premine and First Python Coin!": "no-ico-no-premine-first-python-coin",
    "Crypto Spotlight: Bismuth (BIS)": "crypto-spotlight-bismuth",
    "Bismuth [$BIS] — Valuable project. Hidden gem.": "bis-valuable-project-hidden-gem",
    "Bismuth: A Dapp Building Platform that doesn’t Bite": "dapp-building-platform",
    "Coin Report — Bismuth": "coin-report-7-bismuth",
    "Bismuth (BIS) — A Sleeping Legend that Should be Remembered": "sleeping-legend",
    "Nonlinear Feedback Control and Stability Analysis of a Proof-of-Work Blockchain": "pdf:/backups/MIC-2017-4-1.pdf",
    "Tail Removal Block Validation: Implementation and Analysis": "pdf:/backups/MIC-2018-3-1.pdf",
    "Optimizing Performance of a Blockchain (US 10,880,073)": "pdf:/backups/US10880073.pdf",
}
HAVE = set(os.path.splitext(os.path.basename(p))[0] for p in glob.glob(S.COVERAGE_MD + "/*.md"))
WWW = "/var/www/bismuth.cz"


def archive_link(title):
    """Returns ('page', '/coverage/slug') for a local cleaned article, ('pdf', '/backups/x.pdf') for a
    PDF, or ('', '') when nothing is archived. Coverage pages are extensionless (served via try_files)."""
    a = ARCHIVE.get(title, "")
    if not a:
        return "", ""
    if a.startswith("pdf:"):
        path = a[4:]
        return ("pdf", path) if os.path.exists(WWW + path) else ("", "")
    return ("page", "/coverage/%s" % a) if a in HAVE else ("", "")


# ============================================================ INDEX ====
# Live network panel: polls this host's own node (same-origin /api, proxied by nginx) — two cheap endpoints,
# no ledger scans. Renders "—" placeholders server-side so the page is complete without JS.
NET_JS = """<script>
(function(){
  var $=function(id){return document.getElementById(id)};
  var nf=function(n,d){return Number(n).toLocaleString('en-US',{minimumFractionDigits:d||0,maximumFractionDigits:d||0})};
  var get=function(p){return fetch(p).then(function(r){if(!r.ok)throw 0;return r.json()})};
  var esc=function(x){return String(x).replace(/[&<>'"]/g,function(c){return '&#'+c.charCodeAt(0)+';'})};
  var ago=function(ts){var s=Math.max(0,Date.now()/1000-ts);return s<60?Math.floor(s)+'s':s<3600?Math.floor(s/60)+'m':Math.floor(s/3600)+'h'};
  var top=0,mkt=0;
  function usd(v){return v>=1e6?'$'+nf(v/1e6,2)+'M':v>=1e3?'$'+nf(v/1e3,1)+'k':'$'+nf(v,0)}
  function market(){
    get('/api/stats/market').then(function(m){if(m.status!=='ok'||!m.price_usd)return;
      $('k-price').innerHTML='$'+Number(m.price_usd).toPrecision(3);
      $('k-cap').textContent=usd(m.market_cap_usd);
      $('k-liq').textContent='DEX liquidity '+usd(m.liquidity_usd);}).catch(function(){});
  }
  function blocks(tip){
    if(tip===top)return; var first=!top; top=tip;
    get('/api/headers/range/'+Math.max(1,tip-3)+'/'+tip).then(function(h){
      $('k-blocks').innerHTML=(h.headers||[]).slice().reverse().map(function(b,i){
        return "<li"+(i===0&&!first?" class='new'":"")+"><a href='"+X+"#/block/"+esc(b.block_height)+"'>"+nf(b.block_height)+"</a>"+
          "<span class='h'>"+esc(String(b.block_hash).slice(0,16))+"…</span><span>"+esc(b.txs)+" tx</span>"+
          "<span class='t' data-ts='"+esc(b.timestamp)+"'>"+ago(b.timestamp)+"</span></li>"}).join('');
    }).catch(function(){});
  }
  function tick(){
    Promise.all([get('/api/stats/summary'),get('/api/status').catch(function(){return {}})])
    .then(function(v){var s=v[0];
      $('k-height').textContent=nf(s.height);
      $('k-diff').textContent=nf(s.difficulty,2);
      $('k-time').innerHTML=nf(s.avg_block_time,1)+'<small>s</small>';
      $('k-live').className='live on';$('k-live').lastChild.textContent='Mainnet · live';
      blocks(s.height);
    }).catch(function(){$('k-live').className='live';$('k-live').lastChild.textContent='Mainnet · offline';});
    if(Date.now()-mkt>120000){mkt=Date.now();market();}
    [].forEach.call(document.querySelectorAll('#k-blocks .t'),function(t){t.textContent=ago(+t.getAttribute('data-ts'))});
  }
  var X='""" + S.EXPLORER + r"""';
  tick();setInterval(function(){if(!document.hidden)tick()},15000);
})();
</script>"""

COPY_JS = """<script>
document.querySelectorAll('[data-copy]').forEach(function(b){b.addEventListener('click',function(){
  var t=document.getElementById(b.getAttribute('data-copy')).innerText.split('\\n').filter(function(l){return l&&l.charAt(0)!=='#'}).map(function(l){return l.replace(/^\\$ /,'')}).join('\\n');
  (navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(function(){
    var o=b.lastChild.textContent;b.lastChild.textContent='Copied';setTimeout(function(){b.lastChild.textContent=o},1600)});
})});
</script>"""


def build_index():
    I = S.icon
    desc = ("Bismuth is a fair-launched, from-scratch Python blockchain — no ICO, no premine — on mainnet since "
            "1 May 2017. Wallets, a one-command node installer, the block explorer and a decade of research and press.")
    jsonld = json.dumps({
        "@context": "https://schema.org", "@type": "WebSite", "name": "Bismuth", "url": S.BASE + "/",
        "description": desc,
        "publisher": {"@type": "Organization", "name": "Bismuth Foundation", "url": S.BASE + "/",
                      "logo": S.BASE + "/favicon.svg"},
    })

    # ---- hero ----
    hero = f"""    <div class='wrap'><section class='hero'>
      <div>
        <p class='eyebrow'>Mainnet since 1 May 2017</p>
        <h1>The fair-launched <span class='g'>Python blockchain</span></h1>
        <p class='lead'>Bismuth is an original blockchain written from scratch in Python. <b>No ICO, no premine</b>:
          every coin in circulation was mined. Nearly a decade of uninterrupted mainnet, a peer-reviewed difficulty
          controller, and a codebase anyone can read and run.</p>
        <div class='actions'>
          <a class='btn btn-primary' href='#wallets'>{I('download')}Get a wallet</a>
          <a class='btn btn-secondary' href='{S.EXPLORER}'>Open the explorer{I('arrow')}</a>
        </div>
        <ul class='facts'>
          <li>{I('check')}No ICO</li><li>{I('check')}No premine</li>
          <li>{I('check')}Open source</li><li>{I('check')}Peer-reviewed</li>
        </ul>
      </div>
      <aside class='netpanel' aria-label='Live network status'>
        <div class='top'><span class='live' id='k-live'><i></i><span>Mainnet</span></span><span id='k-liq'>&nbsp;</span></div>
        <div class='kpis'>
          <div class='kpi wide'><div class='k'>Block height</div><div class='v' id='k-height'>—</div></div>
          <div class='kpi'><div class='k'>Difficulty</div><div class='v' id='k-diff'>—</div></div>
          <div class='kpi'><div class='k'>Avg block time</div><div class='v' id='k-time'>—</div></div>
          <div class='kpi'><div class='k'>wBIS price</div><div class='v' id='k-price'>—</div></div>
          <div class='kpi'><div class='k'>Market cap</div><div class='v' id='k-cap'>—</div></div>
        </div>
        <div class='bmini-h'><span>Latest blocks</span><a href='{S.EXPLORER}'>Explorer&nbsp;→</a></div>
        <ol class='bmini' id='k-blocks'><li class='ph'><span>—</span></li><li class='ph'><span>—</span></li><li class='ph'><span>—</span></li><li class='ph'><span>—</span></li></ol>
      </aside>
    </section></div>
"""

    # ---- about ----
    props = [
        ("shield", "Fair launch", "No ICO, no premine, no founder allocation. Every coin was mined, starting from the "
                                  "same genesis block on 1&nbsp;May&nbsp;2017."),
        ("code", "Original Python codebase", "Not a fork. Widely cited as the first blockchain written in Python, "
                                             "and readable end to end."),
        ("layers", "Data on every transaction", "Each transaction carries an <code>operation</code> and an "
                                                "<code>openfield</code>, so applications build directly on the base layer."),
        ("cpu", "Heavy3 proof-of-work", "Memory-hard proof-of-work mined on CPUs and GPUs, steered by a "
                                        "feedback-control difficulty algorithm."),
        ("puzzle", "Lean core, optional plugins", "Tokens, aliases and other features run as optional plugins "
                                                  "over a small consensus core with an LMDB ledger."),
        ("book", "Peer-reviewed", "Consensus and block validation analysed in <em>Modeling, Identification and "
                                  "Control</em> (2017, 2018)."),
    ]
    tiles = "".join(f"<div class='tile'><div class='ico'>{I(ic)}</div><h3>{e(t)}</h3><p>{d}</p></div>"
                    for ic, t, d in props)
    about = f"""    <section class='section' id='about'><div class='wrap'>
      <div class='s-head'><p class='eyebrow'>Protocol</p><h2>Built from first principles</h2>
        <p>An account-based chain with its own consensus, its own proof-of-work and its own codebase,
          designed to be understood, not just used.</p></div>
      <div class='grid g3'>{tiles}</div>
    </div></section>
"""

    # ---- hf2: the protocol upgrade (one fork, activated on chain) ----
    fork_items = [
        ("hash", "Content-addressed transaction IDs", "Every transaction gets one canonical id: a blake2b hash "
                                                       "of its content, replacing the signature-prefix id."),
        ("binary", "Binary serialization", "Native integer amounts and a compact binary encoding for hashing and "
                                           "signing. Public keys are stored once and referenced after that."),
        ("key", "Modern and post-quantum keys", "secp256k1 with recoverable signatures, Ed25519, ML-DSA-65 "
                                                 "(FIPS&nbsp;204) and native M-of-N multisig."),
        ("gauge", "Dynamic fees", "A congestion-responsive base fee: cheap when blocks are light, priced when "
                                  "they are full."),
        ("cpu", "Faster difficulty response", "Every block nudges the difficulty by the time it took, up and down "
                                              "by the same rule, so block times stay steady when hashrate moves."),
        ("pickaxe", "Heavy3 on blake2b", "The memory-hard Heavy3 proof-of-work keeps its 1&nbsp;GB anneal; "
                                         "the inner hash moves from SHA-224 to blake2b."),
        ("clock", "Coinbase maturity", "Block rewards become spendable 100 blocks deep, so a chain "
                                       "reorganization cannot strand coins that were already spent."),
        ("shield", "Proof-of-work coinbase", "The reward transaction is authorized by the block's work, not a "
                                             "signature, and carries the miner's nonce in its freed fields."),
    ]
    fork_tiles = "".join(f"<div class='tile sm'><div class='ico'>{I(ic)}</div><h3>{e(t)}</h3><p>{d}</p></div>"
                         for ic, t, d in fork_items)
    shipped = [("LMDB ledger", "one environment, atomic commit and rollback"),
               ("REST API", "JSON over HTTP on every node, port 5659"),
               ("Measured fork resolution", "fetch the competing branch first, then reorg once"),
               ("Tor onion routing", "optional, installed with <code>--tor</code>"),
               ("JSON-RPC adapters", "Bitcoin- and Ethereum-style endpoints for integrators"),
               ("TOML configuration", "one typed config file, migrated automatically")]
    shipped_html = "".join(f"<li>{I('check')}<div>{t} <span>— {d}</span></div></li>" for t, d in shipped)
    hf2 = f"""    <section class='section' id='hf2'><div class='wrap'>
      <div class='s-head'><p class='eyebrow'>Protocol upgrade</p><h2>hf2: one upgrade, activated by the chain</h2>
        <p>Every consensus change ships in a single hard fork. Miners signal readiness in their blocks, and every
          node computes the same activation height from the same chain: no flag day, no off-chain vote.</p></div>
      <ol class='steps'>
        <li><b>1</b><div><h3>Signal</h3><p>Upgraded miners mark each block they mine as ready.</p></div></li>
        <li><b>2</b><div><h3>Lock in</h3><p>1,000 consecutive signalling blocks lock the upgrade in.</p></div></li>
        <li><b>3</b><div><h3>Activate</h3><p>The new rules start at the next 1,000-block boundary after a safety margin.</p></div></li>
      </ol>
      <div class='grid g4'>{fork_tiles}</div>
      <div class='shipped'>
        <div><h3>Already live in v4.7</h3><p>Node-side upgrades that need no fork: they produce and accept the same chain.</p>
          <div class='actions'><a class='btn btn-secondary btn-sm' href='{S.GITHUB}/blob/main/doc/18-hardfork-hf2.md'>{I('book')}hf2 specification</a>
          <a class='btn btn-quiet btn-sm' href='{S.GITHUB}/blob/main/doc/20-post-quantum.md'>Post-quantum design{I('ext')}</a></div></div>
        <ul class='checks'>{shipped_html}</ul>
      </div>
    </div></section>
"""

    # ---- wallets (hosted locally on bismuth.cz; mirrored from the official release builds) ----
    def wrow(name, chip, blurb, src, buttons):
        c = f"<span class='chip {chip[1]}'>{e(chip[0])}</span>" if chip else ""
        srcl = f"<div class='src'>{src}</div>" if src else ""
        return (f"<div class='row-item'><div><h3>{e(name)}{c}</h3><p>{blurb}</p>{srcl}</div>"
                f"<div class='actions'>{buttons}</div></div>")

    def dl(href, label):
        return f"<a class='btn btn-secondary btn-sm' href='{e(href)}'>{I('download')}{e(label)}</a>"

    def ext(href, label):
        return f"<a class='btn btn-quiet btn-sm' href='{e(href)}' rel='noopener'>{e(label)}{I('ext')}</a>"
    wallets = "".join([
        wrow("Tornado Wallet", ("Recommended", "accent"),
             "Full desktop wallet with HD accounts, tokens and aliases. Version 0.1.48.",
             "Source: <a href='https://github.com/bismuthfoundation/TornadoWallet'>bismuthfoundation/TornadoWallet</a>",
             dl("/wallets/TornadoBismuthWallet-0.1.48-setup.exe", "Windows")
             + dl("/wallets/Tornado.Bismuth.Wallet.dmg", "macOS")
             + dl("/wallets/TornadoBismuthWallet-x86_64.AppImage", "Linux")),
        wrow("Tk Wallet", ("Lightweight", ""), "The classic compact wallet: small, simple, battle-tested. Version 0.9.4.",
             "Source: <a href='https://github.com/bismuthfoundation/tk-wallet'>bismuthfoundation/tk-wallet</a>",
             dl("/wallets/Bismuth_wallet.exe", "Windows")),
        wrow("myBismuth", ("Web & Android", ""), "Non-custodial wallet in your browser, installable as an app. "
             "Your 24-word mnemonic never leaves the device.", "",
             ext("https://mybismuth.com/", "Open wallet")),
        wrow("Paper Wallet", ("Cold storage", ""), "Generate an offline key pair in your browser. Air-gapped; "
             "nothing is sent anywhere.", "", ext("https://github.com/AngainorDev/BIS-Paper", "GitHub")),
        wrow("Wallet servers", None, "Connect a light wallet to your own node, or to one of the public wallet servers.",
             "", ext("https://bismuth.im/wservers", "Server list")),
    ])
    wallets_section = f"""    <section class='section' id='wallets'><div class='wrap'>
      <div class='s-head row-between'><div><p class='eyebrow'>Wallets</p><h2>Hold and send BIS</h2>
        <p>Official builds, served directly from bismuth.cz. No third-party redirects.</p></div>
        <a class='btn btn-quiet btn-sm' href='/wallets/SHA256SUMS.txt'>{I('file')}SHA256SUMS</a></div>
      <div class='list'>{wallets}</div>
      <p class='note'>{I('shield')}Verify every download against the published SHA-256 checksums before running it.</p>
    </div></section>
"""

    # ---- run a node ----
    node = f"""    <section class='section' id='node'><div class='wrap split'>
      <div>
        <div class='s-head' style='margin-bottom:28px'><p class='eyebrow'>Run a node</p><h2>One command to a synced node</h2>
          <p>The installer sets up everything a mainnet node needs and leaves a service that starts on boot.</p></div>
        <ul class='checks'>
          <li>{I('check')}<div>Installs every dependency <span>— including the signature libraries mainnet needs</span></div></li>
          <li>{I('check')}<div>Registers the <code>bismuth-node</code> systemd service <span>— starts on boot</span></div></li>
          <li>{I('check')}<div>Bootstraps the ledger from a peer <span>— tip-hash verified, so it starts near the chain tip</span></div></li>
          <li>{I('check')}<div>REST API on port 5659 <span>— the same API this site and the explorer use</span></div></li>
        </ul>
        <div class='actions'>
          <a class='btn btn-secondary btn-sm' href='https://github.com/hclivess/bismuth/releases/latest'>{I('download')}Windows, Linux, macOS</a>
          <a class='btn btn-secondary btn-sm' href='{S.GITHUB}/blob/main/doc/11-configuration.md'>{I('book')}Configuration reference</a>
          <a class='btn btn-quiet btn-sm' href='{S.GITHUB}'>Source on GitHub{I('ext')}</a>
        </div>
      </div>
      <div>
        <div class='term'>
          <div class='bar'><i></i><i></i><i></i><span>bash — Linux</span>
            <button class='copy' type='button' data-copy='cmd'>{I('copy')}<span>Copy</span></button></div>
          <pre id='cmd'><span class='p'>$ </span>git clone {S.GITHUB}
<span class='p'>$ </span>cd Bismuth
<span class='p'>$ </span>sudo ./install_node.sh
<span class='c'># check on it</span>
<span class='p'>$ </span>systemctl status bismuth-node</pre>
        </div>
        <div class='opts'>
          <div><code>--tor</code><span>Also install Tor for private onion routing</span></div>
          <div><code>--regnet</code><span>A local regtest node for development</span></div>
          <div><code>--no-start</code><span>Install without starting the service</span></div>
          <div><code>--restart</code><span>Restart a running node after an update</span></div>
        </div>
      </div>
    </div></section>
"""

    # ---- research & press ----
    featured = ["developer-interview-hclivess", "teamtalks-32-bismuth", "first-python-blockchain-blackbeard",
                "sleeping-legend"]
    arts = S.coverage_articles()
    fcards = []
    for slug in featured:
        if slug in arts:
            m = arts[slug][0]
            meta = " · ".join(x for x in (e(m.get("source", "")), e(m.get("date", ""))) if x)
            fcards.append(f"<a class='tile' href='/coverage/{slug}'><p class='meta'>{meta}</p>"
                          f"<h3>{e(m.get('title', slug))}</h3><span class='more'>Read{I('arrow')}</span></a>")
    research = f"""    <section class='section' id='research'><div class='wrap'>
      <div class='s-head row-between'><div><p class='eyebrow'>Research &amp; press</p><h2>A decade on mainnet</h2>
        <p>The architecture, the papers and the people, with link-rot-proof copies of every piece archived here.</p></div>
        <a class='btn btn-secondary btn-sm' href='{S.URL_PRESS}'>Full press archive{I('arrow')}</a></div>
      <div class='tile feature' style='margin-bottom:16px'>
        <div class='body'>
          <p class='eyebrow' style='margin-bottom:10px'>Retrospective</p>
          <h3>10 Years of Bismuth</h3>
          <p style='margin-bottom:22px'>A cited account of the project's architectural firsts from 2017 to 2026:
            separating data from meaning, an early plugin ecosystem and NFTs, on-chain sensor data before
            &ldquo;DePIN&rdquo; had a name, and a peer-reviewed proof-of-work difficulty controller.</p>
          <div class='actions'><a class='btn btn-primary btn-sm' href='{S.URL_STORY}'>Read the story{I('arrow')}</a>
            {S.dlbuttons([('/10-years-of-bismuth.pdf', 'PDF'), ('/10-years-of-bismuth.md', 'Markdown')])}</div>
        </div>
        <div class='art'><ol class='timeline'>
          <li><b>2017</b>Mainnet launch, no ICO or premine</li>
          <li><b>2017</b>Difficulty control paper, MIC journal</li>
          <li><b>2018</b>Tail-removal block validation, MIC</li>
          <li><b>2019</b>Plugin ecosystem, tokens and NFTs</li>
          <li><b>2026</b>v4.7: LMDB ledger, REST API</li>
        </ol></div>
      </div>
      <div class='grid g4'>{''.join(fcards)}</div>
    </div></section>
"""

    # ---- ecosystem directory ----
    def col(title, items):
        lis = "".join("<li><a href='%s'%s>%s</a>%s</li>"
                      % (e(u), "" if u.startswith("/") else " rel='noopener'", e(lbl),
                         ("<span>%s</span>" % d) if d else "") for lbl, u, d in items)
        return f"<div><h3>{e(title)}</h3><ul>{lis}</ul></div>"
    eco = "".join([
        col("Explorers", [("explorer.bismuth.cz", S.EXPLORER, "official"),
                          ("bismuth.im", "https://bismuth.im/", "community"),
                          ("Wallet servers", "https://bismuth.im/wservers", "live list")]),
        col("Mining", [("Solo mining", S.GITHUB + "/blob/main/doc/21-mining.md", "built-in miner"),
                       ("Pool mining", S.GITHUB + "/blob/main/doc/39-pool-mining.md", "guide"),
                       ("GPU miners", S.GITHUB + "/tree/main/gpuminer", "CUDA / OpenCL"),
                       ("kbkminer", "https://github.com/bismuthfoundation/kbkminer", "open source"),
                       ("Difficulty chart", "https://bismuth.im/diff_chart", "")]),
        col("Developers", [("Developer guide", S.URL_DEV, "start here"),
                           ("REST API", S.EXPLORER + "#/api", "reference"),
                           ("bismuth.im API", "https://bismuth.im/apihelp", "explorer API"),
                           ("Configuration", S.GITHUB + "/blob/main/doc/11-configuration.md", ""),
                           ("Plugins", "https://github.com/bismuthfoundation/BismuthPlugins", "")]),
        col("Trading", [("wBIS / ETH", "https://app.uniswap.org/explore/pools/ethereum/0xF4F82f8d84C529987201609cecee8ab136A50c8c", "Uniswap"),
                        ("wBIS / BNB", "https://pancakeswap.finance/info/v2/pairs/0x731b8244f818fd488d9dc516edd976a96459ae59", "PancakeSwap"),
                        ("wBIS contract (Ethereum)", "https://etherscan.io/token/0xf5cB350b40726B5BcF170d12e162B6193b291B41", ""),
                        ("wBIS contract (BNB Chain)", "https://bscscan.com/token/0x56672ecb506301b1E32ED28552797037c54D36A9", ""),
                        ("BIS price", "https://www.livecoinwatch.com/price/Bismuth-BIS", "LiveCoinWatch")]),
        col("Community", [("Discord", "https://discord.com/invite/DsEuMQ3", ""),
                          ("Telegram", "https://t.me/cryptobismuth", ""),
                          ("Reddit", "https://www.reddit.com/r/cryptobismuth/", ""),
                          ("Mastodon", "https://mstdn.social/@bis", ""),
                          ("Bitcointalk", "https://bitcointalk.org/index.php?topic=1896497.0", "since 2017")]),
        col("Project", [("bismuthcoin.org", "https://bismuthcoin.org/", "docs"),
                        ("Whitepaper", "https://bismuthcoin.org/docs/papers/whitepaper/", ""),
                        ("GitHub", S.GITHUB, "source"),
                        ("Linktree", "https://linktr.ee/bismuthcoin", "")]),
    ])
    ecosystem = f"""    <section class='section' id='ecosystem'><div class='wrap'>
      <div class='s-head'><p class='eyebrow'>Ecosystem</p><h2>Around the network</h2>
        <p>Explorers, mining, developer tools, markets and the community that keeps Bismuth running.</p></div>
      <div class='dir'>{eco}</div>
    </div></section>
"""

    body = S.nav("home") + hero + about + hf2 + wallets_section + node + research + ecosystem + S.footer()
    body = body.replace("</body>", NET_JS + "\n" + COPY_JS + "\n</body>")
    S.write("index.html", S.head("Bismuth — the fair-launched Python blockchain", desc, S.BASE + "/",
                                 "website", jsonld) + body, "1.0")


# ============================================================ DEVELOPERS ====
TX_FIELDS = [
    ("timestamp", "Unix time with two decimals, set by the sender."),
    ("address", "Sender address: a hash of the sender's public key."),
    ("recipient", "Recipient address."),
    ("amount", "BIS, eight decimals."),
    ("signature", "The sender's signature over the transaction content."),
    ("public_key", "The sender's public key (after hf2, sent once and referenced from then on)."),
    ("operation", "A short command string that applications key on, e.g. <code>token:transfer</code>."),
    ("openfield", "Free-form data attached to the transaction: the payload an operation acts on."),
]


def build_developers():
    I = S.icon
    G = S.GITHUB + "/blob/main/doc/"
    canon = S.BASE + S.URL_DEV
    desc = ("Build on Bismuth: the REST API every node serves, Bitcoin- and Ethereum-style JSON-RPC adapters, "
            "the transaction format, plugins, mining and the hf2 protocol specification.")
    jsonld = json.dumps({"@context": "https://schema.org", "@type": "TechArticle", "headline": "Build on Bismuth",
                         "description": desc, "url": canon,
                         "isPartOf": {"@type": "WebSite", "name": "Bismuth", "url": S.BASE + "/"}})
    phead = (f"    <div class='wrap'><header class='phead'><div class='in'><nav class='crumbs' aria-label='Breadcrumb'>"
             f"<a href='/'>Home</a><span>/</span><span>Developers</span></nav>"
             f"<h1>Build on Bismuth</h1>"
             f"<p class='lead'>Every node serves a JSON REST API. Transactions carry an <code>operation</code> and an "
             f"<code>openfield</code>, so applications read and write the base layer directly. The node is Python "
             f"from end to end, and every rule is in code you can read.</p>"
             f"<div class='actions'><a class='btn btn-primary btn-sm' href='{S.EXPLORER}#/api'>{I('api')}API reference</a>"
             f"<a class='btn btn-secondary btn-sm' href='{S.GITHUB}'>{I('git')}Source on GitHub</a>"
             f"<a class='btn btn-quiet btn-sm' href='{G}README.md'>{I('book')}All documentation</a></div>"
             f"</div></header>\n")

    guides = [
        ("api", "REST API", "Blocks, transactions, balances, mempool, supply and network stats as JSON. "
                            "Compressed on request; read-only unless the operator enables writes.", G + "15-rest-api.md"),
        ("terminal", "Run a node", "The one-command installer, the systemd service, ports and every "
                                   "<code>config.toml</code> option.", G + "11-configuration.md"),
        ("pickaxe", "Mining", "Solo mining with the built-in miner, pool mining, and the CUDA / OpenCL GPU miners.",
         G + "21-mining.md"),
        ("key", "Keys and wallets", "Address formats, signature schemes, HD wallets from a BIP39 mnemonic, and "
                                    "M-of-N multisig.", G + "09-crypto-wallets-keys.md"),
        ("plug", "Plugins", "Hook into the node's block lifecycle and wire protocol with your own store, without "
                            "touching consensus.", G + "27-plugins.md"),
        ("layers", "hf2 specification", "Content txids, binary serialization, post-quantum signatures, dynamic fees "
                                       "and how the fork activates.", G + "18-hardfork-hf2.md"),
    ]
    gtiles = "".join(f"<a class='tile' href='{u}' rel='noopener'><div class='ico'>{I(ic)}</div><h3>{e(t)}</h3><p>{d}</p>"
                     f"<span class='more'>Read{I('arrow')}</span></a>" for ic, t, d, u in guides)

    curl = (f"<span class='p'>$ </span>API={S.BASE}/api\n"
            f"<span class='p'>$ </span>ADDR=&lt;address&gt;\n\n"
            f"<span class='c'># node status: height, difficulty, peers</span>\n"
            f"<span class='p'>$ </span>curl $API/status\n\n"
            f"<span class='c'># a block, by height or by hash</span>\n"
            f"<span class='p'>$ </span>curl $API/block/height/1000000\n\n"
            f"<span class='c'># an address: balance and latest transactions</span>\n"
            f"<span class='p'>$ </span>curl $API/balance/$ADDR\n"
            f"<span class='p'>$ </span>curl \"$API/address/$ADDR/transactions?limit=20\"\n\n"
            f"<span class='c'># supply, and the on-chain wBIS market</span>\n"
            f"<span class='p'>$ </span>curl $API/supply\n"
            f"<span class='p'>$ </span>curl $API/stats/market")
    rows = "".join(f"<tr><td><code>{n}</code></td><td>{d}</td></tr>" for n, d in TX_FIELDS)
    post = ("<span class='c'># the eight fields, in order</span>\n"
            "<span class='p'>$ </span>curl -X POST localhost:5659/api/transaction \\\n"
            "  -H 'Content-Type: application/json' -d '{\n"
            "  \"transaction\": [\n"
            "    \"1798025520.00\", \"&lt;address&gt;\",\n"
            "    \"&lt;recipient&gt;\", \"1.00000000\",\n"
            "    \"&lt;signature&gt;\", \"&lt;public_key&gt;\",\n"
            "    \"\", \"\"\n"
            "  ]}'")
    body = f"""    <div class='page'>
      <section class='dev-block'><div class='s-head'><p class='eyebrow'>Guides</p><h2>Where to start</h2></div>
        <div class='grid g3'>{gtiles}</div></section>

      <section class='dev-block split'>
        <div><div class='s-head'><p class='eyebrow'>Read the chain</p><h2>One HTTP call away</h2>
          <p>The same API this site and the explorer use. Point it at your own node on port 5659, or try it
            against this one.</p></div>
          <ul class='checks'>
            <li>{I('check')}<div>JSON everywhere <span>— gzip or brotli when the client asks for it</span></div></li>
            <li>{I('check')}<div>Headers-first range reads <span>— for indexers and light clients</span></div></li>
            <li>{I('check')}<div>Bitcoin- and Ethereum-style JSON-RPC <span>— opt-in adapters for existing tooling</span></div></li>
          </ul></div>
        <div class='term'><div class='bar'><i></i><i></i><i></i><span>bash</span>
          <button class='copy' type='button' data-copy='curl'>{I('copy')}<span>Copy</span></button></div>
          <pre id='curl'>{curl}</pre></div>
      </section>

      <section class='dev-block split'>
        <div><div class='s-head'><p class='eyebrow'>Transaction format</p><h2>Eight fields, nothing hidden</h2>
          <p>A Bismuth transaction is a flat tuple. <code>operation</code> and <code>openfield</code> are what make
            it programmable: tokens, aliases and application data all ride in them, interpreted by plugins and
            apps rather than by consensus.</p></div>
          <div class='term'><div class='bar'><i></i><i></i><i></i><span>submit — needs rest_api_write = true</span></div>
            <pre>{post}</pre></div></div>
        <table class='fields'><thead><tr><th>Field</th><th>Meaning</th></tr></thead><tbody>{rows}</tbody></table>
      </section>
    </div></div>
"""
    out = S.nav("developers") + phead + body + S.footer()
    out = out.replace("</body>", COPY_JS + "\n</body>")
    S.write("developers.html", S.head("Developers — Bismuth", desc, canon, "article", jsonld) + out, "0.8")


# ============================================================ 10 YEARS ====
def build_10years():
    raw = open(S.SITE_MD + "/10-years-of-bismuth.md", encoding="utf-8").read().split("\n")
    title = subtitle = byline = ""; start = 0
    for i, ln in enumerate(raw):
        s = ln.strip()
        if s.startswith("# ") and not title: title = s[2:].strip()
        elif s.startswith("### ") and not subtitle: subtitle = s[4:].strip()
        elif s.startswith("*") and s.endswith("*") and not byline and title: byline = s.strip("*").strip()
        elif s == "---": start = i + 1; break
    body_html = S.md_html("\n".join(raw[start:]))
    desc = ("A cited 10-year retrospective on Bismuth's architectural firsts (2017–2026): modular data/meaning "
            "layering, plugins & NFTs, on-chain sensor data before DePIN, and a peer-reviewed PoW difficulty controller.")
    canon = S.BASE + S.URL_STORY
    jsonld = json.dumps({"@context": "https://schema.org", "@type": "Article", "headline": title,
                         "description": desc, "author": {"@type": "Organization", "name": "Bismuth Foundation"},
                         "publisher": {"@type": "Organization", "name": "Bismuth Foundation"},
                         "mainEntityOfPage": canon, "datePublished": "2026-06-01"})
    dl = S.dlbuttons([("/10-years-of-bismuth.pdf", "PDF"), ("/10-years-of-bismuth.md", "Markdown"),
                      ("/10-years-of-bismuth.bbcode.txt", "BitcoinTalk")])
    rail, toc_m = S.toc_html(S.toc(body_html))
    phead = (f"    <div class='wrap'><header class='phead'><div class='in'><nav class='crumbs' aria-label='Breadcrumb'>"
             f"<a href='/'>Home</a><span>/</span><span>Story</span></nav><h1>{e(title)}</h1>"
             f"<p class='lead'>{e(subtitle)}</p><p class='meta'>{e(byline)}</p>{dl}</div></header>\n")
    body = (S.nav("story") + phead + f"    <div class='page doc'>{rail}<article class='prose'>{toc_m}\n"
            + body_html + "\n    </article></div></div>\n" + S.footer())
    body = body.replace("</body>", S.SCROLLSPY_JS + "\n</body>")
    S.write("10-years-of-bismuth.html", S.head(title + " — Bismuth", desc, canon, "article", jsonld) + body, "0.9")


# ============================================================ PRESS CATALOG ====
TYPE_LABEL = {"PRIMARY": ("Interview", ""), "PRIMARY / SPS": ("Interview", ""), "SPS": ("Article", ""),
              "PEER-REVIEW": ("Peer-reviewed", "accent"), "PATENT": ("Patent", "accent")}


def _clean_section(t):
    t = t.split(". ", 1)[1] if t[:1].isdigit() and ". " in t else t
    return t.split(" (")[0]


def build_catalog():
    canon = S.BASE + S.URL_PRESS
    desc = ("Interviews, profiles, reviews and peer-reviewed papers about the Bismuth blockchain (BIS), 2017–2024, "
            "with archived copies of each source.")
    jsonld = json.dumps({"@context": "https://schema.org", "@type": "CollectionPage", "name": C.TITLE,
                         "description": desc, "url": canon,
                         "isPartOf": {"@type": "WebSite", "name": "Bismuth", "url": S.BASE + "/"}})
    dl = S.dlbuttons([("/Bismuth_Interview_Catalog.pdf", "PDF"),
                      ("/Bismuth_Interview_Catalog.md", "Markdown"),
                      ("/Bismuth_Interview_Catalog.bbcode.txt", "BitcoinTalk")])
    total = sum(len(x[2]) for x in C.SECTIONS)
    phead = ("    <div class='wrap'><header class='phead'><div class='in'><nav class='crumbs' aria-label='Breadcrumb'>"
             "<a href='/'>Home</a><span>/</span><span>Press</span></nav>"
             "<h1>Press &amp; research archive</h1>"
             f"<p class='lead'>{total} interviews, profiles, reviews and papers about Bismuth, 2017–2024. Every entry links "
             "the original; where possible, a cleaned copy is archived here so it never rots.</p>"
             "<p class='meta'>Compiled June 2026</p>" + dl + "</div></header>\n")
    parts = [S.nav("press"), phead, "    <div class='page'>\n"]
    for stitle, note, entries in C.SECTIONS:
        parts.append("      <div class='cat-section'><h2>%s</h2>\n" % e(_clean_section(stitle)))
        # the catalog notes carry press-kit sourcing remarks; the web page keeps only the descriptive part
        note = " ".join(x for x in re.split(r"(?<=\.)\s+", note) if "independent" not in x)
        if note:
            parts.append("      <p>%s</p>\n" % e(note))
        parts.append("      <table class='cat'>\n"
                     "        <thead><tr><th>Title</th><th>Source</th><th>Date</th><th>Type</th><th>About</th><th>Archive</th></tr></thead><tbody>\n")
        for t, where, url, date, typ, what in entries:
            w = "<a href='%s' rel='noopener'>%s</a>" % (e(url), e(where)) if url else e(where)
            kind, al = archive_link(t)
            if kind == "page":
                arch = "<a class='btn btn-quiet btn-sm' href='%s'>Read</a>" % e(al)
            elif kind == "pdf":
                arch = "<a class='btn btn-quiet btn-sm' href='%s'>PDF</a>" % e(al)
            else:
                arch = "<span class='none'>—</span>"
            lbl, cls = TYPE_LABEL.get(typ, (typ.title(), ""))
            parts.append("        <tr><td class='t'>%s</td><td data-l='Source'>%s</td><td class='d' data-l='Date'>%s</td>"
                         "<td data-l='Type'><span class='chip %s'>%s</span></td><td class='w' data-l='About'>%s</td>"
                         "<td data-l='Archive'>%s</td></tr>\n"
                         % (e(t), w, e(date), cls, e(lbl), e(what), arch))
        parts.append("        </tbody></table></div>\n")
    parts.append("    </div></div>\n")
    parts.append(S.footer())
    S.write("Bismuth_Interview_Catalog.html", S.head("Press & research archive — Bismuth", desc, canon,
                                                     "website", jsonld) + "".join(parts), "0.8")


# ============================================================ COVERAGE ARTICLES ====
def build_articles():
    arts = S.coverage_articles()
    for slug, (m, body_html) in arts.items():
        title = m.get("title", slug)
        src = m.get("source", ""); date = m.get("date", ""); author = m.get("author", "")
        url = m.get("original_url", "")
        canon = "%s/coverage/%s" % (S.BASE, slug)
        desc = ("%s — Bismuth coverage%s%s. Archived on bismuth.cz." %
                (title, (" by " + author) if author else "", (" (" + src + ")") if src else ""))[:300]
        jsonld = json.dumps({"@context": "https://schema.org", "@type": "Article", "headline": title,
                             "author": {"@type": "Person", "name": author} if author else
                                       {"@type": "Organization", "name": "Bismuth Foundation"},
                             "publisher": {"@type": "Organization", "name": "Bismuth Foundation"},
                             "mainEntityOfPage": canon})
        facts = "".join("<div><dt>%s</dt><dd>%s</dd></div>" % (k, v) for k, v in
                        (("Author", e(author)), ("Published in", e(src)), ("Date", e(date))) if v)
        fixed = S.LINK_FIXES.get(S._norm(url), url) if url else ""     # dead originals -> archived copy / none
        label = "Archived original" if fixed and fixed.startswith(S.WB) else "Original article"
        orig = ("<a class='btn btn-secondary btn-sm' href='%s' rel='noopener'>%s%s</a>"
                % (e(fixed), S.icon("ext"), label)) if fixed else ""
        acts = ("<div class='actions'>%s<a class='btn btn-quiet btn-sm' href='/coverage/%s.md'>%sMarkdown copy</a>"
                "<a class='btn btn-quiet btn-sm' href='%s'>All press</a></div>" % (orig, slug, S.icon("download"), S.URL_PRESS))
        rail = "<aside class='rail' aria-label='About this article'><h4>About this article</h4><dl class='facts-list'>%s</dl>%s</aside>" % (facts, acts)
        meta_line = " · ".join(x for x in [e(author), e(src), e(date)] if x)
        phead = ("    <div class='wrap'><header class='phead'><div class='in'><nav class='crumbs' aria-label='Breadcrumb'>"
                 "<a href='/'>Home</a><span>/</span><a href='%s'>Press</a></nav>"
                 "<h1>%s</h1><p class='meta m-only' style='margin:0'>%s</p></div></header>\n"
                 % (S.URL_PRESS, e(title), meta_line))
        body = (S.nav("press") + phead + "    <div class='page doc'>" + rail + "<article class='prose'>\n"
                + body_html + "\n    </article></div></div>\n" + S.footer())
        S.write("coverage/%s.html" % slug, S.head(title + " — Bismuth coverage", desc, canon, "article", jsonld) + body, "0.6")
        # also publish the cleaned markdown next to it
        import shutil
        shutil.copy(S.COVERAGE_MD + "/%s.md" % slug, S.OUT + "/coverage/%s.md" % slug)


# ============================================================ EXPLORER CHROME ====
EXPLORER_SRC = os.path.join(os.path.dirname(S.SITE_MD), "explorer", "index.html")


def build_explorer():
    """Stamp the shared header/footer/stylesheet into the explorer SPA (web/explorer/index.html) between its
    <!--SITE:...--> markers, in place, so explorer.bismuth.cz is visually the same product as the site."""
    import re
    src = open(EXPLORER_SRC, encoding="utf-8").read()
    parts = {"CSS": "<link rel='stylesheet' href='/assets/site.css?v=%s'>" % S.CSS_VER,
             "HEADER": "\n" + S.header_html("explorer", S.BASE, "Explorer"),
             "FOOTER": "\n" + S.footer_html(S.BASE)}
    for k, v in parts.items():
        src, n = re.subn(r"<!--SITE:%s-->.*?<!--/SITE:%s-->" % (k, k),
                         lambda _m, k=k, v=v: "<!--SITE:%s-->%s<!--/SITE:%s-->" % (k, v, k), src, flags=re.S)
        assert n == 1, "explorer marker SITE:%s missing" % k
    open(EXPLORER_SRC, "w", encoding="utf-8").write(src)


# ============================================================ SITEMAP + ROBOTS ====
def build_sitemap():
    today = os.environ.get("BUILD_DATE", __import__("datetime").date.today().isoformat())
    urls = []
    for rel, pri in S.PAGES:
        # extensionless canonical URLs: index -> /, everything else drops the .html suffix
        if rel == "index.html":
            loc = S.BASE + "/"
        else:
            loc = S.BASE + "/" + (rel[:-5] if rel.endswith(".html") else rel)
        urls.append("  <url><loc>%s</loc><lastmod>%s</lastmod><priority>%s</priority></url>" % (e(loc), today, pri))
    sm = ("<?xml version='1.0' encoding='UTF-8'?>\n"
          "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>\n" + "\n".join(urls) + "\n</urlset>\n")
    open(S.OUT + "/sitemap.xml", "w").write(sm)
    open(S.OUT + "/robots.txt", "w").write("User-agent: *\nAllow: /\nSitemap: %s/sitemap.xml\n" % S.BASE)


import shutil
os.makedirs(S.OUT + "/assets", exist_ok=True)
shutil.copy(S.CSS_PATH, S.OUT + "/assets/site.css")
build_index()
build_developers()
build_10years()
build_catalog()
build_articles()
build_sitemap()
build_explorer()
print("built %d pages -> %s" % (len(S.PAGES), S.OUT))
for rel, _ in S.PAGES:
    print("  ", rel)
print("  sitemap.xml, robots.txt")
