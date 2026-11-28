#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DeepSeek 网页端对话记录 · 一键备份

原理：
  通过 Edge/Chrome 的远程调试端口（CDP）连上已登录的 chat.deepseek.com 页面，
  在页面上下文里调用 DeepSeek 自己的接口拉取会话与消息，落地为 Markdown。

用法：
  python save_deepseek.py            增量（只拉新增/有改动的会话）
  python save_deepseek.py --full     全量重拉所有会话
  python save_deepseek.py --stats    只看统计，不下载
  python save_deepseek.py --limit 5  本次最多处理 5 个会话

前置：
  Edge 已登录 DeepSeek（保持登录即可，无需手动开调试端口）。
  若调试端口未开启，脚本会自动建立目录联接并以调试模式重启 Edge —— 
  这既保留了登录态，又绕过了 Chrome/Edge 136+ 对默认配置目录的调试限制。
"""

import argparse
import datetime as dt
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
import websocket

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, 'data')
SESS_DIR = os.path.join(DATA_DIR, 'sessions')
STATE_FILE = os.path.join(DATA_DIR, '.state.json')
INDEX_FILE = os.path.join(DATA_DIR, 'index.json')

DS_HOST = 'chat.deepseek.com'
DEFAULT_DELAY = 0.6
PAGE_SIZE = 100

for s in (sys.stdout, sys.stderr):
    try:
        s.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass


# ---------------------------------------------------------------- 输出
def log(msg):
    print(msg, flush=True)


def fmt_ts(ts):
    if not ts:
        return ''
    try:
        return dt.datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return ''


def fmt_ts_full(ts):
    if not ts:
        return ''
    try:
        return dt.datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return ''


def safe_name(s, maxlen=48):
    s = (s or '').strip()
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', s)
    s = re.sub(r'\s+', ' ', s).strip(' .')
    return s[:maxlen] or 'untitled'


# ---------------------------------------------------------------- CDP
class CDPError(RuntimeError):
    pass


class CDP:
    def __init__(self, port, browser_path=None):
        self.port = port
        self.ws = None
        self._id = 0
        self.session_id = None
        url = None

        if browser_path:
            url = f'ws://127.0.0.1:{port}{browser_path}'
        try:
            self._connect(url)
        except Exception:
            url = self._discover_ws_url(port)
            self._connect(url)

    def _connect(self, url):
        self.ws = websocket.create_connection(
            url, timeout=60, suppress_origin=True,
            max_size=None, enable_multithread=False)
        # 握手检查
        r = self.call('Browser.getVersion')
        self.browser = r.get('product', 'unknown')
        self._ws_url = url

    @staticmethod
    def _discover_ws_url(port):
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/version', timeout=5) as r:
                info = json.loads(r.read().decode('utf-8', 'replace'))
            if info.get('webSocketDebuggerUrl'):
                return info['webSocketDebuggerUrl']
        except Exception:
            pass
        raise CDPError(f'无法连接调试端口 {port}，请确认浏览器以 --remote-debugging-port={port} 启动')

    def call(self, method, params=None, session=None, timeout_extra=0):
        self._id += 1
        mid = self._id
        msg = {'id': mid, 'method': method, 'params': params or {}}
        if session:
            msg['sessionId'] = session
        self.ws.send(json.dumps(msg))
        deadline = time.time() + 120 + timeout_extra
        while time.time() < deadline:
            try:
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not raw:
                continue
            r = json.loads(raw)
            if r.get('id') == mid:
                if 'error' in r:
                    raise CDPError(f"{method} -> {r['error'].get('message', r['error'])}")
                return r.get('result', {})
        raise CDPError(f'{method} 超时')

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass

    # -------- 页面 --------
    def find_page(self):
        targets = self.call('Target.getTargets')['targetInfos']
        pages = [t for t in targets if t.get('type') == 'page' and DS_HOST in (t.get('url') or '')]
        return pages[0] if pages else None

    def open_page(self):
        r = self.call('Target.createTarget', {'url': f'https://{DS_HOST}/', 'background': False})
        return r['targetId']

    def attach(self, target_id):
        r = self.call('Target.attachToTarget', {'targetId': target_id, 'flatten': True})
        self.session_id = r['sessionId']
        self.call('Runtime.enable', session=self.session_id)
        return self.session_id

    def evaluate(self, expression, await_promise=True, timeout_extra=0):
        r = self.call('Runtime.evaluate', {
            'expression': expression,
            'returnByValue': True,
            'awaitPromise': await_promise,
            'userGesture': True,
        }, session=self.session_id, timeout_extra=timeout_extra)
        if 'exceptionDetails' in r:
            d = r['exceptionDetails']
            desc = (d.get('exception') or {}).get('description') or d.get('text') or 'unknown'
            raise CDPError(f'页面脚本异常: {desc.splitlines()[0][:300]}')
        return r.get('result', {}).get('value')

    def ev_json(self, body, timeout_extra=0):
        """执行 async 函数体，返回其 JSON 字符串结果并解析"""
        raw = self.evaluate(f'(async()=>{{ {body} }})()', True, timeout_extra)
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except Exception:
                return {'raw': raw[:1000]}
        return raw


# ---------------------------------------------------------------- 端口发现
def candidate_ports():
    ports = []
    local = os.environ.get('LOCALAPPDATA', '')
    roots = [
        os.path.join(local, 'Microsoft', 'Edge', 'User Data'),
        os.path.join(local, 'Google', 'Chrome', 'User Data'),
    ]
    for root in roots:
        f = os.path.join(root, 'DevToolsActivePort')
        if os.path.exists(f):
            try:
                lines = open(f, encoding='utf-8', errors='replace').read().splitlines()
                if lines and lines[0].strip().isdigit():
                    ports.append((int(lines[0].strip()), lines[1].strip() if len(lines) > 1 else None))
            except Exception:
                pass
    for p in (9222, 9223, 9224, 9225):
        if not any(x[0] == p for x in ports):
            ports.append((p, None))
    return ports


def connect_browser():
    errors = []
    for port, path in candidate_ports():
        try:
            cdp = CDP(port, path)
            return cdp
        except Exception as e:
            errors.append(f'  {port}: {e}')
    raise CDPError('找不到可用的浏览器调试端口。\n' + '\n'.join(errors))


# ---------------------------------------------------------------- 浏览器托管
def port_open(port, timeout=0.6):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(('127.0.0.1', port))
        return True
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def wait_port(port, timeout=25):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if port_open(port):
            return True
        time.sleep(0.4)
    return False


def find_edge_exe():
    cands = [
        r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
        r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    ]
    for p in cands:
        if os.path.exists(p):
            return p
    # 注册表兜底
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe')
        p = winreg.QueryValue(key, None)
        if p and os.path.exists(p.strip('"')):
            return p.strip('"')
    except Exception:
        pass
    return None


def edge_running():
    try:
        out = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq msedge.exe', '/NH'],
                             capture_output=True, timeout=10)
        txt = out.stdout.decode('gbk', 'replace')
        return 'msedge.exe' in txt.lower()
    except Exception:
        return False


def make_profile_link():
    """为 Edge 默认配置目录建立目录联接，返回 (联接路径, 真实路径)

    Chrome/Edge 136+ 禁止对默认配置目录开启远程调试。
    用 junction 给同一份数据换个路径，既不复制数据也不丢登录态。
    """
    local = os.environ.get('LOCALAPPDATA', '')
    real = os.path.join(local, 'Microsoft', 'Edge', 'User Data')
    link = os.path.join(local, 'EdgeCdpLink')

    if not os.path.isdir(real):
        return None, real
    if os.path.isdir(link):
        return link, real

    r = subprocess.run(f'mklink /J "{link}" "{real}"', shell=True, capture_output=True)
    if os.path.isdir(link):
        return link, real
    return None, real


def last_used_profile(user_data_dir):
    try:
        with open(os.path.join(user_data_dir, 'Local State'), encoding='utf-8') as f:
            return json.load(f).get('profile', {}).get('last_used') or 'Default'
    except Exception:
        return 'Default'


def launch_edge_debug(exe, port=9222):
    """以调试模式启动 Edge，必要时先关掉现有实例"""
    link, real = make_profile_link()
    if not link:
        log('  无法建立配置目录联接（mklink /J 失败）')
        return False

    profile = last_used_profile(real)
    log(f'  配置目录联接：{link}')
    log(f'  使用配置文件：{profile}')

    if edge_running():
        log('  Edge 正在运行，需要先关闭（标签页会在重启后由 Edge 自行恢复）')
        for i in (5, 4, 3, 2, 1):
            print(f'    {i} 秒后执行，按 Ctrl+C 可取消 ...', end='\r', flush=True)
            time.sleep(1)
        print(' ' * 48, end='\r')
        # 先请求正常退出，让它有机会保存会话；只有卡住才强杀
        subprocess.run(['taskkill', '/IM', 'msedge.exe'], capture_output=True)
        for _ in range(6):
            time.sleep(1)
            if not edge_running():
                break
        if edge_running():
            subprocess.run(['taskkill', '/F', '/IM', 'msedge.exe'], capture_output=True)
            time.sleep(1.5)

    log('  启动调试模式 Edge ...')
    DETACHED = 0x00000008
    NEWGRP = 0x00000200
    subprocess.Popen(
        [exe, f'--remote-debugging-port={port}', f'--user-data-dir={link}',
         f'--profile-directory={profile}', '--no-first-run', '--no-default-browser-check'],
        creationflags=DETACHED | NEWGRP, close_fds=True)
    return wait_port(port, 30)


# ---------------------------------------------------------------- 页面内注入
JS_INJECT = r"""
window.__BK = window.__BK || {};
window.__BK.api = async function(path, retry){
  retry = (retry === undefined) ? 3 : retry;
  let tok = null;
  try { tok = JSON.parse(localStorage.getItem('userToken')).value; } catch(e) {}
  if (!tok) return {ok:false, error:'未登录（localStorage.userToken 不存在）', auth:true};
  let lastErr = '';
  for (let i = 0; i <= retry; i++){
    try {
      const r = await fetch('https://chat.deepseek.com/api/v0' + path, {
        headers: {'authorization': 'Bearer ' + tok},
        credentials: 'include'
      });
      const txt = await r.text();
      let j = null;
      try { j = JSON.parse(txt); } catch(e) {}
      if (j && j.code === 0 && j.data && j.data.biz_code === 0 && j.data.biz_data){
        return {ok:true, data: j.data.biz_data};
      }
      lastErr = (j && j.data && j.data.biz_msg) || ('HTTP ' + r.status);
      if (r.status === 401 || r.status === 403) return {ok:false, error:'登录已失效', auth:true};
      if (j && j.data && j.data.biz_msg === 'illegal count') return {ok:false, error:lastErr};
    } catch(e){
      lastErr = e.message;
    }
    if (i < retry) await new Promise(s => setTimeout(s, 900 * (i + 1)));
  }
  return {ok:false, error:lastErr || 'unknown'};
};
'ok'
"""


def ensure_inject(cdp):
    cdp.evaluate(JS_INJECT, await_promise=False)


def wait_page_ready(cdp, timeout=30):
    """等页面 JS 环境与登录态就绪"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            st = cdp.evaluate(
                "({r:document.readyState, t:(()=>{try{return !!JSON.parse(localStorage.getItem('userToken')).value}catch(e){return false}})()})",
                await_promise=False)
            if st and st.get('r') == 'complete' and st.get('t'):
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


