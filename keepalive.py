#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""保活：距上次 .keepalive 更新超过 30 天就更新它并提交推送。
GitHub 会在仓库 60 天无提交活动后停用 schedule，定时更新一个文件即可避免。
"""
import datetime
import pathlib
import subprocess
import sys

p = pathlib.Path('.keepalive')
today = datetime.date.today()
last = None
if p.exists():
    try:
        last = datetime.date.fromisoformat(p.read_text().strip())
    except Exception:
        last = None

if last and (today - last).days < 30:
    print('keepalive: 上次 %s（%d 天前），无需更新' % (last, (today - last).days))
    sys.exit(0)

p.write_text(today.isoformat() + '\n')


def git(*a):
    return subprocess.run(['git', *a], check=True, capture_output=True, text=True).stdout


try:
    git('config', 'user.name', 'github-actions[bot]')
    git('config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
    git('add', '.keepalive')
    if not git('status', '--porcelain').strip():
        print('keepalive: 无变化')
        sys.exit(0)
    git('commit', '-m', 'chore: keepalive ' + today.isoformat())
    git('push')
    print('keepalive: 已更新并推送', today)
except Exception as e:
    # 保活失败不影响主任务
    print('keepalive 失败（忽略）:', e)
    sys.exit(0)
