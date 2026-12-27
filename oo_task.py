#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
openorigin.link (O站) 每日任务 —— GitHub Actions 版
- 直连 openorigin.link（带完整浏览器头）；被 Cloudflare 挑战/不通时自动走代理
- 代理来源：环境变量 OO_PROXIES（每行一个，http://user:pass@host:port 或 host:port）> --proxy > 免费代理池（--free-proxies）
- 任务：签到 daily_checkin / 浏览阅读 / 点赞 / 分享 / 在线时长跑满

用法:
  python3 oo_task.py --dry-run
  python3 oo_task.py --online-minutes 85
  python3 oo_task.py --only checkin,read,like,share
  python3 oo_task.py --only online --online-minutes 85
"""
import argparse, json, os, random, re, sys, threading, time
import concurrent.futures as cf
import requests

try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

BASE = 'https://openorigin.link'
UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 '
      '(KHTML, like Gecko) Version/27.3 Mobile/15E148 Safari/604.1')


def log(*a):
    print(*a, flush=True)


class Challenged(Exception):
    pass


def is_challenge(r):
    if r.headers.get('cf-mitigated', '').lower() == 'challenge':
        return True
    ct = r.headers.get('content-type', '')
    if 'html' in ct:
        return '<title>Just a moment' in r.text[:4000]
    return False


class Client:
    def __init__(self, cookie, proxy=None, timeout=30):
        self.cookie = cookie
        self.proxy = proxy
        self.timeout = timeout
        self.csrf = ''
        self.s = requests.Session()
        if proxy:
            self.s.proxies = {'http': proxy, 'https': proxy}
        else:
            self.s.trust_env = False

    def _headers(self, method, referer=None, accept=None):
        h = {
            'user-agent': UA,
            'referer': referer or BASE + '/',
            'accept-language': 'zh-CN,zh-Hans;q=0.9',
            'accept-encoding': 'gzip, deflate',
            'cookie': self.cookie,
        }
        if method == 'GET':
            h['accept'] = accept or 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
            h['sec-fetch-site'] = 'same-origin'
            h['sec-fetch-mode'] = 'navigate'
            h['sec-fetch-dest'] = 'document'
            h['upgrade-insecure-requests'] = '1'
        else:
            h['accept'] = accept or 'application/json'
            h['content-type'] = 'application/x-www-form-urlencoded;charset=UTF-8'
            h['sec-fetch-site'] = 'same-origin'
            h['origin'] = BASE
            h['sec-fetch-mode'] = 'cors'
            h['sec-fetch-dest'] = 'empty'
            h['cache-control'] = 'no-cache'
            h['pragma'] = 'no-cache'
            h['x-requested-with'] = 'XMLHttpRequest'
            if self.csrf:
                h['x-csrf-token'] = self.csrf
        return h

    def request(self, method, path, body=None, referer=None, accept=None):
        r = self.s.request(method, BASE + path, headers=self._headers(method, referer, accept),
                           data=body, timeout=self.timeout, allow_redirects=True)
        if is_challenge(r):
            raise Challenged('cloudflare challenge on %s %s' % (method, path))
        return r

    def get(self, path, referer=None):
        return self.request('GET', path, referer=referer)

    def post_form(self, fields, referer=None, accept=None):
        body = '&'.join('%s=%s' % (k, requests.utils.quote(str(v), safe='')) for k, v in fields.items())
        r = self.request('POST', '/actions/community', body=body, referer=referer, accept=accept)
        data = None
        try:
            data = r.json()
        except Exception:
            pass
        return r.status_code, data, r.text


# ---------------------------------------------------------------- 出口选择
def normalize_proxy(line):
    line = line.strip()
    if not line or line.startswith('#'):
        return None
    if '://' not in line:
        line = 'http://' + line
    return line


def probe_client(cookie, proxy=None, timeout=15):
    """验证出口：GET 首页有登录态 + POST poll_state 返回 200 []
    返回可用的 Client；不可用返回 None"""
    try:
        c = Client(cookie, proxy, timeout=timeout)
        r = c.get('/')
        if r.status_code != 200:
            return None
        html = r.text
        m = re.search(r'name="csrf-token" content="([^"]+)"', html)
        if not m:
            return None
        if 'data-account="' not in html:
            # 带 cookie 仍没有登录态 → 会话过期
            raise RuntimeError('session_invalid')
        c.csrf = m.group(1)
        stream = '%032x' % random.getrandbits(128)
        st, data, text = c.post_form({'_csrf': c.csrf, 'action': 'poll_state', 'skip_unread': '1',
                                      'stream': stream, 'seq': '1', 'topic_id': '0',
                                      'reset': '1', 'read_reset': '1'}, accept='*/*')
        if st != 200:
            return None
        return c
    except RuntimeError:
        raise
    except Exception:
        return None


def fetch_free_proxies():
    """从 proxifly/free-proxy-list 抓取免费 http/https 代理（只做兜底）"""
    out = []
    countries = ['CN', 'HK', 'TW', 'JP', 'SG', 'KR', 'US', 'DE', 'GB']
    for cc in countries:
        url = ('https://raw.githubusercontent.com/proxifly/free-proxy-list/main/'
               'proxies/countries/%s/data.txt' % cc)
        try:
            r = requests.get(url, timeout=20)
            if r.status_code != 200:
                continue
            for line in r.text.splitlines():
                line = line.strip()
                if line.startswith('http://') or line.startswith('https://'):
                    out.append(line)
        except Exception:
            continue
    # 去重
    seen, res = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            res.append(p)
    return res


def pick_free_proxy(cookie, budget=100):
    """抓免费代理并发测试，返回第一个可用 Client"""
    plist = fetch_free_proxies()
    log('免费代理候选: %d' % len(plist))
    if not plist:
        return None
    found = []
    lock = threading.Lock()
    stop = threading.Event()
    deadline = time.time() + budget

    def work(p):
        if stop.is_set():
            return
        try:
            c = probe_client(cookie, p, timeout=10)
        except RuntimeError:
            raise
        except Exception:
            c = None
        if c is not None:
            with lock:
                if not found:
                    found.append(c)
            stop.set()

    with cf.ThreadPoolExecutor(max_workers=40) as ex:
        futs = []
        for p in plist:
            if time.time() > deadline or stop.is_set():
                break
            futs.append(ex.submit(work, p))
        for f in cf.as_completed(futs):
            if stop.is_set():
                break
    # 取消未开始的
    return found[0] if found else None


def choose_client(cookie, proxies_env):
    # 1. 直连
    try:
        c = probe_client(cookie, None)
        if c is not None:
            log('出口: 直连')
            return c
    except RuntimeError:
        raise
    log('直连不可用，尝试代理…')
    # 2. 环境变量/参数里的代理
    plist = [normalize_proxy(x) for x in (proxies_env or '').splitlines()]
    plist = [p for p in plist if p]
    for p in plist:
        try:
            c = probe_client(cookie, p)
            if c is not None:
                log('出口: 代理 %s' % p.split('@')[-1])
                return c
        except RuntimeError:
            raise
        log('  代理失败: %s' % p.split('@')[-1])
    # 3. 免费池
    if not plist:
        c = pick_free_proxy(cookie)
        if c is not None:
            log('出口: 免费代理 %s' % (c.proxy or '').split('@')[-1])
            return c
    return None


# ---------------------------------------------------------------- 解析
_OCR = None


def ocr_captcha(png):
    """用 ddddocr 识别 4 位图形验证码；失败返回 ''"""
    global _OCR
    try:
        if _OCR is None:
            import ddddocr
            _OCR = ddddocr.DdddOcr(show_ad=False)
        txt = _OCR.classification(png)
    except Exception:
        return ''
    txt = re.sub(r'[^0-9A-Za-z]', '', txt or '').upper()
    return txt[:4]


def do_login(identifier, password, proxies_env=''):
    """账密登录：GET /login → GET /captcha (OCR) → POST /actions/login。返回 (cookie, msg)"""
    proxies = [normalize_proxy(x) for x in (proxies_env or '').splitlines()]
    proxies = [p for p in proxies if p]
    s = requests.Session()
    if proxies:
        s.proxies = {'http': proxies[0], 'https': proxies[0]}
    else:
        s.trust_env = False
    base_h = {'user-agent': UA, 'accept-language': 'zh-CN,zh-Hans;q=0.9', 'accept-encoding': 'gzip, deflate'}
    r = s.get(BASE + '/login', headers=dict(base_h, accept='text/html,application/xhtml+xml'), timeout=30)
    if is_challenge(r):
        raise Challenged('login page challenge')
    html = r.text
    m = re.search(r'name="csrf-token" content="([^"]+)"', html)
    if not m:
        return None, 'no csrf on /login'
    csrf = m.group(1)
    m = re.search(r'name="captcha_id" value="([0-9a-f]+)"', html)
    cid = m.group(1) if m else '%032x' % random.getrandbits(128)
    last_err = ''
    for attempt in range(1, 7):
        if attempt > 1:
            cid = '%032x' % random.getrandbits(128)
        rc = s.get(BASE + '/captcha?challenge=' + cid,
                   headers=dict(base_h, accept='image/avif,image/webp,image/apng,image/*,*/*;q=0.8',
                                referer=BASE + '/login', **{'sec-fetch-site': 'same-origin',
                                'sec-fetch-mode': 'no-cors', 'sec-fetch-dest': 'image'}), timeout=30)
        if rc.status_code != 200 or is_challenge(rc):
            last_err = 'captcha http %s' % rc.status_code
            continue
        code = ocr_captcha(rc.content)
        if len(code) != 4:
            last_err = 'ocr 识别失败 (%r)' % code
            continue
        data = {'captcha_id': cid, '_csrf': csrf, 'login_method': 'auto', 'return_to': '',
                'identifier': identifier, 'password': password, 'verify': code}
        rp = s.post(BASE + '/actions/login', data=data,
                    headers=dict(base_h, accept='application/json', referer=BASE + '/login', origin=BASE,
                                 **{'sec-fetch-site': 'same-origin', 'sec-fetch-mode': 'cors',
                                    'sec-fetch-dest': 'empty', 'cache-control': 'no-cache',
                                    'x-csrf-token': csrf, 'x-requested-with': 'XMLHttpRequest'}), timeout=30)
        try:
            j = rp.json()
        except Exception:
            j = {}
        if j.get('ok') is True:
            sid = s.cookies.get('PHPSESSID')
            return ('PHPSESSID=' + sid if sid else None), 'ok'
        last_err = '%s %s' % (rp.status_code, (j.get('error') or rp.text[:120]))
        if rp.status_code == 429:
            break
        time.sleep(1.5)
    return None, last_err


def parse_home(html):
    out = {}
    m = re.search(r'name="csrf-token" content="([^"]+)"', html)
    out['csrf'] = m.group(1) if m else ''
    m = re.search(r'name="action" value="daily_checkin".*?name="operation_id" value="([0-9a-f]{32})"', html, re.S)
    out['checkin_op'] = m.group(1) if m else ''
    m = re.search(r'data-checkin-signed="(\d)"', html)
    out['signed'] = (m.group(1) == '1') if m else None
    m = re.search(r'name="xp-member" content="yes" data-account="(\d+)" data-read-seconds="(\d+)"', html)
    out['account'] = m.group(1) if m else ''
    out['read_seconds'] = int(m.group(2)) if m else 10
    out['topics'] = []
    seen = set()
    for tid in re.findall(r'/msg\?id=(\d+)', html):
        if tid not in seen:
            seen.add(tid)
            out['topics'].append(tid)
    return out


SPAM_SECTIONS = ('闲聊区', '新手指南')
SPAM_TITLE_WORDS = ('新人报道', '新人報到', '报道帖', '灌水', '水贴', '水帖', '打卡', '签到帖', '每日签到')


def parse_topic(html, tid):
    info = {'react': None, 'heartbeat': '', 'read_seconds': 10, 'title': '', 'section': ''}
    m = re.search(r'<title>([^<]+)', html)
    if m:
        info['title'] = m.group(1).strip()
    m = re.search(r'"articleSection"\s*:\s*"([^"]+)"', html)
    if m:
        info['section'] = m.group(1)
    m = re.search(r'data-heartbeat="(\d+)"', html)
    if m:
        info['heartbeat'] = m.group(1)
    m = re.search(r'data-read-seconds="(\d+)"', html)
    if m:
        info['read_seconds'] = int(m.group(1))
    for f in re.findall(r'<form[^>]*>.*?</form>', html, re.S):
        if 'value="react"' not in f:
            continue
        op = re.search(r'name="operation_id" value="([0-9a-f]+)"', f)
        ver = re.search(r'name="expected_visibility_version" value="(\d+)"', f)
        ds = re.search(r'name="desired_state" value="(\d+)"', f)
        idm = re.search(r'name="id" value="(\d+)"', f)
        info['react'] = {
            'operation_id': op.group(1) if op else '',
            'version': ver.group(1) if ver else '1',
            'desired_state': ds.group(1) if ds else '1',
            'id': idm.group(1) if idm else tid,
            'pressed': 'aria-pressed="true"' in f,
        }
        break
    return info


def is_spam(info):
    if info.get('section') in SPAM_SECTIONS:
        return True
    t = info.get('title', '')
    return any(w in t for w in SPAM_TITLE_WORDS)


# ---------------------------------------------------------------- 任务
def print_tasks(tasks, ob=None):
    if not tasks:
        return
    for k in ('like', 'read', 'share', 'online'):
        t = tasks.get(k)
        if t:
            log('  %-6s %s/%s  earned=%s  (+%s %s)' % (k, t.get('count'), t.get('goal'),
                                                     t.get('earned'), t.get('limit'), t.get('currency')))
    if ob is not None:
        log('  O币余额: %s' % ob)


def poll_state(cli, stream, seq, tid='0', reset='0', read_reset='0', hb_id=None, seconds=None,
               skip_unread=True):
    f = {'_csrf': cli.csrf, 'action': 'poll_state', 'stream': stream, 'seq': str(seq),
         'topic_id': str(tid), 'reset': reset, 'read_reset': read_reset}
    if skip_unread:
        f['skip_unread'] = '1'
    if hb_id:
        f['hb_id'] = str(hb_id)
        f['seconds'] = str(seconds or 30)
    referer = BASE + '/msg?id=' + str(tid) if str(tid) != '0' else BASE + '/'
    st, data, text = cli.post_form(f, referer=referer, accept='*/*')
    return data if isinstance(data, dict) else {}


def get_tasks(cli):
    """用同一个 stream 轮询到服务器返回 tasks 为止（reset=1 的首次通常返回 []）"""
    stream = '%032x' % random.getrandbits(128)
    poll_state(cli, stream, 1, tid='0', reset='1', read_reset='1')
    r = {}
    for seq in range(2, 8):
        time.sleep(1.5)
        r = poll_state(cli, stream, seq, tid='0', reset='0', read_reset='0')
        if (r or {}).get('tasks'):
            return r
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--only', default='checkin,read,like,share,online')
    ap.add_argument('--posts', type=int, default=10, help='最多成功阅读几篇（默认 10）')
    ap.add_argument('--likes', type=int, default=10, help='最多点赞几个（默认 10）')
    ap.add_argument('--online-minutes', type=int, default=0, help='在线心跳最多持续多少分钟（0=不跑在线）')
    ap.add_argument('--proxy', default='')
    ap.add_argument('--login', action='store_true', help='强制账密登录（忽略 OO_COOKIE）')
    args = ap.parse_args()
    only = set(x.strip() for x in args.only.split(',') if x.strip())

    cookie = '' if args.login else os.environ.get('OO_COOKIE', '').strip()
    if cookie and 'PHPSESSID=' not in cookie:
        cookie = 'PHPSESSID=' + cookie
    oo_user = os.environ.get('OO_USER', '').strip()
    oo_pass = os.environ.get('OO_PASS', '').strip()
    proxies_env = os.environ.get('OO_PROXIES', '') + '\n' + (args.proxy or '')

    cli = None
    if cookie:
        try:
            cli = choose_client(cookie, proxies_env)
        except RuntimeError as e:
            log('OO_COOKIE 无效或已过期: %s' % e)
            cli = None
    if cli is None and oo_user and oo_pass:
        # 账密登录（4 位图形验证码用 ddddocr OCR，失败自动换码重试）
        log('尝试账密登录…')
        try:
            new_cookie, msg = do_login(oo_user, oo_pass, proxies_env)
        except Exception as e:
            new_cookie, msg = None, str(e)
        if new_cookie:
            log('✓ 账密登录成功（验证码已通过）')
            cookie = new_cookie
            cli = choose_client(cookie, proxies_env)
        else:
            log('✗ 账密登录失败: %s' % msg)
    if cli is None:
        log('✗ 没有可用会话（请检查 OO_COOKIE 或设置 OO_USER / OO_PASS）')
        return 2

    r = cli.get('/')
    html = r.text
    home = parse_home(html)
    if not home['csrf'] or not home['account']:
        log('✗ 首页没有登录态（会话可能过期）: csrf=%s account=%s' % (bool(home['csrf']), home['account']))
        return 2
    cli.csrf = home['csrf']
    log('账号 UID %s | 已签到=%s | 可读秒数=%s | 首页帖子数=%d' % (
        home['account'], home['signed'], home['read_seconds'], len(home['topics'])))

    tasks0 = get_tasks(cli)
    log('当前任务:')
    print_tasks(tasks0.get('tasks'), tasks0.get('ob_balance'))
    if args.dry_run:
        log('首页帖子（前 10）:', ' '.join(home['topics'][:10]))
        return 0

    # ---- 签到
    if 'checkin' in only:
        if home['signed']:
            log('✓ 签到: 今日已签到，跳过')
        elif not home['checkin_op']:
            log('✗ 签到: 没找到 operation_id')
        else:
            st, data, text = cli.post_form({'_csrf': cli.csrf, 'action': 'daily_checkin',
                                            'operation_id': home['checkin_op']}, referer=BASE + '/')
            if isinstance(data, dict) and 'message' in data:
                log('✓ 签到:', data.get('message'), '| streak=%s ob_balance=%s' % (data.get('streak'), data.get('ob_balance')))
            else:
                log('✗ 签到失败:', st, text[:200])

    # ---- 阅读 / 点赞 / 分享
    if only & {'read', 'like', 'share'}:
        tasks = tasks0.get('tasks', {})
        read_cnt = tasks.get('read', {}).get('count', 0)
        read_goal = tasks.get('read', {}).get('goal', 10)
        like_cnt = tasks.get('like', {}).get('count', 0)
        like_goal = tasks.get('like', {}).get('goal', 10)
        share_earned = tasks.get('share', {}).get('earned', 0)
        share_goal = tasks.get('share', {}).get('goal', 1)
        read_done = read_cnt >= read_goal
        like_done = like_cnt >= like_goal
        share_done = share_earned >= share_goal

        cands = home['topics']
        read_ok = 0
        like_ok = 0
        attempts = 0
        max_attempts = max(args.posts + 6, 12)
        for tid in cands:
            if read_done and like_done and share_done:
                break
            if read_ok >= args.posts and (like_done or like_ok >= args.likes) and share_done:
                break
            if attempts >= max_attempts:
                break
            attempts += 1
            try:
                rp = cli.get('/msg?id=' + tid, referer=BASE + '/')
            except Challenged:
                raise
            if rp.status_code != 200:
                log('  skip %s: GET %s' % (tid, rp.status_code))
                continue
            info = parse_topic(rp.text, tid)
            if is_spam(info):
                log('  跳过灌水帖 %s [%s] %s' % (tid, info['section'], info['title'][:30]))
                continue
            log('  帖子 %s [%s] %s' % (tid, info['section'], info['title'][:40]))

            # --- 阅读
            if 'read' in only and not read_done:
                before = read_cnt
                stream = '%032x' % random.getrandbits(128)
                poll_state(cli, stream, 1, tid=tid, reset='1', read_reset='1')
                time.sleep(info['read_seconds'] + 2.0)
                r2 = poll_state(cli, stream, 2, tid=tid, reset='0', read_reset='0')
                if not (r2 or {}).get('tasks'):
                    time.sleep(2)
                    r2 = poll_state(cli, stream, 3, tid=tid, reset='0', read_reset='0',
                                    hb_id=info['heartbeat'] or tid, seconds=30)
                t = r2.get('tasks') or {}
                if t:
                    read_cnt = t.get('read', {}).get('count', read_cnt)
                    like_cnt = t.get('like', {}).get('count', like_cnt)
                    share_earned = t.get('share', {}).get('earned', share_earned)
                    read_done = read_cnt >= read_goal
                    like_done = like_cnt >= like_goal
                    share_done = share_earned >= share_goal
                    log('    read=%s/%s like=%s/%s share=%s/%s ob=%s' % (
                        read_cnt, read_goal, like_cnt, like_goal, share_earned, share_goal, r2.get('ob_balance')))
                if read_cnt > before:
                    read_ok += 1
                else:
                    log('    (该帖未计入阅读，换下一篇)')

            # --- 点赞
            if 'like' in only and not like_done and info['react'] and like_ok < args.likes:
                rf = info['react']
                if rf['desired_state'] == '1' and not rf['pressed']:
                    st2, data, text = cli.post_form({
                        '_csrf': cli.csrf, 'action': 'react', 'operation_id': rf['operation_id'],
                        'id': rf['id'], 'expected_visibility_version': rf['version'],
                        'desired_state': '1'}, referer=BASE + '/msg?id=' + tid)
                    if isinstance(data, dict) and data.get('active') is not None:
                        log('    ✓ 点赞: active=%s count=%s %s' % (data.get('active'), data.get('count'), data.get('message', '')))
                        like_ok += 1
                        like_cnt += 1
                        like_done = like_cnt >= like_goal
                    else:
                        log('    ✗ 点赞失败:', st2, text[:200])
                else:
                    log('    已喜欢过，跳过')

            # --- 分享
            if 'share' in only and not share_done:
                st2, data, text = cli.post_form({'_csrf': cli.csrf, 'action': 'xp_share', 'id': tid},
                                                referer=BASE + '/msg?id=' + tid)
                if isinstance(data, dict) and 'share_earned' in data:
                    log('    xp_share: share_earned=%s' % data.get('share_earned'))
                    if data.get('share_earned'):
                        share_earned = 1
                        share_done = True
                else:
                    log('    xp_share 失败:', st2, text[:200])

            # 人性化节拍：每个帖子处理完都随机休息 20~50 秒（点赞之间不再出现“每秒 1 赞”）
            if not (read_done and like_done and share_done):
                time.sleep(random.uniform(20, 50))

    # ---- 在线（跑满）
    if 'online' in only and args.online_minutes > 0:
        end = time.time() + args.online_minutes * 60
        tid = home['topics'][0] if home['topics'] else '0'
        stream = '%032x' % random.getrandbits(128)
        seq = 0
        while True:
            seq += 1
            last = poll_state(cli, stream, seq, tid=tid,
                              reset='1' if seq == 1 else '0', read_reset='1' if seq == 1 else '0',
                              hb_id=tid if tid != '0' else None, seconds=30, skip_unread=True)
            t = (last or {}).get('tasks') or {}
            if t:
                on = t.get('online', {})
                log('  online %s/%s earned=%s/%s  ob=%s' % (
                    on.get('count'), on.get('goal'), on.get('earned'), on.get('limit'), (last or {}).get('ob_balance')))
                if on.get('count', 0) >= on.get('goal', 3600) or on.get('earned', 0) >= on.get('limit', 4):
                    log('✓ 在线时长已跑满')
                    break
            if time.time() >= end:
                log('在线心跳到达时间上限（%s 分钟）' % args.online_minutes)
                break
            time.sleep(25)

    tasks1 = get_tasks(cli)
    log('最终任务:')
    print_tasks(tasks1.get('tasks'), tasks1.get('ob_balance'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