# ---------------------------------------------------------------- 业务
def fetch_all_sessions(cdp, delay=DEFAULT_DELAY):
    """分页拉取全部会话，返回 list"""
    sessions, seen = [], set()
    pinned, ts = 'true', f'{time.time():.3f}'
    page_no = 1
    while page_no <= 80:
        body = f"""
        return JSON.stringify(await __BK.api('/chat_session/fetch_page?count={PAGE_SIZE}&lte_cursor.pinned={pinned}&lte_cursor.updated_at={ts}'));
        """
        r = cdp.ev_json(body)
        if not isinstance(r, dict) or not r.get('ok'):
            raise CDPError(f'拉取会话列表失败：{r.get("error") if isinstance(r, dict) else r}')
        data = r['data']
        items = data.get('chat_sessions') or []
        new = 0
        for it in items:
            sid = it.get('id')
            if sid and sid not in seen:
                seen.add(sid)
                sessions.append(it)
                new += 1
        log(f'  会话列表 第 {page_no} 页：{len(items)} 条（新增 {new}，累计 {len(sessions)}）')
        if not data.get('has_more') or not items or new == 0:
            break
        last = items[-1]
        pinned = 'true' if last.get('pinned') else 'false'
        ts = f"{float(last.get('updated_at')):.3f}"
        page_no += 1
        time.sleep(delay)
    return sessions


