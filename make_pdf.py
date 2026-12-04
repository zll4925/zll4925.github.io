# -*- coding: utf-8 -*-
"""用 Chrome headless 把单文件 HTML 打印成 PDF"""
import os, re, sys, subprocess, urllib.parse

sys.stdout.reconfigure(encoding='utf-8')

CHROME = r'C:\Program Files\Google\Chrome\Application\chrome.exe'


def html_to_pdf(html_path, pdf_path):
    abspath = os.path.abspath(html_path)
    url = 'file:///' + urllib.parse.quote(abspath.replace('\\', '/'))
    if os.path.exists(pdf_path):
        os.remove(pdf_path)

    cmd = [
        CHROME,
        '--headless=new',
        '--disable-gpu',
        '--no-sandbox',
        '--no-pdf-header-footer',
        '--virtual-time-budget=120000',
        '--run-all-compositor-stages-before-draw',
        '--print-to-pdf=' + os.path.abspath(pdf_path),
        url,
    ]
    r = subprocess.run(cmd, capture_output=True, timeout=600)
    if not os.path.exists(pdf_path):
        print('FAILED', r.stderr.decode('utf-8', 'ignore')[:800])
        return None

    data = open(pdf_path, 'rb').read()
    pages = len(re.findall(rb'/Type\s*/Page[^s]', data))
    print('OK  %-50s %6.2f MB  %4d 页' %
          (os.path.basename(pdf_path), len(data) / 1024 / 1024, pages))
    return pages


if __name__ == '__main__':
    args = sys.argv[1:]
    if len(args) == 2:
        targets = [(args[0], args[1])]
    elif args:
        print('用法: python make_pdf.py <html> <pdf>')
        sys.exit(1)
    else:
        targets = [
            ('model-book/AI模型开发深度手册.html', 'model-book/AI模型开发深度手册.pdf'),
        ]
    for h, p in targets:
        html_to_pdf(h, p)
