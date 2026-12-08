"""Publish a Quarto chapter as an introduction and one document per section."""
from __future__ import annotations

import base64
import hashlib
from html import escape, unescape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET


class ChapterMarkup(HTMLParser):
    """Locate balanced blocks without reserializing math, SVG, or scripts."""

    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.offsets = [0, *(m.end() for m in re.finditer('\n', source))]
        self.stack = []
        self.blocks = []
        self.feed(source)
        self.close()

    def position(self):
        line, column = self.getpos()
        return self.offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag not in {'main', 'section', 'article', 'nav', 'li', 'ol'}:
            return
        attr = dict(attrs)
        parent = self.stack[-1][0] if self.stack else ''
        self.stack.append((tag, attr, parent, self.position()))

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            entry = self.stack.pop()
            self.blocks.append((*entry, self.position() + len(tag) + 3))


def plain(markup):
    return unescape(re.sub('<[^>]*>', '', markup)).strip()


def listing(items):
    return '<ul>' + ''.join(f'<li><a href="{escape(url, quote=True)}">{escape(title)}</a></li>'
                            for url, title in items) + '</ul>'


def section_navigation(previous, following, chapter):
    items = []
    for rel, arrow, label, destination in (
        ('prev', '←', '前一节', previous),
        ('next', '→', '后一节', following),
    ):
        url, title = destination
        if url == chapter:
            label, title = '返回', '章首页'
        items.append(
            f'<a rel="{rel}" href="{escape(url, quote=True)}">'
            f'<span class="section-turn-label"><span aria-hidden="true">{arrow}</span>{label}</span>'
            f'<span class="section-turn-title">{escape(title)}</span></a>'
        )
    return '<nav class="page-navigation section-turns" aria-label="翻页">' + ''.join(items) + '</nav>'


def page_toc(entries):
    """Render two levels using the same links as Quarto's scroll navigation."""
    if not entries:
        return ''
    groups = []
    for depth, anchor, title in entries:
        if depth == 0 or not groups:
            groups.append([])
        groups[-1].append((anchor, title))

    def link(item):
        anchor, title = item
        target = escape(anchor, quote=True)
        return (f'<a class="nav-link" id="toc-{target}" href="#{target}" '
                f'data-scroll-target="#{target}">{escape(title)}</a>')

    items = []
    for first, *children in groups:
        nested = ''.join(f'<li>{link(child)}</li>' for child in children)
        branch = f'<ul>{nested}</ul>' if nested else ''
        items.append(f'<li>{link(first)}{branch}</li>')
    return ('<nav id="TOC" role="doc-toc" aria-labelledby="toc-title" class="toc-active">'
            '<h2 id="toc-title">本页目录</h2><ul>' + ''.join(items) + '</ul></nav>')


def extract_images(markup, directory):
    def save(match):
        ext, payload = match.groups()
        data = base64.b64decode(payload)
        filename = hashlib.sha256(data).hexdigest() + '.' + {'svg+xml':'svg','jpeg':'jpg'}.get(ext, ext)
        directory.mkdir(exist_ok=True)
        path = directory / filename
        if not path.exists():
            path.write_bytes(data)
        return 'loading="lazy" src="../computation-images/' + filename + '"'
    return re.sub(r'src="data:image/(svg\+xml|png|jpeg|webp|gif);base64,([A-Za-z0-9+/=\s]+)"', save, markup)


