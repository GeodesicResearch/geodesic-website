#!/usr/bin/env python3
"""Build the blog: blog/index.html and one page per post.

By default an entry mirrors a LessWrong post. The posts are the ones the
homepage feed lists (same rule, same scripts/writing_feed.json), so listing a
post there also publishes it here. LessWrong's HTML is rebuilt from an
allowlist of tags and attributes, so nothing else from the remote page reaches
the site. Rerun the script to pick up edits made on LessWrong.

Per-post keys used here, in "posts" of writing_feed.json:
  slug     the page's address, /blog/<slug>/ (don't change it once published)
  summary  the sentence shown on the blog index and in link previews
  origin   optional {name, url}, for a post that LessWrong itself crossposted
           from somewhere else; the notices then name that place first

A post that was never on LessWrong goes in the "local" map, keyed by slug, with
"title", "date" (YYYY-MM-DD), "tag", "authors", "summary" and optionally
"artifact". Its body is scripts/blog_posts/<slug>.html, and it carries no
LessWrong notice.

    python3 scripts/build_blog.py            # write blog/
    python3 scripts/build_blog.py --dry-run  # convert everything, write nothing
"""
import datetime
import html
import math
import re
import struct
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

from update_writing_feed import ICONS, META, ROOT, byline, esc, fetch_posts, gql, keep

BLOG = ROOT / "blog"
LOCAL = ROOT / "scripts" / "blog_posts"
SITE = "https://geodesicresearch.ai"
WORDS_PER_MINUTE = 250

# Attributes kept on each allowed tag. Any other tag is dropped but its text stays.
ALLOWED = {
    "p": (), "br": (), "hr": (), "b": (), "strong": (), "i": (), "em": (), "u": (), "s": (), "del": (),
    "sub": (), "sup": (), "code": (), "pre": (), "blockquote": (), "ul": (), "ol": ("start",), "li": ("value",),
    "a": ("href",), "img": ("src", "alt"), "figure": (), "figcaption": (), "table": (), "thead": (), "tbody": (),
    "tr": (), "th": ("colspan", "rowspan"), "td": ("colspan", "rowspan"), "details": (), "summary": (), "div": (),
    "h1": (), "h2": (), "h3": (), "h4": (), "h5": (), "h6": (),
}
KEEP_CLASSES = {"math-tex", "footnote-reference", "footnote-section", "footnote-item", "footnote-back-link",
                "footnote-content", "llm-content-block"}
