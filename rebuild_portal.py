# -*- coding: utf-8 -*-
"""从各书 HTML 重新抽取目录,重建 ops-portal 的 INDEX"""
import os, re, sys, json, html as htmllib

sys.stdout.reconfigure(encoding='utf-8')
os.chdir(os.path.dirname(os.path.abspath(__file__)))

BOOKS = [
    ('it-ops-book',      'IT 运维入门到实战',        'IT运维入门到实战.html'),
    ('docker-book',      'Docker 实战手册',          'Docker实战手册.html'),
    ('k8s-book',         'Kubernetes 实战手册',      'Kubernetes实战手册.html'),
    ('model-book',       'AI 模型开发深度手册',      'AI模型开发深度手册.html'),
    ('prom-book',        'Prometheus 监控手册',      'Prometheus监控手册.html'),
    ('mysql-book',       'MySQL 实战手册',           'MySQL实战手册.html'),
    ('nginx-book',       'Nginx 实战手册',           'Nginx实战手册.html'),
    ('sec-book',         '安全运维手册',             '安全运维手册.html'),
    ('dr-book',          '容灾与高可用手册',         '容灾与高可用手册.html'),
    ('storage-book',     '存储技术手册',             '存储技术手册.html'),
    ('middleware-book',  '中间件实战手册',           '中间件实战手册.html'),
    ('k8s-cp-book',      'Kubernetes 认证备考',      'Kubernetes认证备考.html'),
    ('chaos-book',       '混沌工程手册',             '混沌工程手册.html'),
    ('win-book',         'Windows Server 实战',      'WindowsServer实战.html'),
    ('xc-book',          '信创与国产化',             '信创与国产化.html'),
    ('jvm-book',         'JVM 深度手册',             'JVM深度手册.html'),
    ('netdev-book',      '网络设备与机房运维手册',   '网络设备与机房运维手册.html'),
]


def strip_tags(x):
    return htmllib.unescape(re.sub(r'<[^>]+>', '', x)).strip()


def extract(html_path):
    s = open(html_path, encoding='utf-8').read()
    chapters = []
    # 每个 chapter section
    for m in re.finditer(r'<section class="chapter" id="(ch\d+)">(.*?)</section>', s, re.S):
        cid, body = m.group(1), m.group(2)
        t = re.search(r'<h1[^>]*>(.*?)</h1>', body, re.S)
        title = strip_tags(t.group(1)) if t else cid
        heads = []
        for h in re.finditer(r'<h2 id="([^"]+)"[^>]*>(.*?)</h2>', body, re.S):
            heads.append([h.group(1), strip_tags(h.group(2))])
        chapters.append({'id': cid, 'title': title, 'heads': heads})
    return chapters


def main():
    index = []
    for d, name, fname in BOOKS:
        p = os.path.join(d, fname)
        if not os.path.exists(p):
            # 兜底:找该目录下唯一的 html
            import glob
            cands = [x for x in glob.glob(os.path.join(d, '*.html'))
                     if 'template' not in x and '速查' not in x]
            if len(cands) != 1:
                print('SKIP', d, '找不到', fname)
                continue
            p = cands[0]
            fname = os.path.basename(p)
        chs = extract(p)
        index.append({'name': name, 'href': '../%s/%s' % (d, fname), 'chapters': chs})
        print('%-18s %-4d 章 %-5d 节' % (d, len(chs), sum(len(c['heads']) for c in chs)))

    payload = json.dumps(index, ensure_ascii=False, separators=(',', ':'))

    portal = 'ops-portal/index.html'
    s = open(portal, encoding='utf-8').read()
    s = re.sub(r'const INDEX = \[.*?\];',
               lambda _: 'const INDEX = ' + payload + ';', s, count=1, flags=re.S)
    open(portal, 'w', encoding='utf-8').write(s)
    print('\n门户已更新: %d 本 / %d 章 / %d 节' % (
        len(index), sum(len(b['chapters']) for b in index),
        sum(len(h['heads']) for b in index for h in b['chapters'])))


if __name__ == '__main__':
    main()