def fetch_messages(cdp, session_id):
    body = f"""
    return JSON.stringify(await __BK.api('/chat/history_messages?chat_session_id={session_id}', 3));
    """
    r = cdp.ev_json(body, timeout_extra=60)
    if not isinstance(r, dict) or not r.get('ok'):
        raise CDPError(f"{r.get('error') if isinstance(r, dict) else r}")
    return r['data']


# ---------------------------------------------------------------- 渲染
FRAG_LABEL = {
    'REQUEST': '提问',
    'RESPONSE': '回答',
    'THINK': '思考过程',
    'SEARCH': '联网搜索',
}

TOOL_LABEL = {
    'TOOL_SEARCH': '联网检索',
    'TOOL_OPEN': '打开网页',
    'TOOL_CLICK': '网页点击',
}

# 工具返回内容短于此长度时不保留正文，只计数
TOOL_KEEP_MIN = 200


def _as_text(content):
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, indent=2)


def render_fragment(f):
    ftype = (f.get('type') or 'UNKNOWN').upper()
    content = _as_text(f.get('content')).strip()

    if ftype == 'THINK':
        return f'<details>\n<summary>思考过程</summary>\n\n{content}\n\n</details>\n'
    if ftype in ('RESPONSE', 'REQUEST'):
        return content + '\n'
    if ftype == 'SEARCH':
        return f'<details>\n<summary>联网搜索</summary>\n\n```\n{content[:8000]}\n```\n\n</details>\n'
    # 其他有实质内容的类型，折叠保留
    label = FRAG_LABEL.get(ftype, ftype)
    return f'<details>\n<summary>{label}</summary>\n\n```\n{content[:8000]}\n```\n\n</details>\n'


