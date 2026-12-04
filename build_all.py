#!/usr/bin/env python3
"""يبني ملف واحد (all.html) من index.html (الموقع/الأندرويد) + tv.html (شاشة سامسونج).
الشاشة (Tizen/WebOS أو ?tv=1) بتفتح واجهة التلفزيون، وأي جهاز تاني بيفتح الموقع العادي (?web=1 يجبر الموقع على الشاشة).
تشغيله:  python3 build_all.py   (بعد أي تعديل في index.html أو tv.html)"""
import re, sys

idx = open('index.html', encoding='utf-8').read()
tv = open('tv.html', encoding='utf-8').read()

# علامات غير مرئية بدل </script و <!-- جوه الـblob عشان الـparser مايتلخبطش (بتتشال وقت التشغيل)
M = '\u2064'
blob = tv.replace('</script', '<' + M + '/script').replace('<!--', '<!' + M + '--')

boot = ('<script type="text/plain" id="tv-src">' + blob + '</script>\n'
        '<script>(function(){var ua=navigator.userAgent||"",q=location.search;'
        'var isTV=/Tizen|SMART-TV|SmartTV|Web0S|WebOS|NetCast|HbbTV/i.test(ua)||/[?&]tv=1\\b/.test(q);'
        'if(isTV&&!/[?&]web=1\\b/.test(q)){var src=document.getElementById("tv-src").textContent.replace(/\\u2064/g,"");'
        'document.open();document.write(src);document.close();}})();</script>\n')

m = re.search(r'<meta[^>]+charset[^>]*>', idx, re.I)
if not m:
    sys.exit('مفيش <meta charset> في index.html')
out = idx[:m.end()] + '\n' + boot + idx[m.end():]
open('all.html', 'w', encoding='utf-8').write(out)

# فحص: الـblob يرجع tv.html بالظبط
back = re.search(r'<script type="text/plain" id="tv-src">(.*?)</script>', out, re.S).group(1).replace(M, '')
assert back == tv, 'الـblob مش مطابق لـ tv.html'
print('OK all.html', round(len(out.encode()) / 1024), 'KB | index', round(len(idx.encode()) / 1024), 'KB + tv', round(len(tv.encode()) / 1024), 'KB')
