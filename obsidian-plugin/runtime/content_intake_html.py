"""Source-preserving HTML to readable Markdown and inert original-layout HTML.

Standard library only. This module never executes page code or rewrites source claims.
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

VOID = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}
SKIP = {'foreignobject','animate','animatetransform','set','script','style','noscript','template','form','button','input','select','textarea','object','embed'}
BLOCK = {'p','div','section','article','main','header','footer','aside','figure','figcaption','h1','h2','h3','h4','h5','h6','ul','ol','li','blockquote','pre','table','tr','td','th'}
MEDIA = {'iframe','video','audio','mpvideo','mp-common-videosnap','mp-common-video','mp-common-audio','qqmusic'}
SVG_TAGS = {'svg','g','path','rect','circle','ellipse','line','polyline','polygon','text','tspan','defs','lineargradient','radialgradient','stop','clippath','mask','use','title','desc'}
SVG_CASE = {'viewbox':'viewBox','lineargradient':'linearGradient','radialgradient':'radialGradient','clippath':'clipPath','preserveaspectratio':'preserveAspectRatio','gradientunits':'gradientUnits','gradienttransform':'gradientTransform'}
SVG_ATTRS = {'viewbox','d','x','y','x1','x2','y1','y2','cx','cy','r','rx','ry','points','fill','stroke','stroke-width','transform','opacity','fill-opacity','stroke-opacity','font-size','font-family','text-anchor','offset','stop-color','stop-opacity','id','clip-path','preserveaspectratio','gradientunits','gradienttransform'}
ALLOWED = SVG_TAGS | BLOCK | {'span','strong','b','em','i','u','s','del','a','img','br','hr','code','sup','sub','thead','tbody','tfoot','caption','small','mark'}


class Node:
    def __init__(self, tag='', attrs=(), parent=None):
        self.tag = tag
        self.attrs = dict(attrs)
        self.parent = parent
        self.children = []

    def text(self):
        if self.tag in SKIP:
            return ''
        return ''.join(c if isinstance(c, str) else c.text() for c in self.children)

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()


class Tree(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.root = Node()
        self.stack = [self.root]
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        # HTML's common implied end tags; inline elements never create word gaps.
        closable = {'li': {'li'}, 'p': {'p'}, 'tr': {'tr'}, 'td': {'td','th'}, 'th': {'td','th'}}
        if tag in closable and self.stack[-1].tag in closable[tag]:
            self.stack.pop()
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                self.stack = self.stack[:i]
                return

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def style(node):
    return {k.strip().lower():v.strip() for k,v in re.findall(r'([\w-]+)\s*:\s*([^;]+)', node.attrs.get('style') or '')}


def ancestors(node, limit=8):
    for _ in range(limit):
        if node is None:
            break
        yield node
        node = node.parent


def safe_url(value, base):
    url = urljoin(base, (value or '').strip())
    return url if urlsplit(url).scheme.lower() in {'https','http'} else ''


def image_url(node, base):
    value = node.attrs.get('data-src') or node.attrs.get('data-original') or node.attrs.get('src') or ''
    url = safe_url(value, base)
    if not url or any(x in url.lower() for x in ['pic_blank.gif','spacer.gif','1x1.gif']):
        return ''
    if urlsplit(url).path.lower().endswith(('.js','.css','.woff','.woff2','.ico')):
        return ''
    return url.replace('<','%3C').replace('>','%3E')


def decorative(node):
    """Conservative template evidence, not a blanket small-image/aspect cutoff."""
    if node.attrs.get('alt') or node.attrs.get('title'):
        return False
    parents = list(ancestors(node.parent, 3))
    try:
        intrinsic = float(node.attrs.get('data-w') or 0)
        ratio = float(node.attrs.get('data-ratio') or 1)
    except ValueError:
        return False
    # High-resolution animated template icon displayed inside a <=32 px wrapper.
    tiny_wrapper = any(re.fullmatch(r'(?:[1-9]|[12]\d|3[0-2])px', style(p).get('width','')) for p in parents)
    if intrinsic >= 200 and tiny_wrapper and all(not p.text().strip() for p in parents[:2]):
        return True
    # Paired left/right border strips around a full-width image in WeChat templates.
    return (200 <= intrinsic <= 500 and 0 < ratio < .12
            and any(style(p).get('float') in {'left','right'} and '50%' in style(p).get('max-width','') for p in parents))


def clean_space(text):
    return re.sub(r'[\s\u200b\ufeff]+', ' ', text)


def md_text(text):
    text = clean_space(text)
    text = html.escape(text, quote=False)
    return re.sub(r'([\\`*_[\]~])', r'\\\1', text)


def media_node(node):
    return node.tag in MEDIA or (node.tag.startswith('mp-') and any(x in node.tag for x in ('video','audio')))


class Article:
    def __init__(self, raw_html, base_url, target='wechat'):
        self.tree = Tree(raw_html)
        self.base_url = base_url
        self.nodes = list(self.tree.root.walk())
        self.body = next((n for n in self.nodes if n.attrs.get('id') == 'js_content'), None) if target == 'wechat' else None
        if target != 'wechat':
            candidates = [n for n in self.nodes if n.tag in {'article','main'}]
            self.body = max(candidates, key=lambda n:len(n.text())) if candidates else None
        self.images = []
        self.decoration_urls = set()
        self.media_count = 0
        if self.body:
            for n in self.body.walk():
                if any(p.tag in SKIP for p in ancestors(n, 64)):
                    continue
                if n.tag == 'img':
                    url = image_url(n, self.base_url)
                    if url and url not in self.images:
                        self.images.append(url)
                    if url and decorative(n):
                        self.decoration_urls.add(url)
                if media_node(n):
                    self.media_count += 1
            # A URL used as actual content anywhere must never be hidden globally.
            for n in self.body.walk():
                if n.tag == 'img' and not decorative(n):
                    self.decoration_urls.discard(image_url(n,self.base_url))

    def heading_level(self, node):
        if re.fullmatch(r'h[1-6]', node.tag):
            return int(node.tag[1])
        if node.tag != 'p' or any(p.tag == 'li' for p in ancestors(node.parent)):
            return 0
        text = clean_space(node.text()).strip()
        if not text or len(text) > 100 or '\n' in node.text() or any(n.tag in {'img','br'} for n in node.walk()):
            return 0
        strong = [n for n in node.walk() if n.tag in {'strong','b'}]
        bold = ''.join(clean_space(n.text()).strip() for n in strong)
        if bold != text:
            return 0
        sizes = []
        for n in list(node.walk()) + list(ancestors(node.parent, 4)):
            value = style(n).get('font-size','')
            if re.fullmatch(r'\d+(?:\.\d+)?px',value):
                sizes.append(float(value[:-2]))
        return 2 if sizes and max(sizes) >= 18 else 3

    def media_description(self,node):
        # Preserve public card metadata, without copying expiring signed playback URLs.
        value = node.attrs.get('data-desc') or node.attrs.get('title') or ''
        return value.replace('\\n','\n').strip()

    def markdown_node(self, node, suppress_bold=False):
        if isinstance(node,str):
            return md_text(node)
        tag = node.tag
        if tag in SKIP or tag == 'mp-style-type':
            return ''
        if node is not self.body and ('hidden' in node.attrs or style(node).get('display')=='none'):
            return ''
        if media_node(node):
            label = '嵌入音频' if 'audio' in tag or tag=='qqmusic' else '嵌入视频'
            desc = self.media_description(node)
            link = safe_url(node.attrs.get('src',''), self.base_url) if tag in {'audio','video'} else ''
            text = f'[{label}：在原文观看](<{self.base_url}>)'
            if link:
                text += f' · [媒体链接](<{link}>)'
            if desc:
                text += '\n> ' + '\n> '.join(md_text(line) for line in desc.splitlines())
            return '\n\n> ' + text + '\n\n'
        if tag == 'img':
            url=image_url(node,self.base_url)
            if not url or url in self.decoration_urls:
                return ''
            alt=md_text(node.attrs.get('alt') or '图片').strip()
            return f'\n\n![{alt}](<{url}>)\n\n'
        if tag == 'svg':
            return ('\n\n' + self.html_node(node) + '\n\n') if node.children else ''
        if tag == 'br':
            return '  \n'
        if tag == 'hr':
            return '\n\n---\n\n'
        if tag == 'pre':
            text=node.text().strip('\n'); fence='`' * max(3, max([len(x)+1 for x in re.findall(r'`+',text)] or [3]))
            return f'\n\n{fence}\n{text}\n{fence}\n\n'
        if tag == 'code':
            return '`' + node.text().replace('`','&#96;') + '`'
        if tag == 'table':
            return '\n\n' + self.html_node(node) + '\n\n'
        level=self.heading_level(node)
        inner=''.join(self.markdown_node(c, suppress_bold or bool(level)) for c in node.children)
        if level:
            return '\n\n' + '#' * level + ' ' + inner.strip() + '\n\n'
        if tag in {'strong','b','em','i','del','s'} and not suppress_bold:
            marker='**' if tag in {'strong','b'} else '~~' if tag in {'del','s'} else '*'
            if inner.strip():
                leading=' ' if inner.startswith(' ') else ''
                trailing=' ' if inner.endswith(' ') else ''
                return leading + marker + inner.strip() + marker + trailing
        if tag == 'a':
            url=safe_url(node.attrs.get('href'),self.base_url)
            if url and inner.strip():
                return '[' + inner.strip() + '](<' + url.replace('>','%3E') + '>)'
        if tag == 'li':
            index=1
            if node.parent and node.parent.tag=='ol':
                try:index=int(node.parent.attrs.get('start') or 1)
                except ValueError:index=1
                index += sum(1 for n in node.parent.children[:node.parent.children.index(node)] if isinstance(n,Node) and n.tag=='li')
            marker=f'{index}. ' if node.parent and node.parent.tag=='ol' else '- '
            lines=inner.strip().splitlines()
            return '\n' + marker + ('\n'+' '*len(marker)).join(lines) + '\n'
        if tag=='blockquote':
            return '\n\n' + '\n'.join('> '+line for line in inner.strip().splitlines()) + '\n\n'
        if tag in BLOCK:
            return '\n\n' + inner.strip() + '\n\n'
        if tag in {'sup','sub'}:
            return '<'+tag+'>'+inner+'</'+tag+'>'
        return inner

    def markdown(self):
        if not self.body:
            return ''
        result=self.markdown_node(self.body)
        # Retain Markdown hard breaks (two spaces), while collapsing layout-only gaps.
        result=re.sub(r'\n[ \t]+\n','\n\n',result)
        return re.sub(r'\n{3,}','\n\n',result).strip()

    def html_node(self,node):
        if isinstance(node,str):
            return html.escape(node,quote=False)
        if node.tag in SKIP or node.tag=='mp-style-type':
            return ''
        if media_node(node):
            desc=html.escape(self.media_description(node)).replace('\n','<br>')
            return '<figure class="source-media"><a href="'+html.escape(self.base_url,quote=True)+'">▶ 在原文观看媒体</a>' + ('<p>'+desc+'</p>' if desc else '') + '</figure>'
        if node.tag=='svg' and not node.children:
            return ''
        tag=SVG_CASE.get(node.tag,node.tag) if node.tag in ALLOWED else 'div'
        attrs=[]
        for key,value in node.attrs.items():
            value=value or ''
            if key=='style':
                # No external CSS resources, script URLs, expressions or CSS escapes.
                safe=[]
                for prop,val in style(node).items():
                    if any(x in val.lower() for x in ('url(', 'expression','javascript','@import','behavior','\\')):
                        continue
                    if node is self.body and prop in {'visibility','opacity','display'}:
                        continue
                    if prop in {'position','z-index'} and val in {'fixed','sticky'}:
                        continue
                    safe.append(prop+':'+val)
                if safe:attrs.append(('style',';'.join(safe)))
            elif node.tag in SVG_TAGS and key in SVG_ATTRS:
                if not any(x in value.lower() for x in ('javascript:', 'http:', 'https:', 'data:')):
                    attrs.append((SVG_CASE.get(key,key),value))
            elif node.tag == 'use' and key in {'href','xlink:href'} and value.startswith('#'):
                attrs.append(('href',value))
            elif key in {'id','hidden','colspan','rowspan','start','width','height','alt','title'}:
                attrs.append((key,value))
            elif key=='href' and tag=='a':
                url=safe_url(value,self.base_url)
                if url:attrs.append(('href',url))
        if tag=='img':
            url=image_url(node,self.base_url)
            if not url:return ''
            attrs.append(('src',url))
        attr=''.join(' '+k+'="'+html.escape(v,quote=True)+'"' for k,v in attrs)
        inner=''.join(self.html_node(c) for c in node.children)
        return '<'+tag+attr+'>' + ('' if tag in VOID else inner+'</'+tag+'>')

    def original_layout(self,title=''):
        if not self.body:return ''
        return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src https: http: data: file:; style-src \'unsafe-inline\';">'
                '<title>'+html.escape(title)+'</title><style>'
                'body{margin:0;background:#fff;color:#333;font:16px/1.75 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}'
                'main{max-width:677px;margin:32px auto;padding:0 20px}img{max-width:100%;height:auto}'
                'h1{font-size:24px;line-height:1.4}a{color:#2868ad;overflow-wrap:anywhere}'
                '.source-media{border:1px solid #ddd;padding:16px;margin:16px 0;background:#fafafa}'
                'table{border-collapse:collapse;max-width:100%}td,th{border:1px solid #ddd;padding:6px}'
                '</style></head><body><main><h1>'+html.escape(title)+'</h1>'+self.html_node(self.body)+'</main></body></html>')