def split_fragments(frags):
    """把片段拆成 (正文片段, 工具计数, 附件名)"""
    body, tools, files = [], {}, []
    for f in frags or []:
        ftype = (f.get('type') or '').upper()
        content = _as_text(f.get('content')).strip()

        if ftype.startswith('TOOL'):
            if len(content) >= TOOL_KEEP_MIN:
                body.append({'type': 'TOOL_RESULT', 'content': content,
                             '_label': TOOL_LABEL.get(ftype, ftype)})
            else:
                key = TOOL_LABEL.get(ftype, ftype)
                tools[key] = tools.get(key, 0) + 1
            continue

        if ftype == 'FILE':
            name = f.get('file_name') or f.get('filename')
            if not name:
                fobj = f.get('file')
                if isinstance(fobj, dict):
                    name = fobj.get('file_name') or fobj.get('name')
            files.append(name or '附件')
            continue

        if not content:
            continue
        body.append(f)
    return body, tools, files


def render_fragment2(f):
    """带自定义 label 的渲染（供工具返回使用）"""
    if f.get('type') == 'TOOL_RESULT':
        return (f"<details>\n<summary>工具返回 · {f.get('_label', '')}</summary>\n\n"
                f"```\n{f['content'][:8000]}\n```\n\n</details>\n")
    return render_fragment(f)


def render_markdown(session, data):
    title = session.get('title') or '(无标题)'
    sid = session.get('id')
    msgs = data.get('chat_messages') or []
    cs = data.get('chat_session') or {}
    lines = []

    lines.append(f'# {title}\n')
    lines.append('| 项目 | 内容 |')
    lines.append('| --- | --- |')
    lines.append(f'| 会话 ID | `{sid}` |')
    lines.append(f'| 模型 | {session.get("model_type") or cs.get("model_type") or "-"} |')
    lines.append(f'| 置顶 | {"是" if session.get("pinned") else "否"} |')
    lines.append(f'| 最后更新 | {fmt_ts(session.get("updated_at"))} |')
    lines.append(f'| 消息数 | {len(msgs)} |')
    lines.append(f'| 原始链接 | https://{DS_HOST}/a/chat/s/{sid} |')
    lines.append('')
    lines.append('---\n')

    for i, m in enumerate(msgs, 1):
        role = m.get('role')
        who = '用户' if role == 'USER' else ('DeepSeek' if role == 'ASSISTANT' else role)
        icon = '🧑' if role == 'USER' else ('🤖' if role == 'ASSISTANT' else '·')
        ts = fmt_ts(m.get('inserted_at'))
        head = f'## {i}. {icon} {who}'
        if ts:
            head += f' · {ts}'
        lines.append(head + '\n')

        frags = m.get('fragments') or []
        body, tools, files = split_fragments(frags)
        if not body and not tools and not files:
            lines.append('_(空)_\n')
        for f in body:
            txt = render_fragment2(f)
            if txt.strip():
                lines.append(txt)

        metas = []
        if files:
            metas.append('附件：' + '、'.join(files))
        if tools:
            metas.append('工具调用：' + '、'.join(f'{k} {v} 次' for k, v in tools.items()))
        if m.get('incomplete_message'):
            metas.append('消息未完整生成')
        if m.get('status') and m.get('status') not in ('FINISHED', 'COMPLETE'):
            metas.append(f'状态 {m.get("status")}')
        if metas:
            lines.append('> ' + ' · '.join(metas) + '\n')
        lines.append('---\n')

    return '\n'.join(lines).rstrip() + '\n'


