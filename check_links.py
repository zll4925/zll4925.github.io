# -*- coding: utf-8 -*-
"""
站内链接自检。CI 里跑，本地也能跑。

用法:
    python check_links.py            # 检查 _site/
    python check_links.py <目录>      # 检查指定目录，比如 . 检查源仓库
    python check_links.py _site --strict   # 有任何坏链就退出码 1

检查内容:
    · href 指向的 .html / .pdf 文件是否存在
    · 同页锚点 #xxx 是否存在对应 id
    · 跨页锚点 file.html#xxx 是否目标页有该 id
"""
import os
import re
import sys

HREF_RE = re.compile(r'href="([^"]+)"')
ID_RE = re.compile(r'\sid="([^"]+)"')
EXTERNAL = ('http://', 'https://', '//', 'mailto:', 'javascript:', 'data:')


def collect_pages(root):
    pages = {}
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in
                   {'__pycache__', '.git', '.workbuddy', 'node_modules'}]
        for f in files:
            if f == 'template.html':
                continue
            if f.endswith('.html'):
                p = os.path.join(dirpath, f)
                rel = os.path.relpath(p, root)
                s = open(p, encoding='utf-8', errors='ignore').read()
                pages[rel] = {'ids': set(ID_RE.findall(s)),
                              'hrefs': HREF_RE.findall(s)}
    return pages


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    root = args[0] if args else '_site'
    strict = '--strict' in sys.argv

    if not os.path.isdir(root):
        print('目录不存在: %s' % root)
        sys.exit(1)

    pages = collect_pages(root)
    missing_file = []
    missing_anchor = []

    for rel, data in pages.items():
        base = os.path.dirname(rel)
        for href in data['hrefs']:
            if '${' in href or '+' in href:
                continue
            if href.startswith(EXTERNAL) or href.startswith('#'):
                if href.startswith('#') and len(href) > 1:
                    if href[1:] not in data['ids']:
                        missing_anchor.append((rel, href, '本页无此 id'))
                continue

            path, _, frag = href.partition('#')
            if not path:
                continue
            if not path.endswith(('.html', '.pdf')):
                continue

            target = os.path.normpath(os.path.join(base, path))
            if not os.path.exists(os.path.join(root, target)):
                missing_file.append((rel, href))
                continue

            if frag and target.endswith('.html'):
                tid = pages.get(target, {}).get('ids', set())
                if frag not in tid:
                    missing_anchor.append((rel, href, '目标页无此 id'))

    total_pages = len(pages)
    total_links = sum(len(d['hrefs']) for d in pages.values())

    print('检查目录: %s' % root)
    print('  HTML 页数 : %d' % total_pages)
    print('  链接总数  : %d' % total_links)
    print('  文件缺失  : %d' % len(missing_file))
    print('  锚点缺失  : %d' % len(missing_anchor))

    for rel, href in missing_file[:20]:
        print('    [文件] %s -> %s' % (rel, href))
    for rel, href, why in missing_anchor[:20]:
        print('    [锚点] %s -> %s (%s)' % (rel, href, why))

    if (missing_file or missing_anchor) and strict:
        sys.exit(1)


if __name__ == '__main__':
    main()