def paginate_site(root: Path):
    routes = {}
    parents = {}
    additions = []
    chapters = root / 'chapters'
    for chapter in sorted(chapters.glob('*.html')):
        if chapter.stem.startswith('glossary'):
            continue
        source = chapter.read_text()
        blocks = ChapterMarkup(source).blocks
        pieces = sorted((a,b,attr,tag) for tag,attr,parent,a,b in blocks
                        if (tag == 'section' and parent == 'main' and 'level2' in attr.get('class','').split())
                        or (tag == 'article' and 'computation-case' in attr.get('class','').split()))
        if not pieces:
            continue
        mapping = routes[chapter.name] = {}
        links = []
        children = []
        footnotes = next(((a,b) for tag,attr,parent,a,b in blocks
                          if attr.get('role') == 'doc-endnotes'), None)
        notes = {}
        if footnotes:
            left, right = footnotes
            for tag, attr, parent, a, b in sorted(blocks, key=lambda block: block[3]):
                if left < a < right and tag == 'li' and re.fullmatch(r'fn[0-9]+', attr.get('id','')):
                    anchor = attr['id']
                    notes[anchor] = source[a:b].replace('<li ', f'<li value="{anchor[2:]}" ', 1)

        def note_block(ids):
            entries = ''.join(notes[key] for key in notes if key in ids)
            if not entries:
                return ''
            return ('<section id="footnotes" class="footnotes footnotes-end-of-document" '
                    'role="doc-endnotes"><hr><ol>' + entries + '</ol></section>')

        assigned_notes = set()
        theory, experiments = [], []
        for a,b,attr,tag in pieces:
            body = source[a:b]
            heading = re.search(r'<h[23]\b[^>]*>(.*?)</h[23]>', body, re.S)
            title = plain(heading[1])
            filename = f'{chapter.stem}--{attr["id"]}.html'
            parents[filename] = chapter.name
            links.append((filename,title))
            (experiments if tag == 'article' else theory).append((filename, title))
            local_notes = set(re.findall(r'href="#(fn[0-9]+)"', body))
            assigned_notes.update(local_notes)
            body += note_block(local_notes)
            for anchor in re.findall(r'\sid="([^"]+)"', body):
                if anchor != "footnotes":
                    mapping[unescape(anchor)] = filename
            if tag == 'article':
                body = '<section class="standalone-experiment">' + extract_images(body,root/'computation-images') + '</section>'
                additions.append(dict(objectID='chapters/'+filename, href='chapters/'+filename,
                                      title=title, section='', text=plain(body)[:12000]))
            children.append((filename,title,body))
        main = next((a,b) for tag,attr,parent,a,b in blocks if tag=='main')
        start = source.index('>',main[0])+1
        end = source.rindex('</main>',start,main[1])
        toc = next(((a,b) for tag,attr,parent,a,b in blocks if attr.get('id')=='TOC'),None)
        nav = next(((a,b) for tag,attr,parent,a,b in blocks if 'page-navigation' in attr.get('class','').split()),None)
        for idx,(filename,title,body) in enumerate(children):
            prev = links[idx-1] if idx else (chapter.name,'章首页')
            nxt = links[idx+1] if idx+1<len(links) else (chapter.name,'章首页')
            replacements = [(start,end, f'<p><a href="{chapter.name}">返回章首页</a></p>'+body)]
            if nav:
                replacements.append((*nav,section_navigation(prev, nxt, chapter.name)))
            if toc:
                headings = [(int(m[2])-3, unescape(m[1]), plain(m[3])) for m in re.finditer(
                    r'<section id="([^"]+)"[^>]*>\s*<h([34])\b[^>]*>(.*?)</h\2>',body,re.S)]
                replacements.append((*toc, page_toc(headings)))
            result = source
            for a,b,content in sorted(replacements,reverse=True):
                result = result[:a]+content+result[b:]
            result = re.sub(r'<title>.*?</title>',lambda _: '<title>'+escape(title)+'</title>',result,count=1,flags=re.S)
            (chapters/filename).write_text(result)
        removals = [(a,b,'') for a,b,attr,tag in pieces]
        for tag,attr,parent,a,b in blocks:
            if attr.get('id')=='computed-results':
                removals=[item for item in removals if not a<=item[0]<b]
                removals.append((a,b,''))
        redirect = json.dumps(mapping,ensure_ascii=True).replace('<',r'\u003c')
        groups = []
        if experiments:
            if theory:
                groups.append(('theory-contents', '理论内容', theory))
            groups.append(('computed-results', '计算实验', experiments))
        else:
            groups.append(('chapter-contents', '本章目录', theory))
        content = ''.join(f'<h2 id="{anchor}">{title}</h2>' + listing(items)
                          for anchor, title, items in groups)
        if toc:
            removals.append((*toc, ''))
        if footnotes:
            removals.append((*footnotes, note_block(notes.keys() - assigned_notes)))
        content += '<script>if(location.hash){const pages='+redirect+';const target=pages[decodeURIComponent(location.hash.slice(1))];if(typeof target==="string")location.replace(target+location.search+location.hash)}</script>'
        insert_at = min(a for a, _, _ in removals if start <= a < end)
        removals.append((insert_at,insert_at,content))
        for a,b,replacement in sorted(removals,reverse=True):
            source=source[:a]+replacement+source[b:]
        chapter.write_text(source)
    # Resolve both local and cross-chapter fragments after all destinations exist.
    chapter_ids = {name: set(re.findall(r'\sid="([^"]+)"', (chapters/name).read_text())) for name in routes}
    for page in root.rglob('*.html'):
        def resolve(match):
            url=urlsplit(unescape(match[1]))
            if url.scheme or url.netloc or not url.fragment:
                return match[0]
            target=(page.parent / unquote(url.path)).resolve() if url.path else page.resolve()
            if target.parent != chapters.resolve():
                return match[0]
            original=parents.get(target.name,target.name)
            dest=routes.get(original,{}).get(unquote(url.fragment))
            if not dest and not url.path and page.name in parents:
                # A moved section can still point to a footnote on its chapter page.
                if unquote(url.fragment) in chapter_ids[original]:
                    dest=original
            if not dest:
                return match[0]
            prefix='' if page.parent==chapters else 'chapters/'
            path='' if dest==page.name else prefix+dest
            return 'href="'+path+('#'+escape(url.fragment,quote=True))+'"'
        if page.parent==root or page.parent==chapters:
            text=page.read_text()
            page.write_text(re.sub(r'(?<![\w:-])href="([^"]*)"',resolve,text))
    search=root/'search.json'
    records=json.loads(search.read_text())
    for item in records:
        path,sep,anchor=item['href'].partition('#')
        dest=routes.get(Path(path).name,{}).get(unquote(anchor))
        if dest:
            item['href']=item['objectID']='chapters/'+dest+sep+anchor
    search.write_text(json.dumps(records+additions,ensure_ascii=False))
    sitemap=root/'sitemap.xml'
    if sitemap.exists():
        ns='http://www.sitemaps.org/schemas/sitemap/0.9'
        ET.register_namespace('',ns)
        tree=ET.parse(sitemap)
        first=tree.find('.//{'+ns+'}loc').text
        base=first.split('/chapters/')[0] if '/chapters/' in first else first.rsplit('/',1)[0]
        for name in parents:
            entry=ET.SubElement(tree.getroot(),'{'+ns+'}url')
            ET.SubElement(entry,'{'+ns+'}loc').text=base+'/chapters/'+name
        tree.write(sitemap,encoding='utf-8',xml_declaration=True)