def build_filename(session):
    title = safe_name(session.get('title') or 'untitled')
    ts = session.get('updated_at')
    day = dt.datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d') if ts else '0000-00-00'
    sid8 = (session.get('id') or '')[:8]
    return f'{day}_{title}_{sid8}.md'


# ---------------------------------------------------------------- 状态
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE, encoding='utf-8'))
        except Exception:
            pass
    return {'sessions': {}, 'last_run': None}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser(description='DeepSeek 网页端对话一键备份')
    ap.add_argument('--full', action='store_true', help='忽略增量状态，全量重拉')
    ap.add_argument('--stats', action='store_true', help='只统计，不写文件')
    ap.add_argument('--limit', type=int, default=0, help='本次最多处理几个会话')
    ap.add_argument('--delay', type=float, default=DEFAULT_DELAY, help='请求间隔秒数')
    ap.add_argument('--no-launch', action='store_true', help='不要自动启动浏览器')
    args = ap.parse_args()

    t_start = time.time()
    log('=' * 56)
    log('DeepSeek 对话备份 ' + ('[全量]' if args.full else '[增量]'))
    log('=' * 56)

    # 1. 连浏览器
    log('[1/4] 连接浏览器调试端口 ...')
    cdp = None
    try:
        cdp = connect_browser()
    except CDPError as e:
        if args.no_launch:
            log('  失败：' + str(e))
            return 2
        log('  调试端口未开启，尝试自动准备浏览器 ...')
        exe = find_edge_exe()
        if not exe:
            log('  找不到 Microsoft Edge，请手动以调试模式启动浏览器')
            log('  msedge.exe --remote-debugging-port=9222')
            return 2
        if not launch_edge_debug(exe):
            log('  启动失败或端口未就绪')
            log('  请确认 Edge 已完全退出后重试，或手动执行：')
            log(f'  "{exe}" --remote-debugging-port=9222')
            return 2
        try:
            cdp = connect_browser()
        except CDPError as e2:
            log('  连接失败：' + str(e2))
            return 2
    log(f'  已连接：{cdp.browser}')

    # 2. 定位页面
    log('[2/4] 定位 DeepSeek 页面 ...')
    page = cdp.find_page()
    if not page:
        log('  未找到已打开的 DeepSeek 标签页，尝试新建一个 ...')
        tid = cdp.open_page()
        time.sleep(3)
        cdp.attach(tid)
    else:
        log(f'  找到：{page.get("title")}')
        cdp.attach(page['targetId'])

    if not wait_page_ready(cdp):
        log('  页面未就绪或未登录，请手动打开 https://chat.deepseek.com/ 登录后重试')
        cdp.close()
        return 3
    ensure_inject(cdp)
    log('  登录态正常')

    # 3. 会话列表
    log('[3/4] 拉取会话列表 ...')
    try:
        sessions = fetch_all_sessions(cdp, args.delay)
    except CDPError as e:
        log('  失败：' + str(e))
        cdp.close()
        return 4
    log(f'  共 {len(sessions)} 个会话')

    state = load_state()
    known = state.get('sessions', {})

    if args.full:
        todo = list(sessions)
    else:
        todo = []
        for s in sessions:
            old = known.get(s['id'])
            if not old or abs(float(old.get('updated_at', 0)) - float(s.get('updated_at', 0))) > 0.0001:
                todo.append(s)

    log(f'  需要更新：{len(todo)} 个（其余 {len(sessions) - len(todo)} 个未变化）')

    if args.stats:
        log('\n统计：')
        log(f'  总会话 {len(sessions)}，待更新 {len(todo)}')
        log(f'  已备份 {len(known)}')
        cdp.close()
        return 0

    if args.limit and len(todo) > args.limit:
        log(f'  本次限量处理前 {args.limit} 个')
        todo = todo[:args.limit]

    # 4. 拉消息 + 落盘
    os.makedirs(SESS_DIR, exist_ok=True)
    log(f'[4/4] 下载会话内容（间隔 {args.delay}s）...')

    ok_cnt = fail_cnt = empty_cnt = 0
    failures = []
    index = {}

    for i, s in enumerate(todo, 1):
        sid = s['id']
        title = s.get('title') or '(无标题)'
        short = title if len(title) <= 28 else title[:28] + '…'
        prefix = f'  [{i}/{len(todo)}]'

        try:
            data = fetch_messages(cdp, sid)
            msgs = data.get('chat_messages') or []
            if not msgs and s.get('is_empty'):
                log(f'{prefix} 跳过空会话：{short}')
                empty_cnt += 1
                known[sid] = {'updated_at': s.get('updated_at'), 'title': title,
                              'file': None, 'msg_count': 0}
                continue

            md = render_markdown(s, data)
            fname = build_filename(s)
            fpath = os.path.join(SESS_DIR, fname)

            # 标题变化时清掉旧文件
            old = known.get(sid) or {}
            old_file = old.get('file')
            if old_file and old_file != fname:
                old_path = os.path.join(SESS_DIR, old_file)
                if os.path.exists(old_path):
                    try:
                        os.remove(old_path)
                    except Exception:
                        pass

            with open(fpath, 'w', encoding='utf-8') as f:
                f.write(md)

            known[sid] = {
                'updated_at': s.get('updated_at'),
                'title': title,
                'file': fname,
                'msg_count': len(msgs),
                'model_type': s.get('model_type'),
                'pinned': bool(s.get('pinned')),
                'synced_at': time.time(),
            }
            index[sid] = {
                'title': title,
                'file': fname,
                'msg_count': len(msgs),
                'updated_at': s.get('updated_at'),
                'updated_str': fmt_ts(s.get('updated_at')),
                'pinned': bool(s.get('pinned')),
                'model_type': s.get('model_type'),
            }
            ok_cnt += 1
            log(f'{prefix} 完成 {len(msgs):>3} 条消息  {short}')
        except Exception as e:
            fail_cnt += 1
            failures.append((title, str(e)[:120]))
            log(f'{prefix} 失败  {short}  <{str(e)[:80]}>')

        if i % 10 == 0:
            state['sessions'] = dict(known)
            save_state(state)

        if i < len(todo):
            time.sleep(args.delay)

    # 合并索引
    idx_path = INDEX_FILE
    merged = {}
    if os.path.exists(idx_path):
        try:
            merged = json.load(open(idx_path, encoding='utf-8'))
        except Exception:
            merged = {}
    merged.update(index)
    # 清理已删除会话
    alive = {s['id'] for s in sessions}
    merged = {k: v for k, v in merged.items() if k in alive}

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(idx_path, 'w', encoding='utf-8') as f:
        json.dump(merged, f, ensure_ascii=False, indent=1)

    state['sessions'] = {k: v for k, v in known.items() if k in alive}
    state['last_run'] = time.time()
    state['last_summary'] = {'total': len(sessions), 'ok': ok_cnt, 'fail': fail_cnt}
    save_state(state)

    # 汇总
    cost = time.time() - t_start
    log('-' * 56)
    log(f'完成：成功 {ok_cnt}，失败 {fail_cnt}，空会话 {empty_cnt}，用时 {cost:.1f}s')
    log(f'输出目录：{SESS_DIR}')
    if failures:
        log('失败列表：')
        for t, e in failures[:10]:
            log(f'  - {t}: {e}')
        log('  重新运行即可续传（已成功的不会重下）')
    cdp.close()
    return 0 if fail_cnt == 0 else 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log('\n已中断。再次运行可从断点继续。')
        sys.exit(130)