VOID = {"br", "hr", "img"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
DROP_WITH_CONTENT = {"script", "style", "iframe", "object", "noscript", "template", "svg"}

# MathJax's prerendered output: mjx-* elements, which need their layout attributes.
MJX_ATTRS = {"class", "space", "rspace", "size", "jax", "display", "width", "role", "aria-label", "align", "side",
             "justify", "limits", "noic", "delims", "type"}
MJX_STYLE = re.compile(r"\s*(?:font-size|vertical-align|width|height|min-width|color|text-align|right|left|"
                       r"(?:padding|margin|border)(?:-(?:top|right|bottom|left|width|style))?)\s*:"
                       r"\s*[\w.%# -]+\s*")
MATH_FONTS = "https://cdn.jsdelivr.net/npm/mathjax@3/"


def math_css(raw):
    """Return the stylesheet MathJax put in the post, or stop if it holds anything unexpected."""
    css = "\n".join(re.findall(r"<style>(.*?)</style>", raw, re.S))
    urls = re.findall(r"url\(\s*[\"']?([^\"')]*)", css, re.I)
    if "<" in css or "@import" in css.lower() or not all(u.startswith(MATH_FONTS) for u in urls):
        sys.exit("unexpected content in a post's math stylesheet")
    return re.sub(r"\s*\n\s*", " ", css).strip()


def image_size(url):
    """Read an image's pixel size from its first bytes, so the page can reserve its space."""
    req = urllib.request.Request(url, headers={"user-agent": "geodesic-website-feed"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = r.read(200_000)
    if d[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", d[16:24])
    if d[:3] == b"GIF":
        return struct.unpack("<HH", d[6:10])
    if d[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(d):
            marker, length = d[i + 1], struct.unpack(">H", d[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", d[i + 5:i + 9])
                return w, h
            i += 2 + length
    return None


def anchor(text):
    """The id LessWrong gives a heading, so links to a post's sections keep working."""
    return re.sub(r"[^A-Za-z0-9]", "_", text.strip())


class Converter(HTMLParser):
    """Rebuild a post body from the allowlist, collecting its section headings."""

    def __init__(self, shift, pages):
        super().__init__(convert_charrefs=True)
        self.shift, self.pages = shift, pages
        self.out, self.stack, self.toc, self.ids = [], [], [], set()
        self.skip = 0
        self.heading = None  # (index in out, tag, text parts)

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag in DROP_WITH_CONTENT:
            self.skip += 1
        if self.skip:
            return
        opening = self.opening(tag, a)
        closing = ""
        if opening:
            name = re.match(r"<([\w-]+)", opening).group(1)
            closing = "" if tag in VOID else f"</{name}>"
            if tag == "table":
                opening, closing = '<div class="table-scroll">' + opening, closing + "</div>"
            if tag == "mjx-container" and a.get("display") == "true":  # wide equations scroll on their own
                opening, closing = '<span class="math-block">' + opening, closing + "</span>"
        self.out.append(opening)
        if tag in HEADINGS:
            self.heading = (len(self.out) - 1, name, [])
        if tag not in VOID:
            self.stack.append((tag, closing))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def opening(self, tag, a):
        if tag.startswith("mjx-"):
            keep_attrs = {k: v for k, v in a.items() if k in MJX_ATTRS}
            style = ";".join(s.strip() for s in a.get("style", "").split(";") if MJX_STYLE.fullmatch(s))
            if style:
                keep_attrs["style"] = style
            return self.tag(tag, keep_attrs)
        classes = " ".join(c for c in a.get("class", "").split() if c in KEEP_CLASSES)
        keep_attrs = {"class": classes} if classes else {}
        if re.fullmatch(r"fn(ref)?\w+", a.get("id", "")) and "footnote" in classes:
            keep_attrs["id"] = a["id"]
            self.ids.add(a["id"])
        if tag == "span":  # LessWrong's editor wraps all text in spans; only the marked ones matter
            return self.tag(tag, keep_attrs) if keep_attrs else ""
        if tag not in ALLOWED:
            return ""
        for k in ALLOWED[tag]:
            if k in a:
                keep_attrs[k] = a[k]
        for k in ("start", "value", "colspan", "rowspan"):
            if not keep_attrs.get(k, "1").isdigit():
                del keep_attrs[k]
        if tag == "li" and not any(t == "ol" for t, _ in self.stack[-1:]):
            keep_attrs.pop("value", None)
        if tag in HEADINGS:
            tag = "h%d" % min(6, int(tag[1]) + self.shift)
        if tag == "a":
            href = self.link(keep_attrs.get("href", ""))
            if not href:
                return ""
            keep_attrs["href"] = href
            if href.startswith("http"):
                keep_attrs.update(target="_blank", rel="noopener")
        if tag == "img":
            return self.image(keep_attrs)
        if classes == "llm-content-block" and a.get("data-model-name"):
            return self.tag(tag, keep_attrs) + f'<p class="llm-model">{esc(a["data-model-name"])}</p>'
        return self.tag(tag, keep_attrs)

    def link(self, href):
        href = href.strip()
        m = re.fullmatch(r"https://www\.lesswrong\.com/posts/(\w+)(?:/[\w-]*)?(#\w+)?", href)
        if m and m.group(1) in self.pages:  # a post that is also mirrored here
            return self.pages[m.group(1)] + (m.group(2) or "")
        return href if re.match(r"(https?://|mailto:|#\w)", href) else ""

    def image(self, a):
        src = a.get("src", "")
        if not src.startswith("https://"):
            return ""
        size = image_size(src)
        extra = {"width": str(size[0]), "height": str(size[1])} if size else {}
        img = self.tag("img", {"src": src, "alt": a.get("alt", ""), **extra, "loading": "lazy", "decoding": "async"})
        if any(t == "a" for t, _ in self.stack):
            return img
        return self.tag("a", {"class": "figure-link", "href": src, "target": "_blank", "rel": "noopener",
                              "aria-label": "Open the full-size figure in a new tab"}) + img + "</a>"

    @staticmethod
    def tag(name, attrs):
        return "<" + name + "".join(f' {k}="{html.escape(v)}"' for k, v in attrs.items()) + ">"

    def handle_endtag(self, tag):
        if tag in DROP_WITH_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag in VOID or not any(t == tag for t, _ in self.stack):
            return
        while True:
            t, closing = self.stack.pop()
            if t in HEADINGS and self.heading:
                self.end_heading()
            self.out.append(closing)
            if t == tag:
                return

    def end_heading(self):
        i, name, parts = self.heading
        self.heading = None
        text = re.sub(r"\s+", " ", "".join(parts)).strip()
        if not text:
            return
        base = ident = anchor(text)
        n = 1
        while ident in self.ids:
            ident, n = f"{base}{n}", n + 1
        self.ids.add(ident)
        self.out[i] = self.out[i].replace(f"<{name}", f'<{name} id="{ident}"', 1)
        if not any(t == "details" for t, _ in self.stack):  # sections inside collapsed blocks stay out
            self.toc.append((int(name[1]), ident, text))

    def handle_data(self, data):
        if self.skip:
            return
        if self.heading:
            self.heading[2].append(data)
        self.out.append(html.escape(data, quote=False))


def convert(raw, title, pages):
    """Return (body html, table of contents, math css) for a post's HTML."""
    levels = [int(x) for x in re.findall(r"<h([1-6])", raw)]
    c = Converter(shift=1 if 1 in levels else 0, pages=pages)
    c.feed(raw)
    c.close()
    if c.stack:
        sys.exit(f"unclosed <{c.stack[-1][0]}> in {title}")
    body = "".join(c.out)
    body = re.sub(r"<p>(?:\s|&nbsp;|\xa0|<br>)*</p>", lambda m: m.group(0) if in_pre(body, m.start()) else "", body)
    dead = sorted(set(re.findall(r'href="#([^"]+)"', body)) - c.ids)
    for d in dead:
        print(f"  note: in-page link #{d} has no target in {title[:50]}")
    return body, c.toc, math_css(raw)


def in_pre(s, i):
    return s.rfind("<pre", 0, i) > s.rfind("</pre>", 0, i)


# ---------- pages ----------

LOGO_NAV = '''  <nav id="nav">
    <a href="/" class="nav-logo"><img src="/images/logo.png" alt="Geodesic logo">Geodesic</a>
    <ul class="nav-links" id="navLinks">
      <li><a href="/#about">About</a></li>
      <li><a href="/#research">Research</a></li>
      <li><a href="/blog/"{current}>Blog</a></li>
      <li><a href="/#advisors">Mentors</a></li>
      <li><a href="/#careers">Careers</a></li>
    </ul>
    <button class="nav-mobile-toggle" id="navToggle" aria-label="Toggle navigation" aria-expanded="false" aria-controls="navLinks">
      <span></span>
      <span></span>
      <span></span>
    </button>
  </nav>'''


def footer():
    """The homepage's footer, so the two stay the same."""
    s = (ROOT / "index.html").read_text()
    return "  " + s[s.index("<footer>"):s.index("</footer>") + len("</footer>")]


def page(title, description, path, canonical, main, current="", head="", og_type="website"):
    t, d = esc(title), html.escape(description)
    return f'''<!DOCTYPE html>
<html lang="en">
<!-- Generated by scripts/build_blog.py. Edit that script, not this file. -->
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{t} | Geodesic Research</title>
  <meta name="description" content="{d}">
  <link rel="canonical" href="{canonical}">
  <meta property="og:type" content="{og_type}">
  <meta property="og:site_name" content="Geodesic Research">
  <meta property="og:title" content="{t}">
  <meta property="og:description" content="{d}">
  <meta property="og:image" content="{SITE}/images/preview.jpg">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:url" content="{SITE}{path}">
  <meta name="twitter:card" content="summary_large_image">
{head}  <link rel="icon" type="image/png" href="/images/logo.png">
  <link rel="apple-touch-icon" href="/images/logo.png">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cormorant:ital,wght@0,300;0,400;0,500;0,600;0,700;1,400;1,500&family=Karla:ital,wght@0,400;0,500;0,600;0,700;1,400;1,500;1,700&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="/blog/blog.css">
</head>
<body>
{LOGO_NAV.replace("{current}", current)}

{main}

{footer()}

  <script src="/blog/blog.js"></script>
</body>
</html>
'''


def nice_date(d):
    return f'<time datetime="{d}">{d.strftime("%b %-d, %Y")}</time>'


def artifact_link(p, cls):
    art = p["meta"].get("artifact")
    if not art:
        return ""
    label = esc(art["label"])
    return (f'<a class="{cls}" href="{html.escape(art["url"])}" target="_blank" rel="noopener" '
            f'aria-label="{label} (opens in a new tab)">{ICONS[art.get("kind", "link")]}{label}</a>')


def lw_link(p, text):
    return f'<a href="{p["lw"]}" target="_blank" rel="noopener">{text}</a>'


def origin_link(p):
    o = p["meta"].get("origin")
    if not o:
        return lw_link(p, "LessWrong")
    return f'<a href="{html.escape(o["url"])}" target="_blank" rel="noopener">{esc(o["name"])}</a>'


def index_page(posts):
    rows = ""
    for p in posts:
        tag = p["meta"]["tag"]
        source = f'\n              <p class="post-source">Originally posted on {origin_link(p)}</p>' if p["lw"] else ""
        rows += f'''          <article class="post-item" data-tag="{tag}">
            <div class="post-item-meta">
              {nice_date(p["date"])}
              <span class="tag tag--{tag.lower()}">{tag}</span>
            </div>
            <div>
              <h2 class="post-item-title"><a href="{p["path"]}">{esc(p["title"])}</a></h2>
              <p class="post-item-summary">{esc(p["meta"]["summary"])}</p>
              <p class="post-item-by">{esc_names(p)}</p>{source}
            </div>
            {artifact_link(p, "artifact")}
          </article>
'''
    used = [t for t in META["tags"] if any(p["meta"]["tag"] == t for p in posts)]
    chips = "".join(f'\n        <button type="button" class="chip" data-filter="{t}" aria-pressed="false">{t}</button>' for t in used)
    main = f'''  <main class="blog-index">
    <header class="index-head">
      <h1>Blog</h1>
      <p>Research, conceptual work and strategy from the Geodesic team. Most entries were first posted on LessWrong and are mirrored here in full.</p>
    </header>
    <div class="filters" id="filters" role="group" aria-label="Filter posts by type" hidden>
        <button type="button" class="chip" data-filter="" aria-pressed="true">All posts</button>{chips}
        <span class="filter-count" id="filterCount" role="status"></span>
    </div>
    <div class="post-list">
{rows}    </div>
  </main>'''
    return page("Blog", "Research, conceptual work and strategy on alignment pretraining, midtraining and "
                "reinforcement learning from the Geodesic Research team.", "/blog/", f"{SITE}/blog/", main,
                current=' aria-current="page"')


def esc_names(p):
    names = [esc(e if isinstance(e, str) else e["name"]) for e in p["meta"]["authors"]]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def post_page(p, newer, older):
    tag = p["meta"]["tag"]
    authors, affs = byline(p["meta"]["authors"])
    notice = end = ""
    if p["lw"]:
        o = p["meta"].get("origin")
        where = (f'{origin_link(p)} and crossposted to {lw_link(p, "LessWrong")}.' if o
                 else f'{lw_link(p, "LessWrong")}.')
        notice = f'''
      <p class="origin">Originally published on {where}</p>'''
        end = f'''
        <p class="origin origin--end">Originally published on {esc(o["name"]) if o else "LessWrong"} on {nice_date(p["date"])}. {lw_link(p, "Read the comments or reply on LessWrong" if o else "Read the comments or reply there")}.</p>'''
    top = min((lv for lv, _, _ in p["toc"]), default=2)
    entries = "".join(f'\n          <li class="toc-{lv - top}"><a href="#{i}">{esc(t)}</a></li>'
                      for lv, i, t in p["toc"] if lv - top < 2)
    toc = f'''
      <details class="toc" id="toc">
        <summary>Contents</summary>
        <ol>{entries}
        </ol>
      </details>''' if len(p["toc"]) > 1 else ""
    pager = "".join(f'<a class="pager-{cls}" href="{q["path"]}"><span>{label}</span>{esc(q["title"])}</a>'
                    for q, cls, label in ((newer, "newer", "Newer post"), (older, "older", "Older post")) if q)
    head = f'  <meta property="article:published_time" content="{p["date"]}">\n'
    if p["math"]:
        head += f"  <style>{p['math']}</style>\n"
    main = f'''  <main class="post">
    <header class="post-head">
      <a class="back" href="/blog/">&larr; All posts</a>
      <h1>{esc(p["title"])}</h1>
      <p class="post-by">{authors}</p>
      <p class="post-aff">{affs}</p>
      <div class="post-facts">
        <span class="tag tag--{tag.lower()}">{tag}</span>
        {nice_date(p["date"])}
        <span>{p["minutes"]} min read</span>
        {artifact_link(p, "artifact")}
      </div>{notice}
    </header>
    <div class="post-layout">{toc}
      <article>
        <div class="post-body">
{p["body"]}
        </div>{end}
        <nav class="pager" aria-label="More posts">{pager}</nav>
      </article>
    </div>
  </main>'''
    original = p["meta"].get("origin", {}).get("url") or p["lw"]
    # The original is the canonical copy of a mirrored post, so search engines don't see duplicates.
    return page(p["title"], p["meta"]["summary"], p["path"], original or SITE + p["path"], main,
                head=head, og_type="article")


def fill(e, pages):
    """Fetch and convert one entry's body."""
    e["path"] = f'/blog/{e["slug"]}/'
    if e["id"]:
        r = gql('{ post(input:{selector:{_id:"%s"}}){ result{ wordCount contents{ html } } } }' % e["id"])["post"]["result"]
        raw, words = r["contents"]["html"], r["wordCount"]
    else:
        raw = (LOCAL / f"{e['slug']}.html").read_text()
        words = len(re.sub(r"<[^>]+>", " ", raw).split())
    e["body"], e["toc"], e["math"] = convert(raw, e["title"], pages)
    e["minutes"] = max(1, math.ceil(words / WORDS_PER_MINUTE))


def load_posts():
    kept = [p for p in fetch_posts() if keep(p)]
    entries = []
    for p in kept:
        m = META["posts"].get(p["_id"], {})
        missing = [k for k in ("tag", "authors", "slug", "summary") if not m.get(k)]
        if missing:
            sys.exit(f'Add {", ".join(missing)} for {p["_id"]} ({p["title"]}) to scripts/writing_feed.json')
        entries.append({"id": p["_id"], "slug": m["slug"], "title": p["title"], "meta": m,
                        "date": datetime.date.fromisoformat(p["postedAt"][:10]),
                        "lw": f'https://www.lesswrong.com/posts/{p["_id"]}/{p["slug"]}'})
    for slug, m in META.get("local", {}).items():
        entries.append({"id": None, "slug": slug, "title": m["title"], "meta": m, "lw": None,
                        "date": datetime.date.fromisoformat(m["date"])})
    slugs = [e["slug"] for e in entries]
    for s in slugs:
        if slugs.count(s) > 1 or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", s):
            sys.exit(f"bad or repeated slug: {s}")
    pages = {e["id"]: f'/blog/{e["slug"]}/' for e in entries if e["id"]}
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda e: fill(e, pages), entries))
    for e in entries:
        print(f'{e["date"]}  {e["path"]}  {e["minutes"]} min, {e["body"].count("<img")} images, {len(e["toc"])} sections')
    return sorted(entries, key=lambda e: e["date"], reverse=True)


def main():
    posts = load_posts()
    files = {BLOG / "index.html": index_page(posts)}
    for i, p in enumerate(posts):
        files[BLOG / p["slug"] / "index.html"] = post_page(p, posts[i - 1] if i else None,
                                                           posts[i + 1] if i + 1 < len(posts) else None)
    if "--dry-run" in sys.argv:
        return
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for old in BLOG.glob("*/index.html"):
        if old not in files:
            print(f"  note: {old.parent.relative_to(ROOT)} is no longer listed; delete it to unpublish it")
    print(f"wrote {len(posts)} posts to blog/")


if __name__ == "__main__":
    main()
